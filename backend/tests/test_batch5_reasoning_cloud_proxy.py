"""批次 5 桌面端定向测试：reasoning_effort、local/cloud ai_mode 与云端代理适配器。"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="lf-batch5-cloud-proxy-"))
os.environ.setdefault("APP_DATA_DIR", str(_TMP))
os.environ["APP_OPEN_BROWSER"] = "false"
atexit.register(lambda: shutil.rmtree(_TMP, ignore_errors=True))

import httpx2  # noqa: E402
from openai import BadRequestError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.db import async_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.services.desktop_auth import (  # noqa: E402
    DESKTOP_ADMIN_HEADER,
    DESKTOP_ADMIN_TOKEN_ENV,
    reset_desktop_sessions,
)
from app.services.llm.errors import LLMServiceError  # noqa: E402
from app.services.llm.openai_compat import (  # noqa: E402
    OpenAICompatAdapter,
    _get_client,
    create_adapter_from_settings,
)
from app.services.relay.client import relay_client  # noqa: E402
from app.services.relay.config import (  # noqa: E402
    RelayClientConfig,
    get_relay_config,
    update_relay_config,
)
from app.services.relay.device import load_or_create_device_identity  # noqa: E402
from app.services.relay.pairing import build_device_headers  # noqa: E402

ADMIN_TOKEN = "batch5-cloud-proxy-admin-token-123456"


def _bad_request(message: str) -> BadRequestError:
    response = httpx2.Response(400, request=httpx2.Request("POST", "http://fake.local/v1/chat/completions"))
    return BadRequestError(message, response=response, body=None)


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for chunk in self._chunks:
            yield chunk

    async def close(self):
        self.closed = True


class _FakeCompletions:
    def __init__(self, *, reject_reasoning: bool = True, stream_chunks=None, message_content="ok"):
        self.calls: list[dict] = []
        self.reject_reasoning = reject_reasoning
        self.stream_chunks = stream_chunks
        self.message_content = message_content

    async def create(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.reject_reasoning and "reasoning_effort" in kwargs:
            raise _bad_request("Unsupported parameter: reasoning_effort")
        if kwargs.get("stream"):
            chunks = self.stream_chunks
            if chunks is None:
                chunks = [
                    SimpleNamespace(
                        usage=None,
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content="hi", tool_calls=None)
                            )
                        ],
                    )
                ]
            return _FakeStream(chunks)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=self.message_content,
                        tool_calls=None,
                    )
                )
            ],
            usage=None,
        )


class _FakeClient:
    def __init__(self, completions: _FakeCompletions):
        self.chat = SimpleNamespace(completions=completions)


class DesktopReasoningSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN
        reset_desktop_sessions()
        for name in ("relay_client_config.json", "device_identity.json"):
            p = settings.data_dir / name
            if p.exists():
                p.unlink()
        relay_client.status = "disconnected"

    def _headers(self) -> dict[str, str]:
        return {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}

    def test_settings_reasoning_effort_roundtrip_validation_and_vision_preserved(self) -> None:
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            saved = client.put(
                "/api/settings",
                headers=self._headers(),
                json={
                    "llm": {
                        "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test-1234567890",
                        "model": "demo-model",
                        "reasoning_effort": " HIGH ",
                    },
                    "scenes": {
                        "generation": {"reasoning_effort": "Medium"},
                        "chat": {"reasoning_effort": " low "},
                        "task": {"reasoning_effort": ""},
                        "vision": {"reasoning_effort": "high"},
                    },
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            body = saved.json()
            self.assertEqual(body["llm"]["reasoning_effort"], "high")
            self.assertEqual(body["scenes"]["generation"]["reasoning_effort"], "medium")
            self.assertEqual(body["scenes"]["chat"]["reasoning_effort"], "low")
            self.assertEqual(body["scenes"]["task"]["reasoning_effort"], "")
            self.assertEqual(body["scenes"]["vision"]["reasoning_effort"], "high")

            fetched = client.get("/api/settings", headers=self._headers())
            self.assertEqual(fetched.status_code, 200, fetched.text)
            fetched_body = fetched.json()
            self.assertEqual(fetched_body["llm"]["reasoning_effort"], "high")
            self.assertEqual(fetched_body["scenes"]["chat"]["reasoning_effort"], "low")
            self.assertEqual(fetched_body["scenes"]["vision"]["reasoning_effort"], "high")

            invalid_llm = client.put(
                "/api/settings",
                headers=self._headers(),
                json={"llm": {"reasoning_effort": "extreme"}},
            )
            self.assertEqual(invalid_llm.status_code, 400, invalid_llm.text)
            self.assertIn("推理强度仅支持留空、low、medium 或 high", invalid_llm.text)
            invalid_scene = client.put(
                "/api/settings",
                headers=self._headers(),
                json={"scenes": {"chat": {"reasoning_effort": "ultra"}}},
            )
            self.assertEqual(invalid_scene.status_code, 400, invalid_scene.text)
            unchanged = client.get("/api/settings", headers=self._headers()).json()
            self.assertEqual(unchanged["llm"]["reasoning_effort"], "high")

    def test_llm_test_draft_passes_reasoning_effort_and_inherits_saved(self) -> None:
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            saved = client.put(
                "/api/settings",
                headers=self._headers(),
                json={
                    "llm": {
                        "base_url": "https://api.example.com/v1",
                        "api_key": "sk-test-1234567890",
                        "model": "demo-model",
                        "reasoning_effort": "high",
                    }
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)

            captured: list[dict] = []

            class FakeAdapter:
                def __init__(self, **kwargs):
                    captured.append(kwargs)

                async def chat(self, messages, **kwargs):
                    return "OK"

            with patch("app.services.llm.openai_compat.OpenAICompatAdapter", FakeAdapter):
                draft = client.post(
                    "/api/settings/llm/test",
                    headers=self._headers(),
                    json={
                        "base_url": "https://api.example.com/v1",
                        "api_key": "****",
                        "model": "demo-model",
                        "reasoning_effort": " Low ",
                    },
                )
                self.assertEqual(draft.status_code, 200, draft.text)
                self.assertTrue(draft.json()["ok"], draft.text)
                self.assertEqual(captured[-1]["reasoning_effort"], "low")

                inherited = client.post(
                    "/api/settings/llm/test",
                    headers=self._headers(),
                    json={
                        "base_url": "https://api.example.com/v1",
                        "api_key": "****",
                        "model": "demo-model",
                    },
                )
                self.assertEqual(inherited.status_code, 200, inherited.text)
                self.assertTrue(inherited.json()["ok"], inherited.text)
                self.assertEqual(captured[-1]["reasoning_effort"], "high")

                invalid = client.post(
                    "/api/settings/llm/test",
                    headers=self._headers(),
                    json={
                        "base_url": "https://api.example.com/v1",
                        "api_key": "****",
                        "model": "demo-model",
                        "reasoning_effort": "ultra",
                    },
                )
                self.assertEqual(invalid.status_code, 400, invalid.text)


class AdapterReasoningEffortTests(unittest.TestCase):
    def setUp(self) -> None:
        for name in ("relay_client_config.json", "device_identity.json"):
            p = settings.data_dir / name
            if p.exists():
                p.unlink()
        relay_client.status = "disconnected"

    def _adapter(self, completions: _FakeCompletions) -> OpenAICompatAdapter:
        adapter = OpenAICompatAdapter(
            base_url="https://api.example.com/v1",
            api_key="sk-test",
            model="mock-model",
            reasoning_effort="high",
        )
        adapter.client = _FakeClient(completions)
        return adapter

    def test_chat_payload_and_bad_request_retry(self) -> None:
        completions = _FakeCompletions(message_content="ok")
        adapter = self._adapter(completions)
        result = asyncio.run(adapter.chat([{"role": "user", "content": "hi"}]))
        self.assertEqual(result, "ok")
        self.assertEqual(len(completions.calls), 2)
        self.assertEqual(completions.calls[0]["reasoning_effort"], "high")
        self.assertNotIn("reasoning_effort", completions.calls[1])

        completions2 = _FakeCompletions(reject_reasoning=False, message_content="direct")
        adapter2 = self._adapter(completions2)
        self.assertEqual(asyncio.run(adapter2.chat([{"role": "user", "content": "hi"}])), "direct")
        self.assertEqual(len(completions2.calls), 1)
        self.assertEqual(completions2.calls[0]["reasoning_effort"], "high")

    def test_chat_raw_payload_and_bad_request_retry(self) -> None:
        completions = _FakeCompletions(message_content="raw")
        adapter = self._adapter(completions)
        message = asyncio.run(adapter.chat_raw([{"role": "user", "content": "hi"}]))
        self.assertEqual(message.content, "raw")
        self.assertEqual(len(completions.calls), 2)
        self.assertEqual(completions.calls[0]["reasoning_effort"], "high")
        self.assertNotIn("reasoning_effort", completions.calls[1])

    def test_stream_chat_with_tools_payload_and_bad_request_retry(self) -> None:
        completions = _FakeCompletions()
        adapter = self._adapter(completions)

        async def collect():
            events = []
            async for ev in adapter.stream_chat_with_tools(
                [{"role": "user", "content": "hi"}]
            ):
                events.append(ev)
            return events

        events = asyncio.run(collect())
        self.assertEqual(len(completions.calls), 2)
        self.assertEqual(completions.calls[0]["reasoning_effort"], "high")
        self.assertNotIn("reasoning_effort", completions.calls[1])
        self.assertTrue(any(ev.get("type") == "delta" and ev.get("text") == "hi" for ev in events))
        end = [ev for ev in events if ev.get("type") == "message_end"]
        self.assertEqual(len(end), 1)
        self.assertEqual(end[0]["content"], "hi")

    def test_stream_chat_text_payload_and_bad_request_retry(self) -> None:
        completions = _FakeCompletions()
        adapter = self._adapter(completions)

        async def collect():
            stream = await adapter.chat(
                [{"role": "user", "content": "hi"}], stream=True
            )
            parts = []
            async for text in stream:
                parts.append(text)
            return "".join(parts)

        self.assertEqual(asyncio.run(collect()), "hi")
        self.assertEqual(len(completions.calls), 2)
        self.assertEqual(completions.calls[0]["reasoning_effort"], "high")
        self.assertNotIn("reasoning_effort", completions.calls[1])

    def test_get_client_cache_key_includes_extra_headers(self) -> None:
        base = "https://cache.example.com/v1"
        api_key = "sk-cache-test"
        c1 = _get_client(base, api_key, None, extra_headers={"x-device-id": "dev1"})
        c2 = _get_client(base, api_key, None, extra_headers={"x-device-id": "dev1"})
        c3 = _get_client(base, api_key, None, extra_headers={"x-device-id": "dev2"})
        self.assertIs(c1, c2)
        self.assertIsNot(c1, c3)
        self.assertEqual(c1.default_headers.get("x-device-id"), "dev1")
        self.assertEqual(c3.default_headers.get("x-device-id"), "dev2")


class DesktopAIModeAndCloudProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN
        reset_desktop_sessions()
        for name in ("relay_client_config.json", "device_identity.json"):
            p = settings.data_dir / name
            if p.exists():
                p.unlink()
        relay_client.status = "disconnected"
        relay_client.server_grants = {"sync": False, "inference": False}

    def _headers(self) -> dict[str, str]:
        return {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}

    def test_ai_mode_defaults_local_and_historical_auto_normalizes_local(self) -> None:
        self.assertEqual(RelayClientConfig().ai_mode, "local")
        self.assertEqual(RelayClientConfig(ai_mode="auto").ai_mode, "local")
        self.assertEqual(RelayClientConfig(ai_mode="weird").ai_mode, "local")
        self.assertEqual(RelayClientConfig(ai_mode=" CLOUD ").ai_mode, "cloud")
        self.assertEqual(RelayClientConfig(ai_mode=" Local ").ai_mode, "local")

        cfg_file = settings.data_dir / "relay_client_config.json"
        cfg_file.write_text(json.dumps({"ai_mode": "auto"}), encoding="utf-8")
        self.assertEqual(get_relay_config().ai_mode, "local")
        self.assertEqual(update_relay_config(ai_mode="auto").ai_mode, "local")
        self.assertEqual(get_relay_config().ai_mode, "local")

    def test_relay_config_api_accepts_only_local_or_cloud(self) -> None:
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            invalid = client.put(
                "/api/relay/config", headers=self._headers(), json={"ai_mode": "auto"}
            )
            self.assertEqual(invalid.status_code, 400, invalid.text)
            self.assertIn("仅支持 local 或 cloud", invalid.text)
            cloud = client.put(
                "/api/relay/config", headers=self._headers(), json={"ai_mode": "cloud"}
            )
            self.assertEqual(cloud.status_code, 200, cloud.text)
            self.assertEqual(cloud.json()["ai_mode"], "cloud")
            local = client.put(
                "/api/relay/config", headers=self._headers(), json={"ai_mode": "local"}
            )
            self.assertEqual(local.status_code, 200, local.text)
            self.assertEqual(local.json()["ai_mode"], "local")

    def test_cloud_mode_unbound_raises_friendly_error(self) -> None:
        update_relay_config(ai_mode="cloud", paired=False, server_url="")
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            async def call():
                async with async_session_factory() as db:
                    return await create_adapter_from_settings(db)

            with self.assertRaises(LLMServiceError) as ctx:
                client.portal.call(call)
            self.assertIn("当前已选择使用服务端模型", str(ctx.exception))
            self.assertIn("绑定云端服务器", str(ctx.exception))

    def test_cloud_mode_bound_points_to_device_proxy_with_headers_and_effort(self) -> None:
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            saved = client.put(
                "/api/settings",
                headers=self._headers(),
                json={
                    "llm": {
                        "base_url": "https://local.example/v1",
                        "api_key": "sk-local-key",
                        "model": "local-model",
                        "reasoning_effort": "high",
                    },
                    "scenes": {
                        "chat": {"reasoning_effort": "low"},
                        "task": {"reasoning_effort": ""},
                    },
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            server_url = "http://127.0.0.1:19999"
            update_relay_config(
                enabled=False,
                ai_mode="cloud",
                paired=True,
                server_url=server_url,
                account_id="acc_cloud_1",
                account_name="云账号",
                device_gen=1,
                sync_granted=True,
            )
            identity = load_or_create_device_identity()

            async def make_adapter(scene):
                async with async_session_factory() as db:
                    return await create_adapter_from_settings(db, scene=scene)

            adapter = client.portal.call(make_adapter, "chat")
            self.assertEqual(adapter.model, "cloud")
            self.assertEqual(adapter.reasoning_effort, "low")
            self.assertEqual(
                str(adapter.client.base_url).rstrip("/"),
                f"{server_url}/api/relay/device",
            )
            self.assertEqual(adapter.client.api_key, "device-proxy")
            expected_headers = {
                **build_device_headers(identity),
                "x-learnflow-scene": "chat",
            }
            self.assertEqual(adapter.extra_headers, expected_headers)
            for k, v in expected_headers.items():
                self.assertEqual(adapter.client.default_headers.get(k), v)

            # 场景留空继承主配置 reasoning_effort
            adapter_task = client.portal.call(make_adapter, "task")
            self.assertEqual(adapter_task.reasoning_effort, "high")
            self.assertEqual(
                adapter_task.extra_headers.get("x-learnflow-scene"), "task"
            )

            # 切换设备请求头不得复用旧缓存客户端
            self.assertIsNot(adapter.client, adapter_task.client)

    def test_local_mode_uses_local_settings_and_scene_effort_override(self) -> None:
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            saved = client.put(
                "/api/settings",
                headers=self._headers(),
                json={
                    "llm": {
                        "base_url": "https://local.example/v1",
                        "api_key": "sk-local-key",
                        "model": "local-model",
                        "reasoning_effort": "high",
                    },
                    "scenes": {
                        "chat": {"reasoning_effort": "low"},
                        "task": {"reasoning_effort": ""},
                    },
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            update_relay_config(ai_mode="local", paired=False, server_url="")

            async def make_adapter(scene):
                async with async_session_factory() as db:
                    return await create_adapter_from_settings(db, scene=scene)

            chat_adapter = client.portal.call(make_adapter, "chat")
            self.assertEqual(chat_adapter.model, "local-model")
            self.assertEqual(chat_adapter.reasoning_effort, "low")
            self.assertIn("local.example", str(chat_adapter.client.base_url))
            self.assertEqual(chat_adapter.extra_headers, {})

            task_adapter = client.portal.call(make_adapter, "task")
            self.assertEqual(task_adapter.reasoning_effort, "high")


if __name__ == "__main__":
    unittest.main(verbosity=2)
