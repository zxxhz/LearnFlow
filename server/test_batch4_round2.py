"""批次 4 第二轮定向验收：云端思维导图、数学绘图修复与拍照解题。"""
from __future__ import annotations

import io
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

from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.main import app
from server.model_client import set_model_transport
from server.tunnel import tunnel_manager


class Round2FakeModel:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.script: list[dict] = []
        self.default_text = "云端回答"

    def push(self, *items: dict) -> None:
        with self.lock:
            self.script.extend(items)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        with self.lock:
            self.requests.append(
                {
                    "url": str(request.url),
                    "payload": payload,
                    "headers": dict(request.headers),
                }
            )
            call_no = len(self.requests)
            item = self.script.pop(0) if self.script else {"text": self.default_text}
        if payload.get("stream"):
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
                        "prompt_tokens": int(item.get("prompt_tokens", 80)),
                        "completion_tokens": int(item.get("completion_tokens", 30)),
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
        if "json" in item:
            content = json.dumps(item["json"], ensure_ascii=False)
        else:
            content = str(item.get("text") or "{}")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {
                    "prompt_tokens": int(item.get("prompt_tokens", 80)),
                    "completion_tokens": int(item.get("completion_tokens", 30)),
                },
            },
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def _parse_sse(lines) -> list[dict]:
    events: list[dict] = []
    for line in lines:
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


def _make_png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (40, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


class Batch4Round2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.user_a, self.key_a = self.env.create_user(name="导图用户A")
        self.user_b, self.key_b = self.env.create_user(name="导图用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a, "accept": "text/event-stream"}
        self.hb = {"x-server-token": self.key_b, "accept": "text/event-stream"}
        self.fake = Round2FakeModel()
        set_model_transport(self.fake.transport())

        async def _fail(*_args, **_kwargs):
            raise AssertionError("云端第二轮不得调用旧隧道")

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

    def _tenant_db_path(self, uid: str) -> Path:
        return Path(self.env.tmp_dir) / "users" / uid / "learnflow.db"

    def _sqlite_all(self, uid: str, sql: str, params: dict | tuple = ()) -> list[dict]:
        conn = sqlite3.connect(str(self._tenant_db_path(uid)), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _configure(self, headers: dict[str, str], model: str = "fake-model") -> None:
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

    def _stream(self, headers: dict[str, str], path: str, body: dict) -> list[dict]:
        with self._http_client().stream(
            "POST", path, headers=headers, json=body
        ) as resp:
            if resp.status_code != 200:
                self.fail(f"stream status {resp.status_code}: {resp.read()}")
            return _parse_sse(resp.iter_lines())

    def _stream_with_confirm(
        self,
        headers: dict[str, str],
        path: str,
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
                holder["confirm"] = on_ready(holder)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        events: list[dict] = []
        try:
            with self._http_client().stream(
                "POST", path, headers=headers, json=body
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
                        holder["seq"] = evt.get("confirm_seq")
                        ready.set()
        finally:
            ready.set()
            thread.join(timeout=15)
        if errors:
            raise errors[0]
        return events, holder.get("confirm") or {}

    # ------------------------------------------------------------
    # 目标 1：导图 CRUD/导入/生成/导出/节点问答与租户隔离
    # ------------------------------------------------------------
    def test_mindmap_crud_import_generate_export_node_and_isolation(self) -> None:
        self._use_testclient()
        self._configure(self.ha)
        gen_tree = {
            "title": "计算机网络导图",
            "root": {
                "title": "计算机网络",
                "summary": "分层体系概览",
                "children": [
                    {
                        "title": "应用层",
                        "summary": "HTTP/DNS",
                        "children": [{"title": "HTTP", "summary": "请求响应"}],
                    },
                    {"title": "传输层", "summary": "TCP/UDP"},
                ],
            },
        }
        self.fake.push({"json": gen_tree})
        gen = self.client.post(
            "/api/mindmaps/generate",
            headers={"x-server-token": self.key_a},
            json={"prompt": "计算机网络", "depth": 3},
        )
        self.assertEqual(gen.status_code, 200, gen.text)
        gen_detail = gen.json()
        map_id = gen_detail["id"]
        self.assertEqual(gen_detail["title"], "计算机网络导图")
        self.assertEqual(gen_detail["source"], "generate")
        self.assertEqual(gen_detail["version"], 1)
        self.assertEqual(gen_detail["root"]["title"], "计算机网络")
        attempts = self._sqlite_all(
            self.uid_a,
            "SELECT a.operation, a.status, a.total_tokens, t.kind AS task_kind, t.status AS task_status "
            "FROM model_attempts a JOIN generation_tasks t ON t.id = a.task_id",
        )
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["operation"], "mindmap_generate")
        self.assertEqual(attempts[0]["status"], "ok")
        self.assertEqual(attempts[0]["total_tokens"], 110)
        self.assertEqual(attempts[0]["task_kind"], "mindmap_generate")
        self.assertEqual(attempts[0]["task_status"], "done")

        # 列表与跨账号隔离
        listed = self.client.get("/api/mindmaps", headers={"x-server-token": self.key_a})
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(len(listed.json()), 1)
        self.assertEqual(listed.json()[0]["id"], map_id)
        self.assertEqual(listed.json()[0]["node_count"], 4)
        self.assertEqual(
            self.client.get("/api/mindmaps", headers={"x-server-token": self.key_b}).json(),
            [],
        )
        for method, path in (
            ("get", f"/api/mindmaps/{map_id}"),
            ("delete", f"/api/mindmaps/{map_id}"),
            ("get", f"/api/mindmaps/{map_id}/export"),
            ("get", f"/api/mindmaps/{map_id}/export.json"),
        ):
            resp = getattr(self.client, method)(path, headers={"x-server-token": self.key_b})
            self.assertEqual(resp.status_code, 404, f"{method} {path}")
        self.assertEqual(
            self.client.put(
                f"/api/mindmaps/{map_id}",
                headers={"x-server-token": self.key_b},
                json={"title": "越权"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/mindmaps/{map_id}/agent",
                headers={"x-server-token": self.key_b, "accept": "text/event-stream"},
                json={"message": "改一下"},
            ).status_code,
            404,
        )

        # 新建空白 + 导入 + 导出
        blank = self.client.post(
            "/api/mindmaps",
            headers={"x-server-token": self.key_a},
            json={"title": "空白导图", "topic": "测试"},
        )
        self.assertEqual(blank.status_code, 200, blank.text)
        blank_id = blank.json()["id"]
        self.assertEqual(blank.json()["source"], "manual")
        self.assertTrue(blank.json()["root"]["children"])
        imported = self.client.post(
            "/api/mindmaps/import",
            headers={"x-server-token": self.key_a},
            json={
                "title": "",
                "content": "# 导入根\n\n## 分支一\n- 子节点\n\n## 分支二",
            },
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        imp = imported.json()
        self.assertEqual(imp["source"], "import")
        self.assertEqual(imp["title"], "导入根")
        self.assertEqual(imp["root"]["children"][0]["title"], "分支一")
        md = self.client.get(
            f"/api/mindmaps/{imp['id']}/export",
            headers={"x-server-token": self.key_a},
        )
        self.assertEqual(md.status_code, 200, md.text)
        self.assertIn("- 导入根", md.json()["markdown"])
        self.assertIn("  - 分支一", md.json()["markdown"])
        raw_json = self.client.get(
            f"/api/mindmaps/{imp['id']}/export.json",
            headers={"x-server-token": self.key_a},
        )
        self.assertEqual(raw_json.status_code, 200, raw_json.text)
        self.assertIn("attachment; filename*=UTF-8''", raw_json.headers["content-disposition"])
        exported = json.loads(raw_json.text)
        self.assertEqual(exported["title"], "导入根")
        self.assertIn("root", exported)
        self.assertIn("settings", exported)

        # 版本冲突：旧 base_version 不得覆盖新内容
        node_id = gen_detail["root"]["children"][0]["id"]
        updated = self.client.put(
            f"/api/mindmaps/{map_id}",
            headers={"x-server-token": self.key_a},
            json={
                "title": "改名导图",
                "root": {
                    **gen_detail["root"],
                    "children": [{"id": node_id, "title": "应用层新版", "summary": "已更新"}],
                },
                "base_version": 1,
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["version"], 2)
        self.assertEqual(updated.json()["title"], "改名导图")
        stale = self.client.put(
            f"/api/mindmaps/{map_id}",
            headers={"x-server-token": self.key_a},
            json={
                "title": "旧版本覆盖",
                "root": {"id": "node_root", "title": "旧覆盖"},
                "base_version": 1,
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["code"], "VERSION_CONFLICT")
        self.assertIn("版本冲突", stale.json()["detail"])
        self.assertEqual(stale.json()["current_version"], 2)
        fresh = self.client.get(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        ).json()
        self.assertEqual(fresh["title"], "改名导图")
        self.assertEqual(fresh["root"]["children"][0]["title"], "应用层新版")
        stale_ts = self.client.put(
            f"/api/mindmaps/{map_id}",
            headers={"x-server-token": self.key_a},
            json={"title": "旧时间戳覆盖", "base_updated_at": gen_detail["updated_at"]},
        )
        self.assertEqual(stale_ts.status_code, 409, stale_ts.text)

        # 按课程生成：租户课程大纲/章节进入材料
        course = self.client.post(
            "/api/courses/manual",
            headers={"x-server-token": self.key_a},
            json={
                "title": "操作系统课",
                "topic": "操作系统",
                "chapters": [{"title": "第一章 进程", "markdown": "# 第一章 进程\n\n正文"}],
            },
        ).json()
        course_id = course["id"]
        self.fake.push({"json": {"title": "OS导图", "root": {"title": "操作系统", "children": [{"title": "进程"}]}}})
        course_gen = self.client.post(
            "/api/mindmaps/generate",
            headers={"x-server-token": self.key_a},
            json={"course_id": course_id, "depth": 2, "include_details": True},
        )
        self.assertEqual(course_gen.status_code, 200, course_gen.text)
        self.assertEqual(course_gen.json()["source"], "course")
        self.assertEqual(course_gen.json()["course_id"], course_id)
        prompt_text = "\n".join(
            str(m.get("content") or "") for m in self.fake.requests[-1]["payload"]["messages"]
        )
        self.assertIn("操作系统课", prompt_text)
        self.assertIn("第一章 进程", prompt_text)

        # 节点详情 SSE + 持久化回写；节点问答 SSE
        self.fake.push({"text": "节点深度解析正文"})
        detail_events = self._stream(
            self.ha,
            f"/api/mindmaps/{map_id}/nodes/{node_id}/detail",
            {"instruction": "多举例子"},
        )
        self.assertTrue(any(e.get("type") == "delta" for e in detail_events))
        detail_done = detail_events[-1]
        self.assertEqual(detail_done["type"], "done")
        self.assertEqual(detail_done["node_id"], node_id)
        self.assertTrue(detail_done["persisted"])
        after_detail = self.client.get(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        ).json()
        target = after_detail["root"]["children"][0]
        self.assertEqual(target["detail"], "节点深度解析正文")
        self.assertEqual(after_detail["version"], 3)

        self.fake.push({"text": "节点追问回答"})
        qa_events = self._stream(
            self.ha,
            f"/api/mindmaps/{map_id}/nodes/{node_id}/qa",
            {"question": "为什么？", "history": [{"role": "user", "content": "前问"}]},
        )
        self.assertTrue(any(e.get("type") == "delta" for e in qa_events))
        self.assertEqual(qa_events[-1]["type"], "done")
        qa_attempts = self._sqlite_all(
            self.uid_a,
            "SELECT a.operation, a.status, t.kind AS task_kind, t.status AS task_status "
            "FROM model_attempts a JOIN generation_tasks t ON t.id = a.task_id "
            "WHERE a.operation IN ('mindmap_node_detail','mindmap_node_qa') ORDER BY a.started_at",
        )
        self.assertEqual([a["operation"] for a in qa_attempts], ["mindmap_node_detail", "mindmap_node_qa"])
        self.assertTrue(all(a["status"] == "ok" and a["task_status"] == "done" for a in qa_attempts))

        missing_events = self._stream(
            self.ha,
            f"/api/mindmaps/{map_id}/nodes/missing-node/qa",
            {"question": "在吗"},
        )
        self.assertEqual(missing_events[-1]["type"], "error")
        self.assertIn("节点不存在", missing_events[-1]["detail"])

        deleted = self.client.delete(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(
            self.client.get(
                f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
            ).status_code,
            404,
        )
        self.assertFalse((Path(self.env.tmp_dir) / "users" / self.uid_a / "relay.db").exists())

    # ------------------------------------------------------------
    # 目标 1：导图 Agent 修改、删除确认（52 位 confirm_seq 必传）与版本冲突
    # ------------------------------------------------------------
    def test_mindmap_agent_confirm_seq_version_conflict_and_account_check(self) -> None:
        self._use_http_server()
        self._configure(self.ha)
        created = self.http.post(
            "/api/mindmaps",
            headers={"x-server-token": self.key_a},
            json={"title": "Agent 测试导图", "topic": "测试"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        detail = created.json()
        map_id = detail["id"]
        root_id = detail["root"]["id"]
        child_a = detail["root"]["children"][0]["id"]
        child_b = detail["root"]["children"][1]["id"]
        child_c = detail["root"]["children"][2]["id"]

        def confirm_call(seq, approve=True):
            resp = httpx.post(
                f"{self.base_url}/api/mindmaps/{map_id}/agent/confirm",
                headers={"x-server-token": self.key_a},
                json={"approve": approve, "confirm_seq": seq},
                timeout=20.0,
                trust_env=False,
            )
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001
                body = {}
            return {"status": resp.status_code, "body": body}

        # 确认 Agent 修改：add_nodes 落库并返回 tree_update
        self.fake.push(
            {
                "tool_calls": [
                    {
                        "name": "add_nodes",
                        "args": {
                            "parent_id": root_id,
                            "nodes": [{"title": "新分支", "summary": "新增说明"}],
                        },
                    }
                ]
            },
            {"text": "已新增分支"},
        )
        events, approved = self._stream_with_confirm(
            self.ha,
            f"/api/mindmaps/{map_id}/agent",
            {"message": "在根节点下加一个新分支", "selected_node_id": root_id, "history": []},
            lambda holder: confirm_call(holder["seq"]),
        )
        self.assertEqual(approved["status"], 200)
        self.assertTrue(any(e.get("type") == "tree_update" for e in events))
        add_result = [e for e in events if e.get("type") == "tool_result"][-1]
        self.assertTrue(add_result["success"])
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertIsNotNone(done.get("tree"))
        fresh = self.http.get(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        ).json()
        self.assertEqual(fresh["version"], 2)
        self.assertTrue(
            any(c["title"] == "新分支" for c in fresh["root"]["children"])
        )

        # 删除确认：confirm_seq 为 52 位单次调用绑定；缺省必传 -> 422
        self.fake.push(
            {"tool_calls": [{"name": "delete_nodes", "args": {"node_ids": [child_a]}}]},
            {"text": "已删除节点"},
        )
        events, confirm_res = self._stream_with_confirm(
            self.ha,
            f"/api/mindmaps/{map_id}/agent",
            {"message": "删掉第一个分支", "selected_node_id": None, "history": []},
            lambda holder: confirm_call(holder["seq"], True),
        )
        seq = events[0].get("confirm_seq")
        self.assertIsInstance(seq, int)
        self.assertGreater(seq, 2**32)
        self.assertLessEqual(seq, 2**53 - 1)
        self.assertEqual(confirm_res["status"], 200, confirm_res)
        self.assertEqual(confirm_res["body"], {"ok": True})
        self.assertTrue(any(e.get("type") == "tree_update" for e in events))
        del_result = [e for e in events if e.get("type") == "tool_result"][-1]
        self.assertTrue(del_result["success"])
        self.assertEqual(events[-1]["type"], "done")
        after_del = self.http.get(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        ).json()
        self.assertFalse(
            any(c["id"] == child_a for c in after_del["root"]["children"])
        )
        self.assertEqual(after_del["version"], 3)
        missing_seq = httpx.post(
            f"{self.base_url}/api/mindmaps/{map_id}/agent/confirm",
            headers={"x-server-token": self.key_a},
            json={"approve": True},
            timeout=20.0,
            trust_env=False,
        )
        self.assertEqual(missing_seq.status_code, 422)
        wrong_seq = confirm_call(seq, True)
        self.assertEqual(wrong_seq["status"], 409, wrong_seq)

        # 取消删除：节点保留
        self.fake.push(
            {"tool_calls": [{"name": "delete_nodes", "args": {"node_ids": [child_b]}}]},
            {"text": "已取消删除"},
        )
        cancel_events, cancel_res = self._stream_with_confirm(
            self.ha,
            f"/api/mindmaps/{map_id}/agent",
            {"message": "删掉第二个分支", "selected_node_id": None, "history": []},
            lambda holder: confirm_call(holder["seq"], False),
        )
        self.assertEqual(cancel_res["status"], 200, cancel_res)
        cancel_result = [e for e in cancel_events if e.get("type") == "tool_result"][-1]
        self.assertFalse(cancel_result["success"])
        self.assertIn("未授权", cancel_result["detail"])
        still = self.http.get(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        ).json()
        self.assertTrue(any(c["id"] == child_b for c in still["root"]["children"]))

        # 并发版本冲突：确认前导图被外部修改，确认时拒绝删除
        self.fake.push(
            {"tool_calls": [{"name": "delete_nodes", "args": {"node_ids": [child_b]}}]},
            {"text": "版本冲突未删除"},
        )

        def external_change_then_confirm(holder):
            current = self.http.get(
                f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
            ).json()
            patch = self.http.put(
                f"/api/mindmaps/{map_id}",
                headers={"x-server-token": self.key_a},
                json={"title": "外部改名", "base_version": current["version"]},
            )
            self.assertEqual(patch.status_code, 200, patch.text)
            return confirm_call(holder["seq"], True)

        conflict_events, conflict_res = self._stream_with_confirm(
            self.ha,
            f"/api/mindmaps/{map_id}/agent",
            {"message": "删掉第二个分支", "selected_node_id": None, "history": []},
            external_change_then_confirm,
        )
        self.assertEqual(conflict_res["status"], 200, conflict_res)
        conflict_result = [e for e in conflict_events if e.get("type") == "tool_result"][-1]
        self.assertFalse(conflict_result["success"])
        self.assertIn("版本冲突", conflict_result["detail"])
        after_conflict = self.http.get(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        ).json()
        self.assertTrue(any(c["id"] == child_b for c in after_conflict["root"]["children"]))
        self.assertEqual(after_conflict["title"], "外部改名")

        # 确认时重校验账号会话代次：代次变更后确认被拒绝且不删除
        self.fake.push(
            {"tool_calls": [{"name": "delete_nodes", "args": {"node_ids": [child_c]}}]},
            {"text": "账号变更"},
        )

        def bump_gen_then_confirm(holder):
            admin_db.bump_user_session_gen(self.uid_a)
            return confirm_call(holder["seq"], True)

        stale_events, stale_res = self._stream_with_confirm(
            self.ha,
            f"/api/mindmaps/{map_id}/agent",
            {"message": "删掉第三个分支", "selected_node_id": None, "history": []},
            bump_gen_then_confirm,
        )
        self.assertEqual(stale_res["status"], 409, stale_res)
        self.assertIn("账号会话已变更", stale_res["body"].get("detail", ""))
        self.assertEqual(stale_events[-1]["type"], "error")
        self.assertIn("账号会话已失效", stale_events[-1].get("detail", ""))
        after_stale = self.http.get(
            f"/api/mindmaps/{map_id}", headers={"x-server-token": self.key_a}
        ).json()
        self.assertTrue(any(c["id"] == child_c for c in after_stale["root"]["children"]))

        agent_attempts = self._sqlite_all(
            self.uid_a,
            "SELECT a.operation, a.status, t.kind AS task_kind FROM model_attempts a "
            "JOIN generation_tasks t ON t.id = a.task_id WHERE a.operation = 'mindmap_agent'",
        )
        self.assertTrue(agent_attempts)
        self.assertTrue(all(a["task_kind"] == "mindmap_agent" for a in agent_attempts))
        self.assertFalse((Path(self.env.tmp_dir) / "users" / self.uid_a / "relay.db").exists())

    # ------------------------------------------------------------
    # 目标 2：数学公式渲染/修复与拍照解题
    # ------------------------------------------------------------
    def test_math_render_fix_and_photo_solve(self) -> None:
        self._use_testclient()
        self._configure(self.ha)
        # 数学渲染无需模型，未配置模型的 B 也能用
        rendered = self.client.post(
            "/api/math/render",
            headers={"x-server-token": self.key_b},
            json={"expressions": "sin(x)\ncos(x)", "x_min": -3, "x_max": 3},
        )
        self.assertEqual(rendered.status_code, 200, rendered.text)
        self.assertIn("<svg", rendered.json()["svg"])

        # 表达式安全约束：属性链/未知符号/区间非法/空表达式
        for bad_expr, expected in (
            ("().__class__.__bases__[0].__subclasses__()", "无法解析"),
            ("y + 1", "未知符号"),
            ("2**999999", "指数过大"),
        ):
            bad = self.client.post(
                "/api/math/render",
                headers={"x-server-token": self.key_a},
                json={"expressions": bad_expr},
            )
            self.assertEqual(bad.status_code, 400, bad.text)
            self.assertIn(expected, bad.json()["detail"])
        self.assertEqual(
            self.client.post(
                "/api/math/render",
                headers={"x-server-token": self.key_a},
                json={"expressions": "sin(x)", "x_min": 5, "x_max": 1},
            ).status_code,
            422,
        )
        self.assertEqual(
            self.client.post(
                "/api/math/render",
                headers={"x-server-token": self.key_a},
                json={"expressions": "   "},
            ).status_code,
            422,
        )

        # AI 修复：ModelCaller 用量 + 修正后重新渲染
        self.fake.push({"json": {"expressions": "x**2"}})
        fixed = self.client.post(
            "/api/math/fix",
            headers={"x-server-token": self.key_a},
            json={"expressions": "x^", "error": "表达式语法错误", "x_min": -2, "x_max": 2},
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)
        self.assertEqual(fixed.json()["expressions"], "x**2")
        self.assertIn("<svg", fixed.json()["svg"])
        fix_attempts = self._sqlite_all(
            self.uid_a,
            "SELECT a.operation, a.status, t.kind AS task_kind, t.status AS task_status "
            "FROM model_attempts a JOIN generation_tasks t ON t.id = a.task_id "
            "WHERE a.operation = 'math_fix'",
        )
        self.assertEqual(len(fix_attempts), 1)
        self.assertEqual(fix_attempts[0]["status"], "ok")
        self.assertEqual(fix_attempts[0]["task_status"], "done")

        self.fake.push({"json": {"expressions": "())("}})
        still_bad = self.client.post(
            "/api/math/fix",
            headers={"x-server-token": self.key_a},
            json={"expressions": "x^", "error": "解析失败"},
        )
        self.assertEqual(still_bad.status_code, 400, still_bad.text)
        self.assertIn("AI 修正后仍无法绘图", still_bad.json()["detail"])
        no_model_fix = self.client.post(
            "/api/math/fix",
            headers={"x-server-token": self.key_b},
            json={"expressions": "x^", "error": "解析失败"},
        )
        self.assertEqual(no_model_fix.status_code, 400, no_model_fix.text)
        self.assertEqual(no_model_fix.json()["code"], "MODEL_NOT_CONFIGURED")

        # 拍照解题：受限子进程图片解析 + 视觉消息 + ModelCaller 流式用量
        png = _make_png()
        self.fake.push({"text": "### 答案\n42"})
        photo = self.client.post(
            "/api/solve/photo",
            headers={"x-server-token": self.key_a},
            data={"hint": "只解第一题"},
            files=[("images", ("question.png", png, "image/png"))],
        )
        self.assertEqual(photo.status_code, 200, photo.text)
        events = _parse_sse(photo.text.splitlines())
        text = "".join(e.get("text", "") for e in events if e.get("type") == "delta")
        self.assertEqual(text, "### 答案\n42")
        self.assertEqual(events[-1]["type"], "done")
        vision_req = self.fake.requests[-1]
        self.assertEqual(vision_req["payload"]["model"], "fake-model")
        self.assertTrue(
            any(
                isinstance(p, dict) and p.get("type") == "image_url"
                for m in vision_req["payload"]["messages"]
                for p in (m.get("content") if isinstance(m.get("content"), list) else [])
            )
        )
        prompt_text = "\n".join(
            str(p.get("text") or "")
            for m in vision_req["payload"]["messages"]
            for p in (m.get("content") if isinstance(m.get("content"), list) else [])
            if isinstance(p, dict)
        ) + "\n".join(
            str(m.get("content") or "")
            for m in vision_req["payload"]["messages"]
            if isinstance(m.get("content"), str)
        )
        self.assertIn("只解第一题", prompt_text)
        solve_attempts = self._sqlite_all(
            self.uid_a,
            "SELECT a.operation, a.status, a.total_tokens, t.kind AS task_kind, t.status AS task_status "
            "FROM model_attempts a JOIN generation_tasks t ON t.id = a.task_id "
            "WHERE a.operation = 'solve_photo'",
        )
        self.assertEqual(len(solve_attempts), 1)
        self.assertEqual(solve_attempts[0]["status"], "ok")
        self.assertEqual(solve_attempts[0]["task_kind"], "solve_photo")
        self.assertEqual(solve_attempts[0]["task_status"], "done")

        # 拍照边界：无模型、超数量、非图片、矢量图
        no_model = self.client.post(
            "/api/solve/photo",
            headers={"x-server-token": self.key_b},
            data={"hint": ""},
            files=[("images", ("q.png", png, "image/png"))],
        )
        self.assertEqual(no_model.status_code, 400, no_model.text)
        self.assertEqual(no_model.json()["code"], "MODEL_NOT_CONFIGURED")
        too_many = self.client.post(
            "/api/solve/photo",
            headers={"x-server-token": self.key_a},
            data={"hint": ""},
            files=[("images", (f"q{i}.png", png, "image/png")) for i in range(4)],
        )
        self.assertEqual(too_many.status_code, 400, too_many.text)
        not_image = self.client.post(
            "/api/solve/photo",
            headers={"x-server-token": self.key_a},
            data={"hint": ""},
            files=[("images", ("a.txt", b"hello", "text/plain"))],
        )
        self.assertEqual(not_image.status_code, 400, not_image.text)
        svg_file = self.client.post(
            "/api/solve/photo",
            headers={"x-server-token": self.key_a},
            data={"hint": ""},
            files=[("images", ("a.svg", b"<svg/>", "image/svg+xml"))],
        )
        self.assertEqual(svg_file.status_code, 400, svg_file.text)
        empty_file = self.client.post(
            "/api/solve/photo",
            headers={"x-server-token": self.key_a},
            data={"hint": ""},
            files=[("images", ("empty.png", b"", "image/png"))],
        )
        self.assertEqual(empty_file.status_code, 400, empty_file.text)
        self.assertFalse((Path(self.env.tmp_dir) / "users" / self.uid_a / "relay.db").exists())


if __name__ == "__main__":
    unittest.main()
