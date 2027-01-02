"""推理强度 reasoning_effort 与设备级 OpenAI 兼容代理端点定向测试。"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.main import app
from server.model_client import (
    LLMRuntimeConfig,
    ModelCaller,
    set_model_transport,
)
from server.tenant_config import load_llm_runtime_config, normalize_reasoning_effort
from server.workspace import ServerLearningWorkspace


class ReasoningEffortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1:" + ("a" * 64)
        self.addCleanup(self._restore_env)
        self.user, self.key = self.env.create_user(name="推理强度用户")
        self.uid = str(self.user["id"])
        self.headers = {"x-server-token": self.key}
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def _restore_env(self) -> None:
        set_model_transport(None)
        if self._old_secret is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret

    def test_settings_read_write_and_runtime_scene_override(self) -> None:
        self.assertEqual(normalize_reasoning_effort(" HIGH "), "high")
        self.assertEqual(normalize_reasoning_effort(None), "")
        with self.assertRaises(ValueError):
            normalize_reasoning_effort("extreme")

        default = self.client.get("/api/settings", headers=self.headers)
        self.assertEqual(default.status_code, 200, default.text)
        self.assertEqual(default.json()["llm"]["reasoning_effort"], "")
        self.assertEqual(default.json()["scenes"]["generation"]["reasoning_effort"], "")

        saved = self.client.put(
            "/api/settings",
            headers=self.headers,
            json={
                "llm": {
                    "base_url": "https://api.fake.example/v1",
                    "api_key": "sk-reasoning-test",
                    "model": "fake-model",
                    "reasoning_effort": " HIGH ",
                },
                "scenes": {
                    "generation": {"reasoning_effort": "Medium"},
                    "chat": {"reasoning_effort": " low "},
                    "task": {"reasoning_effort": ""},
                },
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        body = saved.json()
        self.assertEqual(body["llm"]["reasoning_effort"], "high")
        self.assertEqual(body["scenes"]["generation"]["reasoning_effort"], "medium")
        self.assertEqual(body["scenes"]["chat"]["reasoning_effort"], "low")
        self.assertEqual(body["scenes"]["task"]["reasoning_effort"], "")

        loaded = self.client.get("/api/settings", headers=self.headers)
        self.assertEqual(loaded.json()["llm"]["reasoning_effort"], "high")
        self.assertEqual(loaded.json()["scenes"]["chat"]["reasoning_effort"], "low")

        invalid = self.client.put(
            "/api/settings",
            headers=self.headers,
            json={"llm": {"reasoning_effort": "extreme"}},
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)
        invalid_scene = self.client.put(
            "/api/settings",
            headers=self.headers,
            json={"scenes": {"chat": {"reasoning_effort": "ultra"}}},
        )
        self.assertEqual(invalid_scene.status_code, 400, invalid_scene.text)
        unchanged = self.client.get("/api/settings", headers=self.headers).json()
        self.assertEqual(unchanged["llm"]["reasoning_effort"], "high")

        async def load_scene(scene):
            ws = ServerLearningWorkspace(self.uid, session_gen=1)
            return await load_llm_runtime_config(ws, scene=scene)

        main_cfg = self.client.portal.call(load_scene, None)
        self.assertEqual(main_cfg.reasoning_effort, "high")
        self.assertEqual(main_cfg.ai_mode, "cloud")
        chat_cfg = self.client.portal.call(load_scene, "chat")
        self.assertEqual(chat_cfg.reasoning_effort, "low")
        gen_cfg = self.client.portal.call(load_scene, "generation")
        self.assertEqual(gen_cfg.reasoning_effort, "medium")
        task_cfg = self.client.portal.call(load_scene, "task")
        self.assertEqual(task_cfg.reasoning_effort, "high")

    def test_model_client_non_stream_payload_and_reasoning_fallback(self) -> None:
        self.assertEqual(self.client.get("/api/settings", headers=self.headers).status_code, 200)
        requests: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            requests.append(payload)
            if "reasoning_effort" in payload:
                return httpx.Response(400, text="unknown parameter reasoning_effort")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                },
            )

        set_model_transport(httpx.MockTransport(handler))
        cfg = LLMRuntimeConfig(
            base_url="https://mock.llm.local/v1",
            api_key="sk-test",
            model="mock-model",
            scene="chat",
            ai_mode="cloud",
            cloud_configured=True,
            reasoning_effort="high",
        )

        async def run():
            caller = ModelCaller(
                user_id=self.uid,
                session_gen=1,
                task_id="t1",
                step_id="s1",
                config=cfg,
                operation="test",
            )
            return await caller.call_text([{"role": "user", "content": "hi"}])

        result = self.client.portal.call(run)
        self.assertEqual(result, "ok")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["reasoning_effort"], "high")
        self.assertNotIn("reasoning_effort", requests[1])

        # 上游支持时首次请求就带 reasoning_effort
        requests.clear()

        def ok_handler(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok-direct"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            )

        set_model_transport(httpx.MockTransport(ok_handler))

        async def run_again():
            caller = ModelCaller(
                user_id=self.uid,
                session_gen=1,
                task_id="t2",
                step_id="s2",
                config=cfg,
                operation="test",
            )
            return await caller.call([{"role": "user", "content": "hi"}])

        self.assertEqual(self.client.portal.call(run_again), "ok-direct")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["reasoning_effort"], "high")

    def test_model_client_stream_payload_and_reasoning_fallback(self) -> None:
        self.assertEqual(self.client.get("/api/settings", headers=self.headers).status_code, 200)
        requests: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            requests.append(payload)
            if "reasoning_effort" in payload:
                return httpx.Response(400, text="reasoning_effort is not supported")
            sse = (
                'data: {"choices":[{"delta":{"content":"你好"}}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse.encode("utf-8"),
            )

        set_model_transport(httpx.MockTransport(handler))
        cfg = LLMRuntimeConfig(
            base_url="https://mock.llm.local/v1",
            api_key="sk-test",
            model="mock-model",
            scene="chat",
            ai_mode="cloud",
            cloud_configured=True,
            reasoning_effort="medium",
        )

        async def run():
            caller = ModelCaller(
                user_id=self.uid,
                session_gen=1,
                task_id="t3",
                step_id="s3",
                config=cfg,
                operation="test",
            )
            return [
                ev
                async for ev in caller.stream_with_tools(
                    [{"role": "user", "content": "hi"}]
                )
            ]

        events = self.client.portal.call(run)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["reasoning_effort"], "medium")
        self.assertNotIn("reasoning_effort", requests[1])
        self.assertTrue(any(ev.get("type") == "delta" and ev.get("text") == "你好" for ev in events))
        end = [ev for ev in events if ev.get("type") == "message_end"]
        self.assertEqual(len(end), 1)
        self.assertEqual(end[0]["content"], "你好")

    def test_llm_test_endpoint_passthrough_and_fallback(self) -> None:
        saved = self.client.put(
            "/api/settings",
            headers=self.headers,
            json={
                "llm": {
                    "base_url": "https://api.fake.example/v1",
                    "api_key": "sk-fake-key-1234",
                    "model": "fake-model",
                    "reasoning_effort": "high",
                }
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        seen: list[dict] = []
        real_async_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            seen.append(payload)
            if "reasoning_effort" in payload:
                return httpx.Response(400, text="reasoning_effort unsupported")
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "OK"}}]}
            )

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self._client = real_async_client(
                    transport=httpx.MockTransport(handler),
                    timeout=kwargs.get("timeout"),
                )

            async def __aenter__(self):
                return self._client

            async def __aexit__(self, *args):
                await self._client.aclose()

        with patch("httpx.AsyncClient", FakeAsyncClient):
            ok = self.client.post(
                "/api/settings/llm/test",
                headers=self.headers,
                json={"reasoning_effort": "low"},
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertTrue(ok.json()["ok"], ok.text)
            self.assertEqual(len(seen), 2)
            self.assertEqual(seen[0]["reasoning_effort"], "low")
            self.assertNotIn("reasoning_effort", seen[1])

            invalid = self.client.post(
                "/api/settings/llm/test",
                headers=self.headers,
                json={"reasoning_effort": "extreme"},
            )
            self.assertEqual(invalid.status_code, 400, invalid.text)


class DeviceRelayEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1:" + ("a" * 64)
        self.addCleanup(self._restore_env)
        self.user, self.key = self.env.create_user(name="设备代理用户")
        self.uid = str(self.user["id"])
        self.headers = {"x-server-token": self.key}
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.device_id = "dev_relay_proxy_0001"
        self.device_secret = "lfdv_relay_proxy_secret_1234567890"
        self.device_headers = {
            "x-device-id": self.device_id,
            "x-device-token": self.device_secret,
        }

    def _restore_env(self) -> None:
        set_model_transport(None)
        if self._old_secret is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret

    def _bind_device(self, user_key: str, device_id: str, secret: str) -> None:
        r = self.client.post(
            "/api/relay/devices/bind",
            headers={"x-server-token": user_key},
            json={"device_id": device_id, "device_secret": secret, "device_name": "桌面"},
        )
        self.assertEqual(r.status_code, 200, r.text)

    def _configure_cloud(self) -> None:
        r = self.client.put(
            "/api/settings",
            headers=self.headers,
            json={
                "llm": {
                    "base_url": "https://cloud.example/v1",
                    "api_key": "sk-super-secret-cloud-key",
                    "model": "cloud-model",
                    "reasoning_effort": "high",
                },
                "scenes": {
                    "chat": {"reasoning_effort": "low"},
                    "generation": {"reasoning_effort": ""},
                },
            },
        )
        self.assertEqual(r.status_code, 200, r.text)

    def test_device_relay_auth_json_sse_no_key_leak(self) -> None:
        self._bind_device(self.key, self.device_id, self.device_secret)
        self._configure_cloud()
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            seen.append(
                {
                    "url": str(request.url),
                    "auth": request.headers.get("authorization", ""),
                    "payload": payload,
                }
            )
            if payload.get("stream"):
                sse = (
                    'data: {"choices":[{"delta":{"content":"流式回复"}}]}\n\n'
                    'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                    "data: [DONE]\n\n"
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )
            if payload.get("temperature") == 0.99:
                return httpx.Response(429, json={"error": {"message": "rate limited"}})
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-test",
                    "choices": [{"message": {"role": "assistant", "content": "hello"}}],
                },
            )

        set_model_transport(httpx.MockTransport(handler))
        endpoint = "/api/relay/device/chat/completions"

        # 鉴权：无凭据/错误凭据 401
        self.assertEqual(
            self.client.post(endpoint, json={"messages": [{"role": "user", "content": "hi"}]}).status_code,
            401,
        )
        bad = self.client.post(
            endpoint,
            headers={"x-device-id": self.device_id, "x-device-token": "lfdv_wrong_secret_123456"},
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(bad.status_code, 401)

        # JSON 代理：model 强制使用云端配置，未传 reasoning_effort 时补上场景配置（chat=low）
        resp = self.client.post(
            endpoint,
            headers=self.device_headers,
            json={
                "model": "evil-client-model",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
                "temperature": 0.3,
                "max_tokens": 20,
                "url": "http://evil.example",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["choices"][0]["message"]["content"], "hello")
        self.assertNotIn("sk-super-secret-cloud-key", resp.text)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["url"], "https://cloud.example/v1/chat/completions")
        self.assertEqual(seen[0]["auth"], "Bearer sk-super-secret-cloud-key")
        self.assertEqual(seen[0]["payload"]["model"], "cloud-model")
        self.assertEqual(seen[0]["payload"]["reasoning_effort"], "low")
        self.assertEqual(seen[0]["payload"]["temperature"], 0.3)
        self.assertNotIn("url", seen[0]["payload"])

        # 客户端显式 reasoning_effort 覆盖场景配置；generation 场景继承主配置 high
        override = self.client.post(
            endpoint,
            headers={**self.device_headers, "x-learnflow-scene": "generation"},
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "reasoning_effort": "medium",
            },
        )
        self.assertEqual(override.status_code, 200, override.text)
        self.assertEqual(seen[-1]["payload"]["reasoning_effort"], "medium")
        self.assertNotIn("stream", seen[-1]["payload"])

        # 非法 reasoning_effort 返回 400 且不请求上游
        invalid = self.client.post(
            endpoint,
            headers=self.device_headers,
            json={"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "ultra"},
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)
        self.assertEqual(len(seen), 2)

        # 上游非 200 状态码原样返回，且不泄露云端 Key
        limited = self.client.post(
            endpoint,
            headers=self.device_headers,
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0.99,
                "stream": False,
            },
        )
        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertEqual(limited.json()["error"]["message"], "rate limited")
        self.assertNotIn("sk-super-secret-cloud-key", limited.text)

        # SSE 流透传
        sse = self.client.post(
            endpoint,
            headers=self.device_headers,
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        self.assertEqual(sse.status_code, 200, sse.text)
        self.assertTrue(sse.headers["content-type"].startswith("text/event-stream"))
        self.assertIn("流式回复", sse.text)
        self.assertIn("[DONE]", sse.text)
        self.assertNotIn("sk-super-secret-cloud-key", sse.text)
        self.assertEqual(seen[-1]["payload"]["stream"], True)
        self.assertEqual(seen[-1]["payload"]["model"], "cloud-model")
        self.assertEqual(seen[-1]["payload"]["reasoning_effort"], "low")

        # 撤销设备后立即 401
        revoked = self.client.post(
            f"/api/relay/devices/{self.device_id}/revoke", headers=self.headers
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        after_revoke = self.client.post(
            endpoint,
            headers=self.device_headers,
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(after_revoke.status_code, 401)

    def test_device_relay_requires_cloud_config(self) -> None:
        user2, key2 = self.env.create_user(name="未配置用户")
        self._bind_device(key2, "dev_relay_noconfig_0001", "lfdv_noconfig_secret_1234567890")
        resp = self.client.post(
            "/api/relay/device/chat/completions",
            headers={
                "x-device-id": "dev_relay_noconfig_0001",
                "x-device-token": "lfdv_noconfig_secret_1234567890",
            },
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json().get("code"), "MODEL_NOT_CONFIGURED")


if __name__ == "__main__":
    unittest.main()
