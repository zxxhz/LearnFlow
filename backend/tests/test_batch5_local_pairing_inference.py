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

    def reset(self, *, pair_code: str = "lfp_local_test_code_123456", device=None) -> None:
        with self.lock:
            self.received.clear()
        self.ws = None
        self.registered.clear()
        self.hello_done.clear()
        self.state = {
            "pair_code": pair_code,
            "device": device,
            "account": {"id": "acc_local_1", "name": "本地测试账号"},
        }

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)

    def _build_app(self) -> FastAPI:
        cloud = FastAPI()

        @cloud.post("/api/relay/pairing/claim")
        async def claim(request: Request):
            body = await request.json()
            with self.lock:
                code = self.state.get("pair_code")
                if body.get("code") != code:
                    return JSONResponse(status_code=404, content={"detail": {"code": "PAIRING_CODE_INVALID", "message": "配对码无效"}})
                device = {
                    "device_id": body["device_id"],
                    "device_secret": body["device_secret"],
                    "device_name": body.get("device_name") or "",
                    "auth_gen": 1,
                    "grants": {"sync": False, "inference": False},
                    "paired_at": "2027-01-01T00:00:00+00:00",
                }
                self.state["device"] = device
                self.state["pair_code"] = None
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

    def test_pairing_requires_local_admin_fixed_identity_and_default_grants_off(self) -> None:
        with self._client() as client:
            admin_headers = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
            # 本机普通浏览器不能发起配对
            denied = client.post(
                "/api/relay/pairing/claim",
                json={"pairing_code": "lfp_local_test_code_123456"},
            )
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json()["code"], "ADMIN_SCOPE_REQUIRED")
            remote = self._client("192.168.1.50")
            self.assertIn(
                remote.post(
                    "/api/relay/pairing/claim",
                    headers=admin_headers,
                    json={"pairing_code": "lfp_local_test_code_123456"},
                ).status_code,
                (401, 403),
            )
            remote.close()

            identity = load_or_create_device_identity()
            # 固定设备身份持久化；Windows 下设备密钥不得明文落盘
            raw_identity = device_identity_path().read_text(encoding="utf-8")
            if os.name == "nt":
                self.assertNotIn(identity["device_secret"], raw_identity)
                self.assertTrue(raw_identity.find("dpapi:") >= 0)
            self.assertEqual(load_or_create_device_identity()["device_id"], identity["device_id"])
            self.assertEqual(load_or_create_device_identity()["device_secret"], identity["device_secret"])

            claimed = client.post(
                "/api/relay/pairing/claim",
                headers=admin_headers,
                json={
                    "pairing_code": "lfp_local_test_code_123456",
                    "server_url": f"http://127.0.0.1:{self.cloud.port}",
                    "device_name": "书房电脑",
                },
            )
            self.assertEqual(claimed.status_code, 200, claimed.text)
            body = claimed.json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["paired"])
            self.assertEqual(body["account"]["id"], "acc_local_1")
            self.assertEqual(body["grants"], {"sync": False, "inference": False})
            self.assertEqual(body["device_gen"], 1)
            self.assertNotIn(identity["device_secret"], json.dumps(body, ensure_ascii=False))
            self.assertNotIn("lfdv_", json.dumps(body, ensure_ascii=False))
            # 配对后客户端真实回环连上云端并完成握手，授权仍默认关闭
            self.assertTrue(self.cloud.registered.wait(5.0))
            self.assertTrue(self.cloud.hello_done.wait(5.0))
            # 等待客户端记录握手结果
            deadline = time.time() + 5
            while time.time() < deadline and relay_client.node_protocol is None:
                time.sleep(0.02)
            self.assertEqual(relay_client.node_protocol, NODE_PROTOCOL_INFER_V1)
            self.assertEqual(relay_client.sync_protocol, SYNC_PROTOCOL_V1)
            self.assertEqual(relay_client.server_grants, {"sync": False, "inference": False})
            status = client.get("/api/relay/status", headers=admin_headers).json()
            self.assertTrue(status["paired"])
            self.assertEqual(status["grants"], {"sync": False, "inference": False})
            self.assertNotIn(identity["device_secret"], json.dumps(status, ensure_ascii=False))

            # 清除本地配置后固定设备身份不变
            save_relay_config(get_relay_config())
            identity_file = device_identity_path()
            self.assertTrue(identity_file.is_file())
            self.assertEqual(load_or_create_device_identity()["device_id"], identity["device_id"])

            # 刷新授权状态（云端开启推理）
            with self.cloud.lock:
                self.cloud.state["device"]["grants"] = {"sync": False, "inference": True}
                self.cloud.state["device"]["auth_gen"] = 2
            refreshed = client.post("/api/relay/pairing/refresh", headers=admin_headers)
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertTrue(refreshed.json()["refresh"]["ok"])
            self.assertEqual(refreshed.json()["device_gen"], 2)
            self.assertEqual(refreshed.json()["grants"], {"sync": False, "inference": True})

    def test_real_loopback_ws_stream_cancel_error_legacy_reject_and_no_replay(self) -> None:
        self._seed_paired_config(inference=True)
        frames: list[dict] = []

        async def stream_ok(messages, options):
            yield {"type": "delta", "text": "你好"}
            yield {"type": "delta", "text": "世界"}
            yield {"type": "message_end", "content": "你好世界", "tool_calls": []}

        async def stream_slow(messages, options):
            yield {"type": "delta", "text": "部分"}
            await asyncio.sleep(10)
            yield {"type": "message_end", "content": "不应到达", "tool_calls": []}

        async def stream_error(messages, options):
            raise LLMNotConfiguredError()
            yield {"type": "delta", "text": ""}  # pragma: no cover

        # 先直接测试 worker 拒绝旧 HTTP 帧与非法 payload
        async def direct_worker_checks():
            async def send(msg):
                frames.append(msg)

            await handle_inference_request(
                send,
                {"type": "request", "request_id": "legacy1", "method": "POST", "path": "/api/executions"},
                authorized=True,
            )
            await handle_inference_request(
                send,
                {
                    "type": "infer_request",
                    "request_id": "bad1",
                    "payload": {
                        "messages": [{"role": "user", "content": "x"}],
                        "method": "POST",
                        "path": "/api/system",
                    },
                },
                authorized=True,
            )
            await handle_inference_request(
                send,
                {
                    "type": "infer_request",
                    "request_id": "unauth1",
                    "payload": {"messages": [{"role": "user", "content": "x"}]},
                },
                authorized=False,
            )

        asyncio.run(direct_worker_checks())
        self.assertEqual(frames[0]["type"], "infer_error")
        self.assertEqual(frames[0]["code"], "UNSUPPORTED_FRAME")
        self.assertEqual(frames[1]["code"], "INVALID_INFERENCE_PAYLOAD")
        self.assertEqual(frames[2]["code"], "INFERENCE_NOT_AUTHORIZED")

        with self._client() as client:
            self.assertTrue(self.cloud.registered.wait(5.0))
            self.assertTrue(self.cloud.hello_done.wait(5.0))
            deadline = time.time() + 5
            while time.time() < deadline and relay_client.node_protocol is None:
                time.sleep(0.02)
            self.assertEqual(relay_client.node_protocol, NODE_PROTOCOL_INFER_V1)

            # 1) 正常流式生成
            set_local_inference_stream_override(stream_ok)
            self.cloud.send_frame({
                "type": "infer_request",
                "request_id": "req-ok",
                "device_gen": 1,
                "payload": {"messages": [{"role": "user", "content": "hi"}], "stream": True},
            })
            end = self.cloud.wait_received(lambda m: m.get("type") == "infer_end" and m.get("request_id") == "req-ok")
            self.assertEqual(end["status"], "ok")
            self.assertEqual(end["content"], "你好世界")
            deltas = self.cloud.received_matching(
                lambda m: m.get("type") == "infer_delta" and m.get("request_id") == "req-ok"
            )
            self.assertEqual("".join(d["text"] for d in deltas), "你好世界")
            self.assertGreater(end["usage"]["completion_tokens"], 0)
            self.assertGreater(end["usage"]["prompt_tokens"], 0)

            # 2) 取消
            set_local_inference_stream_override(stream_slow)
            self.cloud.send_frame({
                "type": "infer_request",
                "request_id": "req-cancel",
                "device_gen": 1,
                "payload": {"messages": [{"role": "user", "content": "慢"}], "stream": True},
            })
            self.cloud.wait_received(
                lambda m: m.get("type") == "infer_delta" and m.get("request_id") == "req-cancel"
            )
            self.cloud.send_frame({"type": "infer_cancel", "request_id": "req-cancel"})
            cancelled = self.cloud.wait_received(
                lambda m: m.get("request_id") == "req-cancel" and m.get("type") in ("infer_end", "infer_error")
            )
            if cancelled["type"] == "infer_end":
                self.assertEqual(cancelled["status"], "cancelled")
            else:
                self.assertEqual(cancelled["code"], "CANCELLED")

            # 3) 错误映射
            set_local_inference_stream_override(stream_error)
            self.cloud.send_frame({
                "type": "infer_request",
                "request_id": "req-err",
                "device_gen": 1,
                "payload": {"messages": [{"role": "user", "content": "err"}], "stream": True},
            })
            err = self.cloud.wait_received(
                lambda m: m.get("type") == "infer_error" and m.get("request_id") == "req-err"
            )
            self.assertEqual(err["code"], "LLM_NOT_CONFIGURED")

            # 4) 旧 HTTP 请求帧被拒绝，不触发本地业务 HTTP
            set_local_inference_stream_override(stream_ok)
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

            # 5) 连接断开后取消在途任务，重连不重放旧任务/旧收尾帧
            set_local_inference_stream_override(stream_slow)
            self.cloud.send_frame({
                "type": "infer_request",
                "request_id": "req-drop",
                "device_gen": 1,
                "payload": {"messages": [{"role": "user", "content": "drop"}], "stream": True},
            })
            self.cloud.wait_received(
                lambda m: m.get("type") == "infer_delta" and m.get("request_id") == "req-drop"
            )
            self.cloud.registered.clear()
            self.cloud.hello_done.clear()
            with self.cloud.lock:
                self.cloud.received.clear()
            self.cloud.close_ws()
            self.assertTrue(self.cloud.registered.wait(8.0), "客户端未自动重连")
            self.assertTrue(self.cloud.hello_done.wait(5.0))
            time.sleep(0.4)
            after_reconnect = self.cloud.received_matching(
                lambda m: m.get("request_id") == "req-drop" or m.get("type") == "infer_request"
            )
            self.assertEqual(after_reconnect, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
