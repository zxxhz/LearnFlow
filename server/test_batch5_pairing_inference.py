"""批次 5 定向验收：设备绑定、同步授权、推理授权彻底移除与网页端只走云端模型。"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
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
from server.tunnel import InferenceUnavailableError, tunnel_manager


def _pair_device(client: TestClient, account_key: str, device_id: str, secret: str, name: str = "测试桌面"):
    bind = client.post(
        "/api/relay/devices/bind",
        headers={"x-server-token": account_key},
        json={
            "device_id": device_id,
            "device_secret": secret,
            "device_name": name,
        },
    )
    assert bind.status_code == 200, bind.text
    return bind.json()


class PairingAndProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "batch5-key"
        self.addCleanup(self._restore_env)
        self.user_a, self.key_a = self.env.create_user(name="账号A")
        self.user_b, self.key_b = self.env.create_user(name="账号B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}
        self.device_id = "dev_server_test_0001"
        self.secret = "lfdv_server_test_secret_1234567890"

    def _restore_env(self) -> None:
        set_model_transport(None)
        if self._old_secret is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret

    def test_bind_defaults_sync_on_inference_off_and_account_binding(self) -> None:
        client = TestClient(app)
        self.addCleanup(client.close)
        paired = _pair_device(client, self.key_a, self.device_id, self.secret, "书房电脑")
        self.assertTrue(paired["ok"])
        self.assertEqual(paired["account"]["id"], self.uid_a)
        self.assertEqual(paired["account"]["name"], "账号A")
        self.assertEqual(paired["device"]["device_id"], self.device_id)
        self.assertEqual(paired["device"]["auth_gen"], 1)
        self.assertEqual(paired["device"]["grants"], {"sync": True, "inference": False})
        self.assertNotIn(self.secret, json.dumps(paired, ensure_ascii=False))

        # 旧配对码端点已移除
        old_codes = client.post("/api/relay/pairing/codes", headers=self.ha, json={})
        self.assertIn(old_codes.status_code, (404, 405), old_codes.text)
        old_claim = client.post(
            "/api/relay/pairing/claim",
            headers=self.ha,
            json={
                "code": "lfp_legacy_removed_code",
                "device_id": "dev_legacy_0001",
                "device_secret": "lfdv_" + "x" * 30,
            },
        )
        self.assertIn(old_claim.status_code, (404, 405), old_claim.text)

        # 同账号重新绑定同一设备：代次递增，设备名与默认授权按参数更新
        rebound = client.post(
            "/api/relay/devices/bind",
            headers=self.ha,
            json={
                "device_id": self.device_id,
                "device_secret": self.secret,
                "device_name": "书房电脑2",
            },
        )
        self.assertEqual(rebound.status_code, 200, rebound.text)
        self.assertEqual(rebound.json()["device"]["auth_gen"], 2)
        self.assertEqual(rebound.json()["device"]["device_name"], "书房电脑2")
        self.assertEqual(rebound.json()["device"]["grants"], {"sync": True, "inference": False})

        # 已被账号 A 绑定的活跃设备不能直接绑定到账号 B
        conflict = client.post(
            "/api/relay/devices/bind",
            headers=self.hb,
            json={"device_id": self.device_id, "device_secret": self.secret},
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
        self.assertEqual(me.json()["device"]["grants"], {"sync": True, "inference": False})
        bad = client.get(
            "/api/relay/device/me",
            headers={"x-device-id": self.device_id, "x-device-token": "lfdv_wrong_secret_123456"},
        )
        self.assertEqual(bad.status_code, 401)

    def test_admin_db_bind_always_writes_inference_zero(self) -> None:
        status, device = admin_db.bind_device_by_account(
            user_id=self.uid_a,
            device_id="dev_force_zero_0001",
            device_secret_hash="hash",
            device_name="强制关闭",
            sync_granted=True,
            inference_granted=True,
        )
        self.assertEqual(status, "ok")
        assert device is not None
        self.assertEqual(device["grants"], {"sync": True, "inference": False})
        self.assertFalse(device["inference_granted"])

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
                self.assertIsNone(tunnel_manager.get_inference_worker(self.uid_a))

    def test_ws_paired_inference_grant_removed_and_sync_only(self) -> None:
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
                self.assertEqual(ack["grants"], {"sync": True, "inference": False})
                self.assertFalse(tunnel_manager.has_inference_node(self.uid_a))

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

                # 不允许再开启推理授权：仅传 inference 返回 400
                for payload in ({"inference": True}, {"inference": False}, {}):
                    rejected = client.post(
                        f"/api/relay/devices/{self.device_id}/grants",
                        headers=self.ha,
                        json=payload,
                    )
                    self.assertEqual(rejected.status_code, 400, rejected.text)
                    self.assertIn("仅支持调整同步授权", rejected.text)

                # 同步授权仍可调整；夹带 inference=True 也会被忽略并固定关闭
                updated = client.post(
                    f"/api/relay/devices/{self.device_id}/grants",
                    headers=self.ha,
                    json={"sync": False, "inference": True},
                )
                self.assertEqual(updated.status_code, 200, updated.text)
                self.assertEqual(updated.json()["device"]["auth_gen"], 2)
                self.assertEqual(
                    updated.json()["device"]["grants"], {"sync": False, "inference": False}
                )
                # 撤销同步授权时立即断开设备连接
                with self.assertRaises(WebSocketDisconnect):
                    ws.receive_json()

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

            # 用新代次重连：同步授权生效，推理仍固定关闭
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
                self.assertEqual(ack["grants"], {"sync": False, "inference": False})
                self.assertFalse(hasattr(tunnel_manager, "dispatch_request"))
                self.assertFalse(hasattr(tunnel_manager, "dispatch_full"))

                revoked = client.post(
                    f"/api/relay/devices/{self.device_id}/revoke", headers=self.ha
                )
                self.assertEqual(revoked.status_code, 200, revoked.text)
                self.assertIsNotNone(revoked.json()["device"]["revoked_at"])
                with self.assertRaises(WebSocketDisconnect):
                    ws.receive_json()
                self.assertFalse(tunnel_manager.has_inference_node(self.uid_a))
                self.assertIsNone(admin_db.verify_device_credentials(self.device_id, self.secret))

    def test_account_session_gen_invalidates_device_and_ai_mode_forced_cloud(self) -> None:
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

        # 默认模型路由偏好为 cloud；请求传入 local/auto/任意值都统一固定为 cloud
        settings = client.get("/api/settings", headers=self.ha).json()
        self.assertEqual(settings["preferences"]["ai_mode"], "cloud")
        for value in ("local", "auto", "weird"):
            ok = client.put(
                "/api/settings", headers=self.ha, json={"preferences": {"ai_mode": value}}
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["preferences"]["ai_mode"], "cloud")

    def test_web_never_borrows_online_desktop_node(self) -> None:
        client = TestClient(app)
        self.addCleanup(client.close)
        _pair_device(client, self.key_a, self.device_id, self.secret)
        cloud_calls: list[dict] = []

        def fake_cloud_outline(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            cloud_calls.append({"url": str(request.url), "payload": payload})
            content = json.dumps(
                {
                    "title": "云端模型课程",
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
        saved = client.put(
            "/api/settings",
            headers=self.ha,
            json={
                "llm": {
                    "base_url": "https://api.fake.example/v1",
                    "api_key": "sk-web-only-cloud",
                    "model": "fake-cloud",
                },
                "preferences": {"ai_mode": "local"},
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["preferences"]["ai_mode"], "cloud")

        device_headers = {"x-device-id": self.device_id, "x-device-token": self.secret}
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
            ack = ws.receive_json()
            self.assertEqual(ack["type"], "hello_ack")
            self.assertFalse(tunnel_manager.has_inference_node(self.uid_a))

            # 即使桌面节点在线且请求 ai_mode=local，网页端也只用云端模型
            resp = client.post(
                "/api/courses",
                headers=self.ha,
                json={"topic": "网页端只走云端", "chapter_count": 1},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["course"]["title"], "云端模型课程")
            self.assertEqual(len(cloud_calls), 1)
            self.assertEqual(cloud_calls[0]["payload"]["model"], "fake-cloud")

            # 设备端不应收到任何 infer_request；ping 的下一条消息必须是 pong
            ws.send_json({"type": "ping"})
            self.assertEqual(ws.receive_json()["type"], "pong")

            # auto 同样固定为 cloud
            auto_set = client.put(
                "/api/settings",
                headers=self.ha,
                json={"preferences": {"ai_mode": "auto"}},
            )
            self.assertEqual(auto_set.status_code, 200, auto_set.text)
            self.assertEqual(auto_set.json()["preferences"]["ai_mode"], "cloud")

            # 清空云端模型名：即使桌面节点在线也报 MODEL_NOT_CONFIGURED，而不是 LOCAL_NODE_OFFLINE
            cleared = client.put(
                "/api/settings", headers=self.ha, json={"llm": {"model": ""}}
            )
            self.assertEqual(cleared.status_code, 200, cleared.text)
            missing = client.post(
                "/api/courses",
                headers=self.ha,
                json={"topic": "未配置云端模型", "chapter_count": 1},
            )
            self.assertEqual(missing.status_code, 400, missing.text)
            self.assertEqual(missing.json().get("code"), "MODEL_NOT_CONFIGURED")
            self.assertEqual(len(cloud_calls), 1)
            ws.send_json({"type": "ping"})
            self.assertEqual(ws.receive_json()["type"], "pong")


if __name__ == "__main__":
    unittest.main()
