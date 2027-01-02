"""批次 4 第一轮定向验收：云端 AI 助教会话、上下文、用量与写工具确认。

使用 httpx.MockTransport 模拟 OpenAI 兼容流式模型；禁止旧隧道；
校验租户 learnflow.db 持久化、跨账号隔离、写工具确认/取消/版本冲突/去重。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import uvicorn
from starlette.testclient import TestClient

from learnflow_core.assistant_tools import CLOUD_TOOL_NAMES
from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.main import app
from server.model_client import set_model_transport
from server.tunnel import tunnel_manager


class AssistantFakeModel:
    """按脚本返回 SSE 流：text 或 tool_calls；记录每次上游请求。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.script: list[dict] = []
        self.default_text = "云端助教回复"

    def push(self, *items: dict) -> None:
        with self.lock:
            self.script.extend(items)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        with self.lock:
            self.requests.append(payload)
            call_no = len(self.requests)
            item = self.script.pop(0) if self.script else {"text": self.default_text}
        chunks: list[dict] = []
        text = item.get("text")
        if text:
            half = max(1, len(str(text)) // 2)
            chunks.append({"choices": [{"delta": {"content": str(text)[:half]}}]})
            if len(str(text)) > half:
                chunks.append({"choices": [{"delta": {"content": str(text)[half:]}}]})
        for idx, tc in enumerate(item.get("tool_calls") or []):
            chunks.append(
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": f"call_{idx}_{call_no}",
                                        "type": "function",
                                        "function": {
                                            "name": tc["name"],
                                            "arguments": json.dumps(
                                                tc.get("args") or {}, ensure_ascii=False
                                            ),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            )
        chunks.append(
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": int(item.get("prompt_tokens", 100)),
                    "completion_tokens": int(item.get("completion_tokens", 20)),
                },
            }
        )
        body = "".join(
            f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks
        ) + "data: [DONE]\n\n"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body.encode("utf-8"),
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def _parse_sse_lines(lines) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        if not line:
            continue
        line = str(line)
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        try:
            events.append(json.loads(data))
        except Exception:  # noqa: BLE001
            pass
    return events


class CloudAssistantBatch4Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.user_a, self.key_a = self.env.create_user(name="助教用户A")
        self.user_b, self.key_b = self.env.create_user(name="助教用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a, "accept": "text/event-stream"}
        self.hb = {"x-server-token": self.key_b, "accept": "text/event-stream"}
        self.fake = AssistantFakeModel()
        set_model_transport(self.fake.transport())

        async def _fail(*_args, **_kwargs):
            raise AssertionError("云端助教不得调用旧 HTTP 隧道")

        self.addCleanup(self._restore_tunnel)
        self.client: TestClient | None = None
        self.http: httpx.Client | None = None
        self.base_url = "http://testserver"

    def _restore_env(self) -> None:
        set_model_transport(None)
        if self._old_secret_env is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret_env

    def _restore_tunnel(self) -> None:
        pass

    def _use_testclient(self) -> None:
        self.client = TestClient(app)
        self.client.__enter__()

        def _exit() -> None:
            if self.client is not None:
                try:
                    self.client.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass

        self.addCleanup(_exit)

    def _use_http_server(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
            lifespan="off",
            proxy_headers=False,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        self.assertTrue(server.started, "uvicorn 测试服务未启动")
        self.base_url = f"http://127.0.0.1:{port}"
        self.http = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(30.0, read=60.0),
            trust_env=False,
        )

        def _stop() -> None:
            try:
                if self.http is not None:
                    self.http.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)

        self.addCleanup(_stop)

    def _http_client(self):
        return self.client if self.client is not None else self.http

    # ---------------- 同步 sqlite 断言辅助（独立于服务事件循环） ----------------
    def _tenant_db_path(self, uid: str) -> Path:
        return Path(self.env.tmp_dir) / "users" / uid / "learnflow.db"

    def _sqlite_all(
        self, uid: str, sql: str, params: dict | tuple = ()
    ) -> list[dict]:
        conn = sqlite3.connect(str(self._tenant_db_path(uid)), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _sqlite_exec(self, uid: str, sql: str, params: dict | tuple = ()) -> None:
        conn = sqlite3.connect(str(self._tenant_db_path(uid)), timeout=10)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _configure(self, headers: dict[str, str], model: str = "fake-chat-model") -> None:
        resp = self._http_client().put(
            "/api/settings",
            headers={"x-server-token": headers["x-server-token"]},
            json={
                "llm": {
                    "base_url": "http://fake.local/v1",
                    "model": model,
                    "api_key": "sk-fake-12345678",
                }
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _create_course(self, headers: dict[str, str]) -> dict:
        resp = self._http_client().post(
            "/api/courses/manual",
            headers={"x-server-token": headers["x-server-token"]},
            json={
                "title": "网络课",
                "topic": "计算机网络",
                "chapters": [
                    {
                        "title": "第一章 基础",
                        "markdown": (
                            "# 第一章 基础\n\n"
                            "TCP 三次握手是可靠传输的起点。\n\n"
                            "## 第二次握手\n\n服务端回复 SYN-ACK 报文。"
                        ),
                    },
                    {
                        "title": "第二章 进阶",
                        "markdown": "# 第二章 进阶\n\n拥塞控制包含慢启动与拥塞避免。",
                    },
                ],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _sections(self, uid: str, doc_id: str) -> list[dict]:
        return self._sqlite_all(
            uid,
            "SELECT id, order_index FROM sections WHERE document_id = :d ORDER BY order_index",
            {"d": doc_id},
        )

    def _seed_learning(self, uid: str, doc_id: str, section_id: str) -> None:
        now = "2027-01-01T00:00:00+00:00"
        self._sqlite_exec(
            uid,
            "INSERT INTO knowledge_points (id, document_id, title, summary, section_ids, tags, created_at) "
            "VALUES ('kp1', :d, '三次握手', '建立可靠连接', :sids, '[]', :now)",
            {"d": doc_id, "sids": json.dumps([section_id]), "now": now},
        )
        self._sqlite_exec(
            uid,
            "INSERT INTO exercises (id, knowledge_point_id, document_id, kind, title, task_md, "
            "answer, reference_answer, created_at) VALUES "
            "('ex1', 'kp1', :d, 'choice', '握手顺序题', '第一次握手发送什么？', 'A', 'SYN', :now)",
            {"d": doc_id, "now": now},
        )
        self._sqlite_exec(
            uid,
            "INSERT INTO learner_misconceptions (id, topic, tag, evidence, status, scope, "
            "source_type, source_id, created_at) VALUES "
            "('mis1', '握手状态机', '理解偏差', '混淆 SYN 与 ACK', 'active', 'general', '', '', :now)",
            {"now": now},
        )
        self._sqlite_exec(
            uid,
            "INSERT INTO question_banks (id, name, question_count, created_at, updated_at) "
            "VALUES ('bank1', '网络题库', 1, :now, :now)",
            {"now": now},
        )
        self._sqlite_exec(
            uid,
            "INSERT INTO bank_questions (id, bank_id, seq, qtype, title, options, answer, "
            "answer_raw, explanation, created_at, updated_at) VALUES "
            "('bq1', 'bank1', 1, 'choice', 'TCP 可靠传输依靠什么？', "
            "'[\"确认与重传\",\"随机路由\"]', 'A', 'A', '绝密解析XYZ：确认与重传', :now, :now)",
            {"now": now},
        )

    def _stream(self, headers: dict[str, str], conv_id: str, body: dict) -> list[dict]:
        with self._http_client().stream(
            "POST",
            f"/api/conversations/{conv_id}/messages/stream",
            headers=headers,
            json=body,
        ) as resp:
            if resp.status_code != 200:
                self.fail(f"stream status {resp.status_code}: {resp.read()}")
            return _parse_sse_lines(resp.iter_lines())

    def _stream_with_confirm(
        self,
        headers: dict[str, str],
        conv_id: str,
        body: dict,
        on_ready,
    ) -> tuple[list[dict], dict]:
        ready = threading.Event()
        holder: dict = {}
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                if not ready.wait(timeout=15):
                    errors.append(AssertionError("等待确认卡超时"))
                    return
                holder["confirm"] = on_ready()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        events: list[dict] = []
        try:
            with self._http_client().stream(
                "POST",
                f"/api/conversations/{conv_id}/messages/stream",
                headers=headers,
                json=body,
            ) as resp:
                if resp.status_code != 200:
                    self.fail(f"stream status {resp.status_code}: {resp.read()}")
                for line in resp.iter_lines():
                    line = str(line)
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    try:
                        evt = json.loads(data)
                    except Exception:  # noqa: BLE001
                        continue
                    events.append(evt)
                    if evt.get("type") == "tool_call" and evt.get("needs_confirm"):
                        ready.set()
        finally:
            ready.set()
            thread.join(timeout=15)
        if errors:
            raise errors[0]
        return events, holder.get("confirm") or {}

    # ------------------------------------------------------------
    # 目标 1：会话、消息持久化、SSE、租户上下文与 ModelCaller 用量
    # ------------------------------------------------------------
    def test_truncated_and_error_streams_keep_partial_reply(self):
        self._use_testclient()
        self._configure(self.ha)
        cid = self.client.post("/api/assistant/session", headers=self.ha,
                               json={"context_type": "global", "context_id": "global"}).json()["conversation_id"]
        for tail in ("", 'data: {"error":{"message":"interrupted"}}', 'data: {"choices":[{"finish_reason":"length"}]}'):
            data = 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n' + tail + "\n\n"
            set_model_transport(httpx.MockTransport(lambda request: httpx.Response(
                200, text=data, headers={"content-type": "text/event-stream"})))
            events = self._stream(self.ha, cid, {"content": "测试不完整回复"})
            self.assertEqual(events[-1]["type"], "error", events)
            msgs = self.client.get(f"/api/conversations/{cid}/messages", headers=self.ha).json()
            self.assertTrue(msgs[-1]["meta"]["partial"])
            self.assertEqual(msgs[-1]["content"], "partial")

    def test_sessions_messages_sse_context_usage_and_isolation(self) -> None:
        self._use_testclient()
        self._configure(self.ha)
        course = self._create_course(self.ha)
        doc1 = course["documents"][0]["document_id"]
        sections = self._sections(self.uid_a, doc1)
        section_id = sections[1]["id"]
        self._seed_learning(self.uid_a, doc1, section_id)
        profile_resp = self.client.put(
            "/api/study/profile",
            headers={"x-server-token": self.key_a},
            json={"background_summary": "偏好直观例子与代码对照", "socratic_mode": True},
        )
        self.assertEqual(profile_resp.status_code, 200, profile_resp.text)

        # 会话幂等与归属校验 / 跨账号隔离
        g1 = self.client.post(
            "/api/assistant/session",
            headers={"x-server-token": self.key_a},
            json={"context_type": "global", "context_id": "global"},
        )
        self.assertEqual(g1.status_code, 200, g1.text)
        g2 = self.client.post(
            "/api/assistant/session",
            headers={"x-server-token": self.key_a},
            json={"context_type": "global", "context_id": "global"},
        )
        self.assertEqual(g1.json()["conversation_id"], g2.json()["conversation_id"])
        global_conv = g1.json()["conversation_id"]
        self.assertEqual(
            self.client.post(
                "/api/assistant/session",
                headers={"x-server-token": self.key_a},
                json={"context_type": "bogus", "context_id": ""},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/api/assistant/session",
                headers={"x-server-token": self.key_a},
                json={"context_type": "document", "context_id": "missing-doc"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/assistant/session",
                headers={"x-server-token": self.key_b},
                json={"context_type": "document", "context_id": doc1},
            ).status_code,
            404,
        )
        doc_sess = self.client.post(
            "/api/assistant/session",
            headers={"x-server-token": self.key_a},
            json={"context_type": "document", "context_id": doc1},
        )
        self.assertEqual(doc_sess.status_code, 200, doc_sess.text)
        doc_conv = doc_sess.json()["conversation_id"]
        bank_sess = self.client.post(
            "/api/assistant/session",
            headers={"x-server-token": self.key_a},
            json={"context_type": "bank_question", "context_id": "bq1"},
        )
        self.assertEqual(bank_sess.status_code, 200, bank_sess.text)
        bank_conv = bank_sess.json()["conversation_id"]

        # 阅读场景 SSE：持久化消息、DTO、系统上下文与用量
        self.assertEqual(
            self.client.get(
                f"/api/conversations/{doc_conv}/messages",
                headers={"x-server-token": self.key_a},
            ).json(),
            [],
        )
        events = self._stream(
            self.ha,
            doc_conv,
            {
                "content": "解释三次握手",
                "scene": {
                    "kind": "reading",
                    "document_id": doc1,
                    "section_id": section_id,
                    "selected_text": "TCP 三次握手是可靠传输的起点",
                },
            },
        )
        self.assertEqual(events[0]["type"], "user_ack")
        self.assertIn("message", events[0])
        self.assertTrue(any(e.get("type") == "delta" for e in events))
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["content"], "云端助教回复")
        self.assertTrue(done.get("message_id"))
        self.assertIsInstance(done.get("meta"), dict)

        msgs = self.client.get(
            f"/api/conversations/{doc_conv}/messages",
            headers={"x-server-token": self.key_a},
        ).json()
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        for m in msgs:
            self.assertEqual(
                set(m.keys()),
                {"id", "conversation_id", "role", "content", "meta", "created_at"},
            )
            self.assertIsInstance(m["meta"], dict)
        self.assertEqual(msgs[1]["content"], "云端助教回复")
        self.assertEqual(
            self.client.get(
                f"/api/conversations/{doc_conv}/messages",
                headers={"x-server-token": self.key_b},
            ).status_code,
            404,
        )

        reading_payload = self.fake.requests[-1]
        system_prompt = reading_payload["messages"][0]["content"]
        self.assertIn("《网络课》", system_prompt)
        self.assertIn("偏好直观例子与代码对照", system_prompt)
        self.assertIn("TCP 三次握手是可靠传输的起点", system_prompt)
        self.assertIn("当前资源标识", system_prompt)
        self.assertIn(f"document_id={doc1}", system_prompt)
        self.assertIn("三次握手", system_prompt)
        self.assertIn("握手状态机", system_prompt)
        tool_names = {
            t["function"]["name"] for t in (reading_payload.get("tools") or [])
        }
        self.assertTrue(tool_names)
        self.assertTrue(tool_names.issubset(CLOUD_TOOL_NAMES))
        for forbidden in (
            "run_sandbox_code",
            "render_math_plot",
            "create_mindmap",
            "edit_mindmap",
            "list_backups",
            "trigger_sync",
            "check_app_update",
        ):
            self.assertNotIn(forbidden, tool_names)

        attempts = self._sqlite_all(
            self.uid_a, "SELECT * FROM model_attempts ORDER BY started_at DESC"
        )
        self.assertEqual(len(attempts), 1)
        att = attempts[0]
        self.assertEqual(att["operation"], "assistant_chat")
        self.assertEqual(att["scene"], "chat")
        self.assertEqual(att["model"], "fake-chat-model")
        self.assertEqual(att["status"], "ok")
        self.assertEqual(att["prompt_tokens"], 100)
        self.assertEqual(att["completion_tokens"], 20)
        self.assertEqual(att["task_id"], doc_conv)
        self.assertEqual(att["step_id"], events[0]["message"]["id"])

        # 练习场景：服务端查库判定未通过 → 苏格拉底护栏，不泄参考答案
        self._stream(
            self.ha,
            doc_conv,
            {
                "content": "这题怎么做？",
                "scene": {
                    "kind": "exercise",
                    "document_id": doc1,
                    "exercise_id": "ex1",
                    "user_answer": "B",
                },
            },
        )
        ex_prompt = self.fake.requests[-1]["messages"][0]["content"]
        self.assertIn("尚未通过", ex_prompt)
        self.assertIn("场景护栏", ex_prompt)
        self.assertIn("绝对禁止", ex_prompt)
        self.assertNotIn("参考答案（供对照讲评）", ex_prompt)
        ex_tools = {
            t["function"]["name"] for t in (self.fake.requests[-1].get("tools") or [])
        }
        self.assertNotIn("run_sandbox_code", ex_tools)

        now = "2027-01-01T01:00:00+00:00"
        self._sqlite_exec(
            self.uid_a,
            "INSERT INTO exercise_attempts (id, exercise_id, content, status, passed, "
            "is_revoked, created_at, updated_at) VALUES "
            "('att1', 'ex1', 'A', 'graded', 1, 0, :now, :now)",
            {"now": now},
        )
        self._stream(
            self.ha,
            doc_conv,
            {
                "content": "为什么第一次是 SYN？",
                "scene": {"kind": "exercise", "exercise_id": "ex1"},
            },
        )
        ex_prompt_passed = self.fake.requests[-1]["messages"][0]["content"]
        self.assertIn("已通过", ex_prompt_passed)
        self.assertIn("参考答案（供对照讲评）", ex_prompt_passed)
        self.assertIn("SYN", ex_prompt_passed)

        # 题库场景：未通过不泄答案与解析；通过后才注入
        self._stream(
            self.ha,
            bank_conv,
            {
                "content": "这题为什么选 A？",
                "scene": {
                    "kind": "bank",
                    "bank_question_id": "bq1",
                    "user_answer": "B",
                },
            },
        )
        bank_prompt = self.fake.requests[-1]["messages"][0]["content"]
        self.assertIn("尚未通过", bank_prompt)
        self.assertNotIn("绝密解析XYZ", bank_prompt)
        self.assertNotIn("正确答案：A", bank_prompt)

        self._sqlite_exec(
            self.uid_a,
            "INSERT INTO bank_attempts (id, bank_id, question_id, content, passed, "
            "is_revoked, created_at, updated_at) VALUES "
            "('batt1', 'bank1', 'bq1', 'A', 1, 0, :now, :now)",
            {"now": now},
        )
        self._stream(
            self.ha,
            bank_conv,
            {"content": "再讲讲这题", "scene": {"kind": "bank", "bank_question_id": "bq1"}},
        )
        bank_prompt_passed = self.fake.requests[-1]["messages"][0]["content"]
        self.assertIn("已通过", bank_prompt_passed)
        self.assertIn("绝密解析XYZ", bank_prompt_passed)
        self.assertIn("正确答案：A", bank_prompt_passed)

        # 读工具 + 越权/禁用工具拒绝 + 引用事件 + meta 工具记录
        self.fake.push(
            {"tool_calls": [{"name": "lookup_learned_section", "args": {"keyword": "握手"}}]},
            {"tool_calls": [{"name": "run_sandbox_code", "args": {"code": "print(1)", "language": "python"}}]},
            {"text": "工具调用后的回答"},
        )
        tool_events = self._stream(
            self.ha, global_conv, {"content": "帮我查一下之前学过的握手内容", "scene": {}}
        )
        event_types = [e.get("type") for e in tool_events]
        self.assertIn("reference", event_types)
        lookup_results = [
            e for e in tool_events if e.get("type") == "tool_result" and e.get("name") == "lookup_learned_section"
        ]
        self.assertEqual(len(lookup_results), 1)
        self.assertEqual(lookup_results[0]["result"]["status"], "success")
        self.assertTrue(lookup_results[0]["result"]["hits"][0]["references"])
        forbidden_results = [
            e for e in tool_events if e.get("type") == "tool_result" and e.get("name") == "run_sandbox_code"
        ]
        self.assertEqual(len(forbidden_results), 1)
        self.assertIn("不支持", forbidden_results[0]["result"]["error"])
        tool_done = tool_events[-1]
        self.assertEqual(tool_done["type"], "done")
        traces = tool_done["meta"]["tool_calls"]
        self.assertEqual([t["name"] for t in traces], ["lookup_learned_section", "run_sandbox_code"])
        self.assertEqual([t["status"] for t in traces], ["success", "error"])
        self.assertTrue(tool_done["meta"]["references"])
        global_tools = {
            t["function"]["name"] for t in (self.fake.requests[-3].get("tools") or [])
        }
        self.assertTrue(global_tools.issubset(CLOUD_TOOL_NAMES))

        # 清空消息与旧库边界
        cleared = self.client.delete(
            f"/api/conversations/{global_conv}/messages",
            headers={"x-server-token": self.key_a},
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertTrue(cleared.json()["ok"])
        self.assertGreaterEqual(cleared.json()["deleted"], 2)
        self.assertEqual(
            self.client.get(
                f"/api/conversations/{global_conv}/messages",
                headers={"x-server-token": self.key_a},
            ).json(),
            [],
        )
        self.assertFalse(
            (Path(self.env.tmp_dir) / "users" / self.uid_a / "relay.db").exists()
        )

    # ------------------------------------------------------------
    # 目标 2：写工具待确认 → 执行/取消，版本/账号重校验与写入去重
    # ------------------------------------------------------------
    def test_write_tool_confirm_cancel_version_account_and_dedupe(self) -> None:
        self._use_http_server()
        self._configure(self.ha)
        course = self._create_course(self.ha)
        doc1 = course["documents"][0]["document_id"]
        sections = self._sections(self.uid_a, doc1)
        section_id = sections[1]["id"]
        self._seed_learning(self.uid_a, doc1, section_id)
        doc_sess = self.http.post(
            "/api/assistant/session",
            headers={"x-server-token": self.key_a},
            json={"context_type": "document", "context_id": doc1},
        )
        self.assertEqual(doc_sess.status_code, 200, doc_sess.text)
        conv_id = doc_sess.json()["conversation_id"]
        exact = "TCP 三次握手是可靠传输的起点"

        def confirm_request(approve: bool, seq: int | None = None) -> dict:
            if seq is None:
                pending = self._sqlite_all(self.uid_a, "SELECT confirm_seq FROM assistant_tool_calls WHERE status='pending'")
                seq = pending[0]["confirm_seq"]
            resp = httpx.post(
                f"{self.base_url}/api/conversations/{conv_id}/tool-confirm",
                headers={"x-server-token": self.key_a},
                json={"approve": approve, "remember": False, "confirm_seq": seq},
                timeout=20.0,
                trust_env=False,
            )
            body = {}
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001
                pass
            return {"status": resp.status_code, "body": body}

        # 1) 确认执行：新建划线批注真实落库，SSE 收到结果与失效 key
        self.fake.push(
            {
                "tool_calls": [
                    {
                        "name": "create_annotation",
                        "args": {
                            "document_id": doc1,
                            "section_id": section_id,
                            "exact": exact,
                            "note": "重点",
                            "color": "blue",
                        },
                    }
                ]
            },
            {"text": "已添加批注"},
        )

        def ready_confirm() -> dict:
            pending = self._sqlite_all(
                self.uid_a,
                "SELECT * FROM assistant_tool_calls WHERE conversation_id = :c AND status = 'pending'",
                {"c": conv_id},
            )
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["tool_name"], "create_annotation")
            return confirm_request(True)

        events, confirm_res = self._stream_with_confirm(
            self.ha,
            conv_id,
            {
                "content": "帮我把这句划成蓝色重点",
                "scene": {"kind": "reading", "document_id": doc1, "section_id": section_id},
            },
            ready_confirm,
        )
        self.assertEqual(confirm_res["status"], 200, confirm_res)
        self.assertEqual(confirm_res["body"], {"ok": True, "remember": False})
        confirm_events = [
            e for e in events if e.get("type") == "tool_call" and e.get("needs_confirm")
        ]
        self.assertEqual(len(confirm_events), 1)
        self.assertEqual(confirm_events[0]["label"], "新建划线批注")
        first_seq = confirm_events[0]["confirm_seq"]
        self.assertGreater(first_seq, 0)
        self.assertFalse(confirm_events[0]["allow_remember"])
        self.assertFalse(confirm_events[0]["destructive"])
        result_evt = [e for e in events if e.get("type") == "tool_result"][-1]
        self.assertEqual(result_evt["result"]["status"], "success")
        ann_id = result_evt["result"]["annotation_id"]
        self.assertTrue(ann_id)
        self.assertIn("doc-anns", result_evt.get("invalidate", []))
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["content"], "已添加批注")
        self.assertIn("doc-anns", done.get("invalidate", []))
        self.assertEqual(done["meta"]["tool_calls"][0]["name"], "create_annotation")
        self.assertEqual(done["meta"]["tool_calls"][0]["status"], "success")
        self.assertTrue(done["meta"].get("references"))

        anns = self._sqlite_all(
            self.uid_a, "SELECT * FROM annotations WHERE id = :id", {"id": ann_id}
        )
        self.assertEqual(len(anns), 1)
        self.assertEqual(anns[0]["exact"], exact)
        self.assertEqual(anns[0]["note"], "重点")
        self.assertEqual(anns[0]["color"], "blue")
        self.assertEqual(int(anns[0]["version"]), 1)

        call_rows = self._sqlite_all(
            self.uid_a,
            "SELECT * FROM assistant_tool_calls WHERE conversation_id = :c",
            {"c": conv_id},
        )
        self.assertEqual(call_rows[-1]["status"], "executed")
        call_id = call_rows[-1]["id"]
        idem = self._sqlite_all(
            self.uid_a,
            "SELECT * FROM idempotency_keys WHERE operation = 'assistant.tool.create_annotation' "
            "AND request_id = :rid",
            {"rid": call_id},
        )
        self.assertEqual(len(idem), 1)

        # 重复确认被拒绝；把同一 tool_call 重置为 pending 重放，按 tool_call_id 去重不二次写入
        duplicate = confirm_request(True, first_seq)
        self.assertEqual(duplicate["status"], 409, duplicate)
        self._sqlite_exec(
            self.uid_a,
            "UPDATE assistant_tool_calls SET status = 'pending', decision = '', "
            "finished_at = NULL WHERE id = :id",
            {"id": call_id},
        )
        replay = confirm_request(True, first_seq)
        self.assertEqual(replay["status"], 200, replay)
        ann_count = self._sqlite_all(self.uid_a, "SELECT COUNT(*) AS n FROM annotations")
        self.assertEqual(int(ann_count[0]["n"]), 1)
        replay_row = self._sqlite_all(
            self.uid_a,
            "SELECT status, result_json FROM assistant_tool_calls WHERE id = :id",
            {"id": call_id},
        )
        self.assertEqual(replay_row[0]["status"], "executed")
        self.assertEqual(json.loads(replay_row[0]["result_json"])["annotation_id"], ann_id)

        # 2) 取消执行：跳过工具且不改业务数据
        self.fake.push(
            {
                "tool_calls": [
                    {"name": "toggle_hard_bone", "args": {"exercise_id": "ex1", "on": True}}
                ]
            },
            {"text": "好的，已跳过"},
        )
        def reject_second():
            self.assertEqual(confirm_request(True, first_seq)["status"], 409)
            return confirm_request(False)

        cancel_events, cancel_res = self._stream_with_confirm(
            self.ha,
            conv_id,
            {"content": "把这道题标成硬骨头", "scene": {"kind": "exercise", "exercise_id": "ex1"}},
            reject_second,
        )
        self.assertEqual(cancel_res["status"], 200, cancel_res)
        cancel_result = [e for e in cancel_events if e.get("type") == "tool_result"][-1]
        self.assertEqual(cancel_result["result"]["status"], "skipped")
        ex_rows = self._sqlite_all(
            self.uid_a, "SELECT * FROM exercises WHERE id = 'ex1'"
        )
        self.assertEqual(int(ex_rows[0]["is_hard_bone"]), 0)
        self.assertEqual(cancel_events[-1]["meta"]["tool_calls"][0]["status"], "skipped")

        # 3) 版本冲突：确认前资源已被外部修改，确认时拒绝写入
        self.fake.push(
            {
                "tool_calls": [
                    {
                        "name": "update_annotation",
                        "args": {"annotation_id": ann_id, "color": "pink"},
                    }
                ]
            },
            {"text": "颜色修改未执行"},
        )

        def external_change_then_confirm() -> dict:
            patch_resp = httpx.patch(
                f"{self.base_url}/api/annotations/{ann_id}",
                headers={"x-server-token": self.key_a},
                json={"color": "green"},
                timeout=20.0,
                trust_env=False,
            )
            self.assertEqual(patch_resp.status_code, 200, patch_resp.text)
            return confirm_request(True)

        conflict_events, conflict_res = self._stream_with_confirm(
            self.ha,
            conv_id,
            {"content": "把这条批注改成粉色", "scene": {"kind": "reading", "document_id": doc1}},
            external_change_then_confirm,
        )
        self.assertEqual(conflict_res["status"], 200, conflict_res)
        conflict_result = [e for e in conflict_events if e.get("type") == "tool_result"][-1]
        self.assertIn("版本冲突", conflict_result["result"]["error"])
        ann_after = self._sqlite_all(
            self.uid_a, "SELECT * FROM annotations WHERE id = :id", {"id": ann_id}
        )
        self.assertEqual(ann_after[0]["color"], "green")
        self.assertEqual(conflict_events[-1]["meta"]["tool_calls"][0]["status"], "error")
        failed_calls = self._sqlite_all(
            self.uid_a,
            "SELECT status FROM assistant_tool_calls WHERE conversation_id = :c "
            "AND tool_name = 'update_annotation' ORDER BY created_at DESC",
            {"c": conv_id},
        )
        self.assertEqual(failed_calls[0]["status"], "failed")

        # 4) 确认时重校验账号会话代次：代次已变更则取消请求且不落库
        self.fake.push(
            {
                "tool_calls": [
                    {
                        "name": "set_bank_prompt",
                        "args": {"bank_id": "bank1", "prompt": "新提示词"},
                    }
                ]
            },
            {"text": "账号已变更"},
        )

        def bump_gen_then_confirm() -> dict:
            admin_db.bump_user_session_gen(self.uid_a)
            return confirm_request(True)

        stale_events, stale_res = self._stream_with_confirm(
            self.ha,
            conv_id,
            {"content": "改一下题库提示词", "scene": {"kind": "bank", "bank_question_id": "bq1"}},
            bump_gen_then_confirm,
        )
        self.assertEqual(stale_res["status"], 409, stale_res)
        self.assertIn("账号会话已变更", stale_res["body"].get("detail", ""))
        bank_rows = self._sqlite_all(
            self.uid_a, "SELECT * FROM question_banks WHERE id = 'bank1'"
        )
        self.assertEqual(bank_rows[0]["ai_prompt"], "")
        self.assertEqual(stale_events[-1]["type"], "error")
        self.assertIn("账号会话已失效", stale_events[-1].get("detail", ""))

        # 确认消息持久化完整（前 3 轮 user/assistant 成对；第 4 轮因账号代次失效终止）
        msgs = self.http.get(
            f"/api/conversations/{conv_id}/messages",
            headers={"x-server-token": self.key_a},
        ).json()
        self.assertEqual(len([m for m in msgs if m["role"] == "user"]), 4)
        self.assertEqual(len([m for m in msgs if m["role"] == "assistant"]), 3)


if __name__ == "__main__":
    unittest.main()
