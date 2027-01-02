"""批次 5 首轮定向验收：首次配对、固定设备身份、分开授权、专用推理协议与真实回环 WS。"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import uvicorn
import websockets
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from learnflow_core.relay_protocol import (
    NODE_PROTOCOL_INFER_V1,
    SYNC_PROTOCOL_V1,
)

from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.main import app
from server.model_client import set_model_transport
from server.tenant_db import tenant_engine_pool
from server.tunnel import (
    InferenceDisconnectedError,
    InferenceUnavailableError,
    WorkerOfflineError,
    tunnel_manager,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pair_device(client: TestClient, account_key: str, device_id: str, secret: str, name: str = "测试桌面"):
    code_resp = client.post(
        "/api/relay/pairing/codes", headers={"x-server-token": account_key}, json={}
    )
    assert code_resp.status_code == 200, code_resp.text
    code = code_resp.json()["code"]
    claim = client.post(
        "/api/relay/pairing/claim",
        json={
            "code": code,
            "device_id": device_id,
            "device_secret": secret,
            "device_name": name,
        },
    )
    assert claim.status_code == 200, claim.text
    return claim.json()


class PairingAndProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self.user_a, self.key_a = self.env.create_user(name="账号A")
        self.user_b, self.key_b = self.env.create_user(name="账号B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}
        self.device_id = "dev_server_test_0001"
        self.secret = "lfdv_server_test_secret_1234567890"

    def test_pairing_defaults_off_and_code_single_use_expiry_account_binding(self) -> None:
        client = TestClient(app)
        self.addCleanup(client.close)
        paired = _pair_device(client, self.key_a, self.device_id, self.secret, "书房电脑")
        self.assertTrue(paired["ok"])
        self.assertEqual(paired["account"]["id"], self.uid_a)
        self.assertEqual(paired["account"]["name"], "账号A")
        self.assertEqual(paired["device"]["device_id"], self.device_id)
        self.assertEqual(paired["device"]["auth_gen"], 1)
        self.assertEqual(paired["device"]["grants"], {"sync": False, "inference": False})
        self.assertNotIn(self.secret, json.dumps(paired, ensure_ascii=False))

        # 同一配对码不可复用
        code = client.post("/api/relay/pairing/codes", headers=self.ha, json={}).json()["code"]
        first = client.post(
            "/api/relay/pairing/claim",
            json={"code": code, "device_id": "dev_other_0002", "device_secret": "lfdv_" + "x" * 30},
        )
        self.assertEqual(first.status_code, 200, first.text)
        reused = client.post(
            "/api/relay/pairing/claim",
            json={"code": code, "device_id": "dev_other_0003", "device_secret": "lfdv_" + "y" * 30},
        )
        self.assertEqual(reused.status_code, 409, reused.text)

        # 过期配对码
        code2 = client.post("/api/relay/pairing/codes", headers=self.ha, json={}).json()["code"]
        from server.admin_db import hash_api_key

        with sqlite3.connect(str(admin_db.db_path)) as conn:
            conn.execute(
                "UPDATE device_pairing_codes SET expires_at = '2000-01-01T00:00:00+00:00' "
                "WHERE code_hash = ?",
                (hash_api_key(code2),),
            )
        expired = client.post(
            "/api/relay/pairing/claim",
            json={"code": code2, "device_id": "dev_expired_0004", "device_secret": "lfdv_" + "z" * 30},
        )
        self.assertEqual(expired.status_code, 410, expired.text)

        # 已被账号 A 绑定的活跃设备不能直接绑定到账号 B
        code_b = client.post("/api/relay/pairing/codes", headers=self.hb, json={}).json()["code"]
        conflict = client.post(
            "/api/relay/pairing/claim",
            json={"code": code_b, "device_id": self.device_id, "device_secret": self.secret},
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)

        # 列表按账号隔离，且不泄露密钥哈希
        devices_a = client.get("/api/relay/devices", headers=self.ha).json()["devices"]
        devices_b = client.get("/api/relay/devices", headers=self.hb).json()["devices"]
        self.assertTrue(any(d["device_id"] == self.device_id for d in devices_a))
        self.assertFalse(any(d["device_id"] == self.device_id for d in devices_b))
        self.assertNotIn("secret_hash", json.dumps(devices_a))

        # 设备凭据自检可用；错误密钥/错误代次被拒
        me = client.get(
            "/api/relay/device/me",
            headers={"x-device-id": self.device_id, "x-device-token": self.secret},
        )
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json()["device"]["grants"], {"sync": False, "inference": False})
        bad = client.get(
            "/api/relay/device/me",
            headers={"x-device-id": self.device_id, "x-device-token": "lfdv_wrong_secret_123456"},
        )
        self.assertEqual(bad.status_code, 401)

    def test_ws_unpaired_heartbeat_only_and_old_http_tunnel_disabled(self) -> None:
        with TestClient(app) as client:
            headers = {"x-server-token": self.key_a}
            with client.websocket_connect("/ws/relay", headers=headers) as ws:
                first = ws.receive_json()
                self.assertEqual(first["type"], "registered")
                self.assertFalse(first["paired"])
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                    }
                )
                ack = ws.receive_json()
                self.assertEqual(ack["type"], "hello_ack")
                self.assertEqual(ack["mode"], "heartbeat_only")
                self.assertIsNone(ack["node_protocol"])
                self.assertIsNone(ack["sync_protocol"])
                self.assertEqual(ack["grants"], {"sync": False, "inference": False})
                ws.send_json({"type": "ping"})
                self.assertEqual(ws.receive_json()["type"], "pong")

                self.assertFalse(hasattr(tunnel_manager, "dispatch_request"))
                self.assertFalse(hasattr(tunnel_manager, "dispatch_full"))
                self.assertFalse(tunnel_manager.has_inference_node(self.uid_a))

    def test_ws_paired_grants_generation_revoke_and_negotiation(self) -> None:
        device_headers = {
            "x-device-id": self.device_id,
            "x-device-token": self.secret,
        }
        with TestClient(app) as client:
            _pair_device(client, self.key_a, self.device_id, self.secret)
            with client.websocket_connect("/ws/relay", headers=device_headers) as ws:
                first = ws.receive_json()
                self.assertEqual(first["type"], "registered")
                self.assertTrue(first["paired"])
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                        "device_gen": 1,
                    }
                )
                ack = ws.receive_json()
                self.assertEqual(ack["type"], "hello_ack")
                self.assertEqual(ack["mode"], "paired")
                self.assertEqual(ack["node_protocol"], NODE_PROTOCOL_INFER_V1)
                self.assertEqual(ack["sync_protocol"], SYNC_PROTOCOL_V1)
                self.assertEqual(ack["grants"], {"sync": False, "inference": False})
                self.assertFalse(tunnel_manager.has_inference_node(self.uid_a))

                # 未授权推理：dispatch 拒绝且不下发请求
                async def try_infer():
                    try:
                        async for _ in tunnel_manager.dispatch_inference(
                            user_id=self.uid_a,
                            payload={"messages": [{"role": "user", "content": "hi"}], "stream": True},
                        ):
                            pass
                    except InferenceUnavailableError as exc:
                        return exc.code
                    return ""

                self.assertEqual(client.portal.call(try_infer), "NODE_INFERENCE_UNAVAILABLE")

                # 仅开启推理授权，同步仍关闭；代次递增并通知在线设备
                granted = client.post(
                    f"/api/relay/devices/{self.device_id}/grants",
                    headers=self.ha,
                    json={"inference": True},
                )
                self.assertEqual(granted.status_code, 200, granted.text)
                self.assertEqual(granted.json()["device"]["auth_gen"], 2)
                self.assertEqual(
                    granted.json()["device"]["grants"], {"sync": False, "inference": True}
                )
                update = ws.receive_json()
                self.assertEqual(update["type"], "device_updated")
                self.assertEqual(update["device_gen"], 2)
                self.assertEqual(update["grants"], {"sync": False, "inference": True})
                self.assertTrue(tunnel_manager.has_inference_node(self.uid_a))

                # 旧代次握手被拒
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                        "device_gen": 1,
                    }
                )
                err = ws.receive_json()
                self.assertEqual(err["type"], "hello_error")
                self.assertEqual(err["code"], "DEVICE_GENERATION_MISMATCH")
                self.assertEqual(err["device_gen"], 2)

            # 用旧代次重连会被拒绝并给出当前代次
            with client.websocket_connect("/ws/relay", headers=device_headers) as ws:
                self.assertEqual(ws.receive_json()["type"], "registered")
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                        "device_gen": 1,
                    }
                )
                err = ws.receive_json()
                self.assertEqual(err["type"], "hello_error")
                self.assertEqual(err["device_gen"], 2)

            # 用新代次重连，仅推理授权生效；同步协议可协商但未授权
            with client.websocket_connect("/ws/relay", headers=device_headers) as ws:
                self.assertEqual(ws.receive_json()["type"], "registered")
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                        "device_gen": 2,
                    }
                )
                ack = ws.receive_json()
                self.assertEqual(ack["node_protocol"], NODE_PROTOCOL_INFER_V1)
                self.assertEqual(ack["sync_protocol"], SYNC_PROTOCOL_V1)
                self.assertEqual(ack["grants"], {"sync": False, "inference": True})
                # 旧 HTTP 派发已从 TunnelManager 移除
                self.assertFalse(hasattr(tunnel_manager, "dispatch_request"))
                self.assertFalse(hasattr(tunnel_manager, "dispatch_full"))

                # 撤销设备：连接被关闭，授权与代次立即失效
                revoked = client.post(
                    f"/api/relay/devices/{self.device_id}/revoke", headers=self.ha
                )
                self.assertEqual(revoked.status_code, 200, revoked.text)
                self.assertIsNotNone(revoked.json()["device"]["revoked_at"])
                with self.assertRaises(WebSocketDisconnect):
                    ws.receive_json()
                self.assertFalse(tunnel_manager.has_inference_node(self.uid_a))
                self.assertIsNone(admin_db.verify_device_credentials(self.device_id, self.secret))

    def test_account_session_gen_invalidates_device_and_ai_mode_defaults_cloud(self) -> None:
        client = TestClient(app)
        self.addCleanup(client.close)
        _pair_device(client, self.key_a, self.device_id, self.secret)
        self.assertIsNotNone(admin_db.verify_device_credentials(self.device_id, self.secret))
        admin_db.bump_user_session_gen(self.uid_a)
        self.assertIsNone(admin_db.verify_device_credentials(self.device_id, self.secret))
        device_headers = {"x-device-id": self.device_id, "x-device-token": self.secret}
        with self.assertRaises(WebSocketDisconnect):
            with client.websocket_connect("/ws/relay", headers=device_headers) as ws:
                ws.receive_json()

        # 默认模型路由偏好为 cloud
        settings = client.get("/api/settings", headers=self.ha).json()
        self.assertEqual(settings["preferences"]["ai_mode"], "cloud")
        invalid = client.put("/api/settings", headers=self.ha, json={"preferences": {"ai_mode": "weird"}})
        self.assertEqual(invalid.status_code, 400, invalid.text)
        ok = client.put("/api/settings", headers=self.ha, json={"preferences": {"ai_mode": "local"}})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["preferences"]["ai_mode"], "local")


class LoopbackInferenceTests(unittest.TestCase):
    """真实回环 WS：uvicorn 服务端 + websockets 设备端，不调用真实外部模型。"""

    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "batch5-key"
        self.addCleanup(self._restore_env)
        self.user, self.key = self.env.create_user(name="回环用户")
        self.uid = str(self.user["id"])
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws/relay"
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.server.started, "uvicorn 未启动")

    def tearDown(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)

    def _restore_env(self) -> None:
        if self._old_secret is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret

    def test_real_loopback_ws_pairing_grants_stream_cancel_no_replay_and_mode_rules(self) -> None:
        device_id = "dev_loopback_0001"
        secret = "lfdv_loopback_secret_1234567890"
        h = {"x-server-token": self.key}
        with httpx.Client(base_url=self.base_url, timeout=15.0, trust_env=False) as client:
            code = client.post("/api/relay/pairing/codes", headers=h, json={}).json()["code"]
            claim = client.post(
                "/api/relay/pairing/claim",
                json={
                    "code": code,
                    "device_id": device_id,
                    "device_secret": secret,
                    "device_name": "回环测试设备",
                },
            )
            self.assertEqual(claim.status_code, 200, claim.text)
            # 默认关闭，先用 local 模式验证离线报错且绝不调用云端模型
            cloud_calls: list[dict] = []

            async def fake_cloud(request: httpx.Request) -> httpx.Response:
                cloud_calls.append({"url": str(request.url), "body": request.content.decode("utf-8")})
                return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

            set_model_transport(httpx.MockTransport(fake_cloud))
            self.addCleanup(set_model_transport, None)
            saved_cloud = client.put(
                "/api/settings",
                headers=h,
                json={
                    "llm": {
                        "base_url": "https://api.fake.example/v1",
                        "api_key": "sk-loopback-fake",
                        "model": "fake-cloud",
                    },
                    "preferences": {"ai_mode": "local"},
                },
            )
            self.assertEqual(saved_cloud.status_code, 200, saved_cloud.text)
            offline = client.post(
                "/api/courses",
                headers=h,
                json={"topic": "离线本地不应转云", "chapter_count": 1},
            )
            self.assertEqual(offline.status_code, 400, offline.text)
            self.assertEqual(offline.json().get("code"), "LOCAL_NODE_OFFLINE")
            cap = client.get("/api/capabilities", headers=h).json()
            self.assertNotEqual(cap["features"]["course_generate"], "ready")
            self.assertEqual(cloud_calls, [])

            granted = client.post(
                f"/api/relay/devices/{device_id}/grants",
                headers=h,
                json={"inference": True},
            )
            self.assertEqual(granted.status_code, 200, granted.text)
            gen = granted.json()["device"]["auth_gen"]
            self.assertEqual(granted.json()["device"]["grants"], {"sync": False, "inference": True})

            async def scenario() -> None:
                headers = {"x-device-id": device_id, "x-device-token": secret}
                async with websockets.connect(self.ws_url, additional_headers=headers, proxy=None) as ws:
                    first = json.loads(await ws.recv())
                    self.assertEqual(first["type"], "registered")
                    self.assertTrue(first["paired"])
                    await ws.send(json.dumps({
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                        "device_gen": gen,
                    }))
                    ack = json.loads(await ws.recv())
                    self.assertEqual(ack["type"], "hello_ack")
                    self.assertEqual(ack["node_protocol"], NODE_PROTOCOL_INFER_V1)
                    self.assertEqual(ack["sync_protocol"], SYNC_PROTOCOL_V1)
                    self.assertEqual(ack["grants"], {"sync": False, "inference": True})

                    # 1) 云端通过本地节点生成课程大纲（HTTP 仅由云端内部触发）
                    outline = {
                        "title": "本地推理生成课程",
                        "chapters": [{"title": "第一章", "points": ["要点一"]}],
                    }
                    async def device_responder():
                        msg = json.loads(await ws.recv())
                        self.assertEqual(msg["type"], "infer_request")
                        payload = msg["payload"]
                        for forbidden in ("method", "path", "headers", "url", "body"):
                            self.assertNotIn(forbidden, payload)
                        self.assertIn("messages", payload)
                        rid = msg["request_id"]
                        await ws.send(json.dumps({"type": "infer_start", "request_id": rid}))
                        text = json.dumps(outline, ensure_ascii=False)
                        mid = len(text) // 2
                        await ws.send(json.dumps({"type": "infer_delta", "request_id": rid, "text": text[:mid]}))
                        await ws.send(json.dumps({"type": "infer_delta", "request_id": rid, "text": text[mid:]}))
                        await ws.send(json.dumps({
                            "type": "infer_end",
                            "request_id": rid,
                            "status": "ok",
                            "content": text,
                            "tool_calls": [],
                            "usage": {"prompt_tokens": 123, "completion_tokens": 45},
                            "usage_estimated": False,
                        }))

                    responder = asyncio.create_task(device_responder())
                    async with httpx.AsyncClient(base_url=self.base_url, timeout=20.0, trust_env=False) as ac:
                        resp = await ac.post(
                            "/api/courses",
                            headers=h,
                            json={"topic": "本地推理课程", "chapter_count": 1},
                        )
                    await responder
                    self.assertEqual(resp.status_code, 200, resp.text)
                    body = resp.json()
                    self.assertEqual(body["course"]["title"], "本地推理生成课程")
                    self.assertEqual(len(body["outline"]), 1)
                    self.assertEqual(cloud_calls, [])

                    # 验证 attempt 落库：model=local-node、实际用量来自桌面
                    await asyncio.sleep(0.05)
                    with sqlite3.connect(str(tenant_engine_pool.db_path_for(self.uid))) as conn:
                        row = conn.execute(
                            "SELECT status, model, prompt_tokens, completion_tokens, total_tokens "
                            "FROM model_attempts ORDER BY started_at DESC LIMIT 1"
                        ).fetchone()
                    self.assertEqual(row, ("ok", "local-node", 123, 45, 168))

                    # 2) 取消：云端取消推理会下发 infer_cancel，桌面回 cancelled，不重放
                    cancel_payload = {
                        "messages": [{"role": "user", "content": "取消测试"}],
                        "stream": True,
                    }
                    async def consume_cancel():
                        async for _ in tunnel_manager.dispatch_inference(
                            user_id=self.uid, payload=cancel_payload, timeout=5.0
                        ):
                            pass

                    task = asyncio.create_task(consume_cancel())
                    req = json.loads(await ws.recv())
                    self.assertEqual(req["type"], "infer_request")
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    cancel_frame = json.loads(await ws.recv())
                    self.assertEqual(cancel_frame["type"], "infer_cancel")
                    self.assertEqual(cancel_frame["request_id"], req["request_id"])
                    await ws.send(json.dumps({
                        "type": "infer_end",
                        "request_id": req["request_id"],
                        "status": "cancelled",
                        "content": "",
                        "tool_calls": [],
                        "usage": {},
                    }))

                    # 3) 断线不重放：下发后立刻断线，dispatch 报连接断开；重连后无旧请求
                    async def consume_disconnect():
                        async for _ in tunnel_manager.dispatch_inference(
                            user_id=self.uid,
                            payload={"messages": [{"role": "user", "content": "断线测试"}], "stream": True},
                            timeout=5.0,
                        ):
                            pass

                    task2 = asyncio.create_task(consume_disconnect())
                    req2 = json.loads(await ws.recv())
                    self.assertEqual(req2["type"], "infer_request")
                    await ws.close()
                    with self.assertRaises(InferenceDisconnectedError):
                        await task2

                # 重连新连接：不会再收到旧 request，只能重新握手
                async with websockets.connect(self.ws_url, additional_headers=headers, proxy=None) as ws2:
                    self.assertEqual(json.loads(await ws2.recv())["type"], "registered")
                    await ws2.send(json.dumps({
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                        "device_gen": gen,
                    }))
                    self.assertEqual(json.loads(await ws2.recv())["type"], "hello_ack")
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(ws2.recv(), timeout=0.4)

            asyncio.run(scenario())

            # local 离线（设备已断线）仍不回退云端
            offline2 = client.post(
                "/api/courses",
                headers=h,
                json={"topic": "断线后不转云", "chapter_count": 1},
            )
            self.assertEqual(offline2.status_code, 400, offline2.text)
            self.assertEqual(offline2.json().get("code"), "LOCAL_NODE_OFFLINE")
            self.assertEqual(cloud_calls, [])

            # auto 在节点离线时允许使用已配置云端（用户允许范围内）
            auto_set = client.put(
                "/api/settings",
                headers=h,
                json={"preferences": {"ai_mode": "auto"}},
            )
            self.assertEqual(auto_set.status_code, 200, auto_set.text)

            async def fake_cloud_outline(request: httpx.Request) -> httpx.Response:
                cloud_calls.append({"url": str(request.url), "body": request.content.decode("utf-8")})
                content = json.dumps(
                    {
                        "title": "云端回退课程",
                        "chapters": [{"title": "云端章", "points": ["云要点"]}],
                    },
                    ensure_ascii=False,
                )
                return httpx.Response(
                    200,
                    json={
                        "choices": [{"message": {"content": content}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    },
                )

            set_model_transport(httpx.MockTransport(fake_cloud_outline))
            auto_resp = client.post(
                "/api/courses",
                headers=h,
                json={"topic": "自动回退", "chapter_count": 1},
            )
            self.assertEqual(auto_resp.status_code, 200, auto_resp.text)
            self.assertEqual(auto_resp.json()["course"]["title"], "云端回退课程")
            self.assertEqual(len(cloud_calls), 1)


if __name__ == "__main__":
    unittest.main()
