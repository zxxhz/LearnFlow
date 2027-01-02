"""批次 5 首轮本地端定向验收：本机管理员配对、固定设备身份、专用推理 worker 与真实回环 WS。"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="lf-local-batch5-"))
os.environ.setdefault("APP_DATA_DIR", str(_TMP))
os.environ["APP_OPEN_BROWSER"] = "false"
atexit.register(lambda: shutil.rmtree(_TMP, ignore_errors=True))

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.main import app  # noqa: E402

from learnflow_core.relay_protocol import (  # noqa: E402
    NODE_PROTOCOL_INFER_V1,
    SYNC_PROTOCOL_V1,
    negotiate_protocols,
)
from app.services import desktop_auth  # noqa: E402
from app.services.desktop_auth import DESKTOP_ADMIN_HEADER, DESKTOP_ADMIN_TOKEN_ENV  # noqa: E402
from app.services.llm.errors import LLMNotConfiguredError  # noqa: E402
from app.services.relay import client as client_module  # noqa: E402
from app.services.relay.client import relay_client  # noqa: E402
from app.services.relay.config import (  # noqa: E402
    get_relay_config,
    save_relay_config,
    update_relay_config,
)
from app.services.relay.device import (  # noqa: E402
    device_identity_path,
    load_or_create_device_identity,
)
from app.services.relay.worker import (  # noqa: E402
    handle_inference_request,
    set_local_inference_stream_override,
)

ADMIN_TOKEN = "batch5-desktop-admin-token-123456"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class FakeCloud:
    """真实回环 HTTP + WS 云端替身：不调用任何外部模型。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state: dict = {}
        self.received: list[dict] = []
        self.ws: WebSocket | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.registered = threading.Event()
        self.hello_done = threading.Event()
        self.port = _free_port()
        self.app = self._build_app()
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="off"
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        assert self.server.started

    def reset(self, *, access_key: str = "lfk_local_test_access_key_123456", device=None) -> None:
        with self.lock:
            self.received.clear()
        self.ws = None
        self.registered.clear()
        self.hello_done.clear()
        self.state = {
            "access_key": access_key,
            "device": device,
            "account": {"id": "acc_local_1", "name": "本地测试账号"},
        }

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)

    def _build_app(self) -> FastAPI:
        cloud = FastAPI()

        @cloud.post("/api/relay/devices/bind")
        async def bind_device(request: Request):
            body = await request.json()
            with self.lock:
                expected_key = self.state.get("access_key")
                if not expected_key or request.headers.get("x-server-token") != expected_key:
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "无效的访问密钥 (Invalid Relay Key)"},
                    )
                if "access_key" in body or "code" in body:
                    return JSONResponse(
                        status_code=400,
                        content={"detail": {"code": "BIND_INVALID", "message": "绑定参数无效"}},
                    )
                device = {
                    "device_id": body["device_id"],
                    "device_secret": body["device_secret"],
                    "device_name": body.get("device_name") or "",
                    "auth_gen": 1,
                    "grants": {"sync": True, "inference": False},
                    "paired_at": "2027-01-01T00:00:00+00:00",
                }
                self.state["device"] = device
                return {
                    "ok": True,
                    "account": dict(self.state["account"]),
                    "device": {
                        "device_id": device["device_id"],
                        "device_name": device["device_name"],
                        "auth_gen": device["auth_gen"],
                        "grants": dict(device["grants"]),
                        "paired_at": device["paired_at"],
                    },
                    "supported_protocols": {"node": [NODE_PROTOCOL_INFER_V1], "sync": [SYNC_PROTOCOL_V1]},
                }

        @cloud.get("/api/relay/device/me")
        async def device_me(request: Request):
            with self.lock:
                device = self.state.get("device")
                if not device or request.headers.get("x-device-id") != device["device_id"] or request.headers.get("x-device-token") != device["device_secret"]:
                    return JSONResponse(status_code=401, content={"detail": "unauthorized"})
                return {
                    "ok": True,
                    "account": dict(self.state["account"]),
                    "device": {
                        "device_id": device["device_id"],
                        "device_name": device["device_name"],
                        "auth_gen": device["auth_gen"],
                        "grants": dict(device["grants"]),
                        "paired_at": device["paired_at"],
                        "revoked_at": None,
                    },
                    "supported_protocols": {"node": [NODE_PROTOCOL_INFER_V1], "sync": [SYNC_PROTOCOL_V1]},
                }

        @cloud.websocket("/ws/relay")
        async def ws_relay(ws: WebSocket):
            device = self.state.get("device")
            ok = bool(
                device
                and ws.headers.get("x-device-id") == device["device_id"]
                and ws.headers.get("x-device-token") == device["device_secret"]
            )
            if not ok:
                await ws.close(code=4401)
                return
            await ws.accept()
            self.loop = asyncio.get_running_loop()
            self.ws = ws
            await ws.send_text(json.dumps({"type": "registered", "status": "ok", "paired": True}))
            self.registered.set()
            try:
                while True:
                    raw = await ws.receive_text()
                    msg = json.loads(raw)
                    with self.lock:
                        self.received.append(msg)
                    mtype = msg.get("type")
                    if mtype == "hello":
                        with self.lock:
                            current = self.state.get("device") or {}
                        gen = int(current.get("auth_gen") or 0)
                        if msg.get("device_gen") != gen:
                            await ws.send_text(json.dumps({
                                "type": "hello_error",
                                "code": "DEVICE_GENERATION_MISMATCH",
                                "device_gen": gen,
                                "grants": current.get("grants") or {},
                            }))
                            await ws.close(code=4403)
                            return
                        neg = negotiate_protocols(msg.get("node_protocols"), msg.get("sync_protocols"))
                        await ws.send_text(json.dumps({
                            "type": "hello_ack",
                            "ok": True,
                            "mode": "paired",
                            "paired": True,
                            "device_id": current["device_id"],
                            "device_name": current.get("device_name") or "",
                            "device_gen": gen,
                            "account": dict(self.state["account"]),
                            "node_protocol": neg["node_protocol"],
                            "sync_protocol": neg["sync_protocol"],
                            "grants": dict(current.get("grants") or {}),
                        }))
                        self.hello_done.set()
                    elif mtype == "ping":
                        await ws.send_text(json.dumps({"type": "pong", "timestamp": msg.get("timestamp")}))
            except WebSocketDisconnect:
                pass
            except Exception:
                pass
            finally:
                if self.ws is ws:
                    self.ws = None

        return cloud

    def send_frame(self, frame: dict) -> None:
        ws = self.ws
        loop = self.loop
        assert ws is not None and loop is not None, "设备尚未连接"
        fut = asyncio.run_coroutine_threadsafe(ws.send_text(json.dumps(frame, ensure_ascii=False)), loop)
        fut.result(timeout=5)

    def close_ws(self) -> None:
        ws = self.ws
        loop = self.loop
        if ws is not None and loop is not None:
            fut = asyncio.run_coroutine_threadsafe(ws.close(code=1011), loop)
            fut.result(timeout=5)

    def wait_received(self, predicate, timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                for msg in self.received:
                    if predicate(msg):
                        return msg
            time.sleep(0.02)
        raise AssertionError(f"未在 {timeout}s 内收到期望帧，已收到: {self.received!r}")

    def received_matching(self, predicate) -> list[dict]:
        with self.lock:
            return [m for m in self.received if predicate(m)]


def _reset_local_state() -> None:
    data_dir = settings.data_dir
    for name in ("relay_client_config.json", "device_identity.json"):
        path = data_dir / name
        if path.exists():
            path.unlink()
    relay_client.status = "disconnected"
    relay_client.last_error = None
    relay_client.node_protocol = None
    relay_client.sync_protocol = None
    relay_client.negotiated_mode = None
    relay_client.server_grants = {"sync": False, "inference": False}
    relay_client._active_worker_tasks.clear()  # noqa: SLF001
    relay_client._send_queue = asyncio.Queue()  # noqa: SLF001


class LocalBatch5Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cloud = FakeCloud()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cloud.stop()

    def setUp(self) -> None:
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN
        desktop_auth.reset_desktop_sessions()
        set_local_inference_stream_override(None)
        _reset_local_state()
        self.cloud.reset()
        self.addCleanup(set_local_inference_stream_override, None)
        self.addCleanup(_reset_local_state)

    def _client(self, host: str = "127.0.0.1"):
        return TestClient(app, base_url="http://127.0.0.1:8420", client=(host, 50000))

    def _seed_paired_config(self, *, inference: bool = True, sync: bool = False) -> dict:
        identity = load_or_create_device_identity()
        device = {
            "device_id": identity["device_id"],
            "device_secret": identity["device_secret"],
            "device_name": "本机测试设备",
            "auth_gen": 1,
            "grants": {"sync": sync, "inference": inference},
            "paired_at": "2027-01-01T00:00:00+00:00",
        }
        self.cloud.reset(device=device)
        update_relay_config(
            enabled=True,
            server_url=f"http://127.0.0.1:{self.cloud.port}",
            paired=True,
            account_id="acc_local_1",
            account_name="本地测试账号",
            device_name="本机测试设备",
            device_gen=1,
            inference_granted=inference,
            sync_granted=sync,
            paired_at="2027-01-01T00:00:00+00:00",
        )
        return device

    def test_bind_requires_local_admin_fixed_identity_and_default_grants(self) -> None:
        access_key = "lfk_local_test_access_key_123456"
        with self._client() as client:
            admin_headers = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
            # 本机普通浏览器不能发起绑定
            denied = client.post(
                "/api/relay/devices/bind",
                json={"access_key": access_key},
            )
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json()["code"], "ADMIN_SCOPE_REQUIRED")
            remote = self._client("192.168.1.50")
            self.assertIn(
                remote.post(
                    "/api/relay/devices/bind",
                    headers=admin_headers,
                    json={"access_key": access_key},
                ).status_code,
                (401, 403),
            )
            remote.close()

            # 旧本地配对码端点已移除
            legacy = client.post(
                "/api/relay/pairing/claim",
                headers=admin_headers,
                json={"pairing_code": "lfp_local_test_code_123456"},
            )
            self.assertIn(legacy.status_code, (404, 405), legacy.text)

            identity = load_or_create_device_identity()
            # 固定设备身份持久化；Windows 下设备密钥不得明文落盘
            raw_identity = device_identity_path().read_text(encoding="utf-8")
            if os.name == "nt":
                self.assertNotIn(identity["device_secret"], raw_identity)
                self.assertTrue(raw_identity.find("dpapi:") >= 0)
            self.assertEqual(load_or_create_device_identity()["device_id"], identity["device_id"])
            self.assertEqual(load_or_create_device_identity()["device_secret"], identity["device_secret"])

            bound = client.post(
                "/api/relay/devices/bind",
                headers=admin_headers,
                json={
                    "access_key": access_key,
                    "server_url": f"http://127.0.0.1:{self.cloud.port}",
                    "device_name": "书房电脑",
                },
            )
            self.assertEqual(bound.status_code, 200, bound.text)
            body = bound.json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["paired"])
            self.assertEqual(body["account"]["id"], "acc_local_1")
            self.assertEqual(body["grants"], {"sync": True, "inference": False})
            self.assertEqual(body["device_gen"], 1)
            self.assertNotIn(identity["device_secret"], json.dumps(body, ensure_ascii=False))
            self.assertNotIn("lfdv_", json.dumps(body, ensure_ascii=False))
            self.assertNotIn(access_key, json.dumps(body, ensure_ascii=False))
            # 访问密钥绝不落盘：server_token 为空，配置文件中不含 access_key
            config_path = settings.data_dir / "relay_client_config.json"
            self.assertTrue(config_path.is_file())
            config_text = config_path.read_text(encoding="utf-8")
            self.assertNotIn(access_key, config_text)
            config_data = json.loads(config_text)
            self.assertEqual(config_data["server_token"], "")
            self.assertTrue(config_data["paired"])
            # 绑定后客户端真实回环连上云端并完成握手；默认同步开启、推理关闭
            self.assertTrue(self.cloud.registered.wait(5.0))
            self.assertTrue(self.cloud.hello_done.wait(5.0))
            # 等待客户端记录握手结果
            deadline = time.time() + 5
            while time.time() < deadline and relay_client.node_protocol is None:
                time.sleep(0.02)
            self.assertEqual(relay_client.node_protocol, NODE_PROTOCOL_INFER_V1)
            self.assertEqual(relay_client.sync_protocol, SYNC_PROTOCOL_V1)
            self.assertEqual(relay_client.server_grants, {"sync": True, "inference": False})
            status = client.get("/api/relay/status", headers=admin_headers).json()
            self.assertTrue(status["paired"])
            self.assertEqual(status["grants"], {"sync": True, "inference": False})
            self.assertNotIn(identity["device_secret"], json.dumps(status, ensure_ascii=False))
            self.assertNotIn(access_key, json.dumps(status, ensure_ascii=False))

            # 清除本地配置后固定设备身份不变
            save_relay_config(get_relay_config())
            identity_file = device_identity_path()
            self.assertTrue(identity_file.is_file())
            self.assertEqual(load_or_create_device_identity()["device_id"], identity["device_id"])

            # 刷新授权状态：即使云端返回历史推理授权，桌面端也固定关闭
            with self.cloud.lock:
                self.cloud.state["device"]["grants"] = {"sync": False, "inference": True}
                self.cloud.state["device"]["auth_gen"] = 2
            refreshed = client.post("/api/relay/pairing/refresh", headers=admin_headers)
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertTrue(refreshed.json()["refresh"]["ok"])
            self.assertEqual(refreshed.json()["device_gen"], 2)
            self.assertEqual(refreshed.json()["grants"], {"sync": False, "inference": False})
            self.assertFalse(get_relay_config().inference_granted)

    def test_receiver_ignores_infer_request_and_never_runs_local_model(self) -> None:
        # 即使本地/云端历史配置仍带推理授权，客户端也绝不执行本机 LLM
        self._seed_paired_config(inference=True)
        model_called = {"count": 0}

        async def stream_ok(messages, options):
            model_called["count"] += 1
            yield {"type": "delta", "text": "不应执行"}
            yield {"type": "message_end", "content": "不应执行", "tool_calls": []}

        set_local_inference_stream_override(stream_ok)
        with self._client() as client:
            self.assertTrue(self.cloud.registered.wait(5.0))
            self.assertTrue(self.cloud.hello_done.wait(5.0))
            deadline = time.time() + 5
            while time.time() < deadline and relay_client.node_protocol is None:
                time.sleep(0.02)
            self.assertEqual(relay_client.node_protocol, NODE_PROTOCOL_INFER_V1)
            self.assertEqual(relay_client.server_grants, {"sync": False, "inference": False})

            # 1) 收到 infer_request：回 NODE_INFERENCE_DISABLED，不调用本机模型
            self.cloud.send_frame({
                "type": "infer_request",
                "request_id": "req-disabled",
                "device_gen": 1,
                "payload": {"messages": [{"role": "user", "content": "hi"}], "stream": True},
            })
            err = self.cloud.wait_received(
                lambda m: m.get("type") == "infer_error" and m.get("request_id") == "req-disabled"
            )
            self.assertEqual(err["code"], "NODE_INFERENCE_DISABLED")
            time.sleep(0.2)
            self.assertEqual(model_called["count"], 0)
            self.assertEqual(
                self.cloud.received_matching(
                    lambda m: m.get("type") in ("infer_start", "infer_delta", "infer_end")
                ),
                [],
            )

            # 2) infer_cancel 被忽略，连接保持可用
            self.cloud.send_frame({"type": "infer_cancel", "request_id": "req-disabled"})
            self.cloud.send_frame({"type": "ping", "timestamp": time.time()})
            self.cloud.wait_received(lambda m: m.get("type") == "pong")
            self.assertEqual(model_called["count"], 0)

            # 3) 旧 HTTP 请求帧仍被拒绝
            self.cloud.send_frame({
                "type": "request",
                "request_id": "legacy-ws",
                "method": "POST",
                "path": "/api/executions",
                "body": {},
            })
            legacy_err = self.cloud.wait_received(
                lambda m: m.get("type") == "infer_error" and m.get("request_id") == "legacy-ws"
            )
            self.assertEqual(legacy_err["code"], "UNSUPPORTED_FRAME")

            # 4) 状态接口中 grants.inference 固定 False
            admin_headers = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
            status = client.get("/api/relay/status", headers=admin_headers).json()
            self.assertEqual(status["grants"], {"sync": False, "inference": False})


if __name__ == "__main__":
    unittest.main(verbosity=2)
