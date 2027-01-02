"""批次 2 首轮定向验收：租户持久任务/步骤/attempt 用量、恢复、SSE 序号与无节点生成。

使用 httpx.MockTransport 模拟 OpenAI 兼容模型（不访问网络、不依赖节点/隧道）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from sqlalchemy import text
from starlette.testclient import TestClient

from learnflow_core.imports import sha256_hex
from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.generation_runner import (
    INTERRUPTED_DETAIL,
    generation_scheduler,
    recover_tenant_tasks,
)
from server.main import app
from server.model_client import set_model_transport
from server.tenancy import delete_tenant_storage
from server.tenant_db import tenant_engine_pool
from server.tunnel import tunnel_manager
from server.workspace import ServerLearningWorkspace


async def _db_all(uid: str, sql: str, params: dict | None = None):
    async with tenant_engine_pool.session(uid) as db:
        rows = (await db.execute(text(sql), params or {})).mappings().all()
    return [dict(r) for r in rows]


async def _db_one(uid: str, sql: str, params: dict | None = None):
    rows = await _db_all(uid, sql, params)
    return rows[0] if rows else None


class FakeModel:
    """可配置的 OpenAI 兼容假模型（httpx.MockTransport）。"""

    def __init__(
        self,
        *,
        outline_chapters=None,
        fail_once_titles=None,
        block=False,
        chapter_delay: float = 0.0,
    ):
        self.requests: list[dict] = []
        self.outline_chapters = outline_chapters or ["第一章 基础", "第二章 进阶"]
        self.fail_once_titles = set(fail_once_titles or [])
        self.failed_once: set[str] = set()
        self.block = block
        self.chapter_delay = chapter_delay
        self.call_count = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        self.requests.append(
            {
                "url": str(request.url),
                "path": request.url.path,
                "payload": payload,
                "headers": dict(request.headers),
            }
        )
        self.call_count += 1
        messages = payload.get("messages") or []
        prompt = "\n".join(str(m.get("content") or "") for m in messages)
        # 大纲请求（共享模板特征）
        if "只输出一个合法 JSON 对象" in prompt or "课程设计师" in prompt:
            topic = "星图协议"
            for line in prompt.splitlines():
                if "学习主题" in line:
                    continue
            # 从模板渲染后的“学习主题”下一行取主题
            lines = prompt.splitlines()
            for i, line in enumerate(lines):
                if line.strip() == "## 学习主题" and i + 1 < len(lines):
                    topic = lines[i + 1].strip()
                    break
            title = f"{topic}精讲" if topic else "课程精讲"
            if "B" in topic or "/b/" in str(request.url):
                title = f"B课程-{topic}"
            content = json.dumps(
                {
                    "title": title,
                    "chapters": [
                        {"title": t, "points": [f"{t}要点一", f"{t}要点二"]}
                        for t in self.outline_chapters
                    ],
                },
                ensure_ascii=False,
            )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        # 章节请求
        chapter_title = ""
        lines = prompt.splitlines()
        for i, line in enumerate(lines):
            if line.strip() == "## 本章标题" and i + 1 < len(lines):
                chapter_title = lines[i + 1].strip()
                break
        if self.chapter_delay:
            await asyncio.sleep(self.chapter_delay)
        if self.block:
            # 模拟长时间上游调用；由测试通过 drain/cancel 中断（不阻塞事件循环）
            await asyncio.sleep(5.0)
        for marker in list(self.fail_once_titles):
            if marker in chapter_title and marker not in self.failed_once:
                self.failed_once.add(marker)
                return httpx.Response(
                    500,
                    json={"error": {"message": "fake upstream failure"}},
                )
        marker_text = f"星图协议正文-{chapter_title}"
        if "/v1/b/" in str(request.url):
            marker_text = f"B用户正文-{chapter_title}"
        body = (
            f"# {chapter_title}\n\n"
            f"{marker_text}。\n\n"
            f"## 小节\n\n这是{chapter_title}的详细内容。\n\n"
            f"<LEARNFLOW_META>\n"
            + json.dumps(
                {
                    "summary": f"{chapter_title}摘要",
                    "knowledge_points": [
                        {"title": f"{chapter_title}知识点", "summary": "要点", "heading": "小节"}
                    ],
                    "highlights": [],
                },
                ensure_ascii=False,
            )
            + "\n</LEARNFLOW_META>"
        )
        usage = (
            {"prompt_tokens": 50, "completion_tokens": 30}
            if "/v1/b/" in str(request.url)
            else {"prompt_tokens": 80, "completion_tokens": 40}
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": body}}],
                "usage": usage,
            },
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class CloudGenerationBatch2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="生成用户A")
        self.user_b, self.key_b = self.env.create_user(name="生成用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}
        self._tunnel_calls: list[str] = []

        async def _fail_full(*args, **kwargs):
            self._tunnel_calls.append("dispatch_full")
            raise AssertionError("云端生成不得调用旧隧道 dispatch_full")

        async def _fail_request(*args, **kwargs):
            self._tunnel_calls.append("dispatch_request")
            raise AssertionError("云端生成不得调用旧隧道 dispatch_request")

        self.addCleanup(self._restore_tunnel)

    def _restore_env(self) -> None:
        set_model_transport(None)
        if self._old_secret_env is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret_env

    def _restore_tunnel(self) -> None:
        pass

    def _exit_client(self) -> None:
        try:
            self.client.portal.call(generation_scheduler.shutdown)
            self.client.portal.call(tenant_engine_pool.close_all)
        finally:
            self.client.__exit__(None, None, None)

    def _relay_dbs(self) -> list[Path]:
        return list(self.env.tmp_dir.rglob("relay.db"))

    def _configure(
        self,
        headers: dict[str, str],
        *,
        base_url: str = "http://fake.local/v1/a",
        model: str = "fake-model-a",
        api_key: str = "sk-fake-a-12345678",
    ) -> None:
        resp = self.client.put(
            "/api/settings",
            headers=headers,
            json={
                "llm": {"base_url": base_url, "model": model, "api_key": api_key}
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _wait_idle(self) -> None:
        self.client.portal.call(generation_scheduler.wait_idle, 15.0)

    def _read_sse(self, url: str, headers: dict[str, str]) -> list[dict]:
        events: list[dict] = []
        with self.client.stream("GET", url, headers=headers) as resp:
            self.assertEqual(resp.status_code, 200, resp.read())
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
        return events

    def _seed_task_states(
        self,
        *,
        uid: str,
        headers: dict[str, str],
        outline_chapters: list[str],
        step_states: list[str],
        staged_bodies: dict[int, str] | None = None,
    ) -> dict:
        """通过 API 建课，然后直接落库模拟崩溃现场（running/staged）。"""
        created = self.client.post(
            "/api/courses",
            headers=headers,
            json={"topic": "恢复测试", "chapter_count": len(outline_chapters)},
        )
        self.assertEqual(created.status_code, 200, created.text)
        course_id = created.json()["course"]["id"]
        user = admin_db.get_api_user_by_id(uid)
        session_gen = int(user["session_gen"])
        task_id = "task" + "a" * 28
        doc_ids = [f"doc{i}" + "b" * 28 for i in range(len(outline_chapters))]
        step_ids = [f"stp{i}" + "c" * 28 for i in range(len(outline_chapters))]
        workspace = ServerLearningWorkspace(uid, session_gen=session_gen)
        # 保证该任务按 created_at 排在刚生成的大纲任务之后（最新任务）
        now = "2099-01-01T00:00:00+00:00"
        staged_info: dict[int, dict] = {}
        if staged_bodies:
            for idx, body in staged_bodies.items():
                rel = f"courses/{course_id}/{doc_ids[idx]}/staged/{task_id}_{step_ids[idx]}.md"
                target = workspace.resolve_file(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")
                staged_info[idx] = {"path": rel, "hash": sha256_hex(body)}

        async def _seed():
            async with tenant_engine_pool.session(uid) as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                await db.execute(
                    text(
                        "INSERT INTO generation_tasks "
                        "(id, kind, course_id, input_version, dedupe_key, session_gen, status, "
                        " request_json, error, last_seq, created_at, updated_at, started_at, finished_at) "
                        "VALUES (:id, 'course_generate', :cid, 1, '', :gen, 'running', '{}', "
                        "        NULL, 0, :now, :now, :now, NULL)"
                    ),
                    {"id": task_id, "cid": course_id, "gen": session_gen, "now": now},
                )
                for i, title in enumerate(outline_chapters):
                    await db.execute(
                        text(
                            "INSERT INTO documents "
                            "(id, course_id, chapter_index, title, version, file_path, "
                            " summary, status, source, updated_at, error) "
                            "VALUES (:id, :cid, :idx, :title, 0, NULL, NULL, :status, "
                            "        'generated', :now, NULL)"
                        ),
                        {
                            "id": doc_ids[i],
                            "cid": course_id,
                            "idx": i + 1,
                            "title": title,
                            "status": "generating" if step_states[i] == "running" else "pending",
                            "now": now,
                        },
                    )
                    out_path = staged_info.get(i, {}).get("path")
                    out_hash = staged_info.get(i, {}).get("hash")
                    await db.execute(
                        text(
                            "INSERT INTO task_steps "
                            "(id, task_id, course_id, document_id, chapter_index, operation, "
                            " input_version, round, status, attempt_count, output_file_path, "
                            " output_content_hash, summary, error, created_at, updated_at) "
                            "VALUES (:id, :tid, :cid, :doc_id, :idx, 'chapter', 1, 1, :status, "
                            "        1, :path, :hash, :summary, NULL, :now, :now)"
                        ),
                        {
                            "id": step_ids[i],
                            "tid": task_id,
                            "cid": course_id,
                            "doc_id": doc_ids[i],
                            "idx": i + 1,
                            "status": step_states[i],
                            "path": out_path,
                            "hash": out_hash,
                            "summary": f"摘要{i + 1}" if out_path else None,
                            "now": now,
                        },
                    )
                    if step_states[i] == "running":
                        await db.execute(
                            text(
                                "INSERT INTO model_attempts "
                                "(id, task_id, step_id, chapter_index, operation, round, scene, "
                                " model, status, prompt_tokens, completion_tokens, total_tokens, "
                                " usage_estimated, error, started_at, finished_at, duration_ms) "
                                "VALUES (:id, :tid, :sid, :idx, 'chapter', 1, 'generation', "
                                "        'fake-model-a', 'running', 0, 0, 0, 0, NULL, :now, NULL, NULL)"
                            ),
                            {
                                "id": "att" + str(i) + "d" * 28,
                                "tid": task_id,
                                "sid": step_ids[i],
                                "idx": i + 1,
                                "now": now,
                            },
                        )
                await db.execute(
                    text("UPDATE courses SET status = 'generating' WHERE id = :id"),
                    {"id": course_id},
                )
                await db.commit()

        self.client.portal.call(_seed)
        return {
            "course_id": course_id,
            "task_id": task_id,
            "doc_ids": doc_ids,
            "step_ids": step_ids,
            "session_gen": session_gen,
            "workspace": workspace,
        }

    # 1) 无模型明确拒绝 + 主题建课/编辑大纲/异步多章生成/SSE 快照序号/用量
    def test_no_model_reject_topic_generate_sse_and_usage(self) -> None:
        # 无模型：主题建课明确拒绝，不创建课程/任务，不触发隧道或 relay.db
        rejected = self.client.post(
            "/api/courses",
            headers=self.ha,
            json={"topic": "星图协议", "chapter_count": 2},
        )
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(rejected.json()["code"], "MODEL_NOT_CONFIGURED")
        self.assertEqual(self.client.get("/api/courses", headers=self.ha).json(), [])

        manual = self.client.post(
            "/api/courses/manual",
            headers=self.ha,
            json={
                "title": "手工课",
                "chapters": [{"title": "章", "markdown": "# 章\n\n正文。"}],
            },
        )
        self.assertEqual(manual.status_code, 200, manual.text)
        manual_id = manual.json()["id"]
        gen_rejected = self.client.post(
            f"/api/courses/{manual_id}/generate", headers=self.ha, json={}
        )
        self.assertEqual(gen_rejected.status_code, 400, gen_rejected.text)
        self.assertEqual(gen_rejected.json()["code"], "MODEL_NOT_CONFIGURED")
        manual_doc = manual.json()["documents"][0]["document_id"]
        regen_rejected = self.client.post(
            f"/api/documents/{manual_doc}/regenerate", headers=self.ha, json={}
        )
        self.assertEqual(regen_rejected.status_code, 400, regen_rejected.text)
        self.assertEqual(regen_rejected.json()["code"], "MODEL_NOT_CONFIGURED")

        fake = FakeModel(outline_chapters=["第一章 基础", "第二章 进阶"])
        set_model_transport(fake.transport())
        self._configure(self.ha)

        # 无效 Base URL 写入被服务端 URL 校验拒绝
        bad_url = self.client.put(
            "/api/settings",
            headers=self.ha,
            json={"llm": {"base_url": "ftp://bad.example/v1"}},
        )
        self.assertEqual(bad_url.status_code, 400, bad_url.text)

        # 主题建课：同一请求 ID 幂等
        outline_headers = {**self.ha, "Idempotency-Key": "outline-key-1"}
        body = {"topic": "星图协议", "level": "入门", "chapter_count": 2}
        created = self.client.post("/api/courses", headers=outline_headers, json=body)
        self.assertEqual(created.status_code, 200, created.text)
        created_body = created.json()
        course = created_body["course"]
        self.assertEqual(course["status"], "draft")
        self.assertEqual(len(created_body["outline"]), 2)
        self.assertEqual(created_body["outline"][0]["index"], 1)
        course_id = course["id"]
        repeat = self.client.post("/api/courses", headers=outline_headers, json=body)
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()["course"]["id"], course_id)
        self.assertEqual(len(self.client.get("/api/courses", headers=self.ha).json()), 2)  # manual + 1
        conflict = self.client.post(
            "/api/courses", headers=outline_headers, json={**body, "topic": "另一主题"}
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(fake.call_count, 1)
        # 大纲任务与 attempt 用量持久化（tenant_secrets 为密文）
        outline_task = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(outline_task["task"]["kind"], "course_outline")
        self.assertEqual(outline_task["task"]["status"], "done")
        self.assertEqual(outline_task["usage"]["attempts"], 1)
        self.assertEqual(outline_task["usage"]["total_tokens"], 120)
        self.assertEqual(outline_task["usage"]["estimated_attempts"], 0)
        secrets = self.client.portal.call(
            _db_all, self.uid_a, "SELECT key, ciphertext FROM tenant_secrets"
        )
        self.assertEqual([s["key"] for s in secrets], ["llm.api_key"])
        self.assertTrue(secrets[0]["ciphertext"].startswith("v1:"))
        self.assertNotIn("sk-fake-a-12345678", json.dumps(secrets))

        # 编辑大纲：相同内容不重复递增版本，修改后版本递增
        edited_outline = [
            {"index": 1, "title": "第一章 基础", "points": ["基础要点一", "基础要点二"]},
            {"index": 2, "title": "第二章 进阶（改）", "points": ["进阶要点一"]},
        ]
        saved = self.client.put(
            f"/api/courses/{course_id}/outline",
            headers={**self.ha, "Idempotency-Key": "outline-edit-1"},
            json={"outline": edited_outline},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["outline"][1]["title"], "第二章 进阶（改）")
        saved_again = self.client.put(
            f"/api/courses/{course_id}/outline",
            headers=self.ha,
            json={"outline": edited_outline},
        )
        self.assertEqual(saved_again.status_code, 200, saved_again.text)
        course_row = self.client.portal.call(
            _db_one, self.uid_a, "SELECT outline_version FROM courses WHERE id = :id", {"id": course_id}
        )
        self.assertEqual(course_row["outline_version"], 2)

        # 异步生成：同一请求 ID 幂等，返回任务信息
        gen_headers = {**self.ha, "Idempotency-Key": "gen-key-1"}
        gen = self.client.post(f"/api/courses/{course_id}/generate", headers=gen_headers, json={})
        self.assertEqual(gen.status_code, 200, gen.text)
        gen_body = gen.json()
        self.assertEqual(gen_body["status"], "generating")
        task_id = gen_body["task"]["id"]
        self.assertEqual(gen_body["task"]["status"], "pending")
        self.assertEqual(len(gen_body["task"]["steps"]), 2)
        gen_repeat = self.client.post(
            f"/api/courses/{course_id}/generate", headers=gen_headers, json={}
        )
        self.assertEqual(gen_repeat.status_code, 200, gen_repeat.text)
        self.assertEqual(gen_repeat.json()["task"]["id"], task_id)
        self.assertEqual(
            len(
                self.client.portal.call(
                    _db_all,
                    self.uid_a,
                    "SELECT id FROM generation_tasks WHERE course_id = :cid AND kind = 'course_generate'",
                    {"cid": course_id},
                )
            ),
            1,
        )
        gen_conflict = self.client.post(
            f"/api/courses/{course_id}/generate",
            headers=gen_headers,
            json={"confirm_retry": True},
        )
        self.assertEqual(gen_conflict.status_code, 409, gen_conflict.text)

        self._wait_idle()
        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual(detail["status"], "ready")
        self.assertEqual(len(detail["documents"]), 2)
        self.assertEqual([d["status"] for d in detail["documents"]], ["done", "done"])
        self.assertEqual(detail["documents"][1]["title"], "第二章 进阶（改）")
        self.assertEqual(detail["documents"][0]["version"], 1)
        doc1, doc2 = detail["documents"][0]["document_id"], detail["documents"][1]["document_id"]
        content1 = self.client.get(f"/api/documents/{doc1}/content", headers=self.ha).json()
        self.assertIn("星图协议正文-第一章 基础", content1["markdown"])
        self.assertNotIn("<LEARNFLOW_META>", content1["markdown"])
        self.assertTrue(content1["blocks"])
        content2 = self.client.get(f"/api/documents/{doc2}/content", headers=self.ha).json()
        self.assertIn("星图协议正文-第二章 进阶（改）", content2["markdown"])
        self.assertEqual(content2["document"]["version"], 1)
        # 搜索命中新生成正文
        hits = self.client.get(
            "/api/search", params={"q": "星图协议正文"}, headers=self.ha
        ).json()["results"]
        self.assertEqual(len(hits), 2)
        # 任务、步骤、attempt 用量持久化
        task_info = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task_info["task"]["id"], task_id)
        self.assertEqual(task_info["task"]["status"], "done")
        self.assertEqual(task_info["task"]["input_version"], 2)
        self.assertEqual([s["status"] for s in task_info["steps"]], ["done", "done"])
        self.assertEqual(task_info["usage"]["attempts"], 2)
        self.assertEqual(task_info["usage"]["total_tokens"], 240)
        self.assertEqual(task_info["usage"]["estimated_attempts"], 0)
        self.assertEqual(len({a["id"] for a in task_info["attempts"]}), 2)
        self.assertEqual(fake.call_count, 3)  # outline + 2 chapters
        # 版本文件存在且无 staged/tmp 残留
        files_root = tenant_engine_pool.files_root_for(self.uid_a)
        for doc_id in (doc1, doc2):
            self.assertTrue((files_root / "courses" / course_id / doc_id / "v1.md").is_file())
        self.assertEqual(list(files_root.rglob("*.tmp")), [])
        self.assertEqual(list(files_root.rglob("staged/*.md")), [])

        # SSE：先快照（带已提交序号），终态随后给出且序号一致
        events = self._read_sse(f"/api/courses/{course_id}/progress", self.ha)
        self.assertGreaterEqual(len(events), 2)
        snapshot = events[0]
        self.assertEqual(snapshot["type"], "snapshot")
        self.assertEqual(snapshot["task_id"], task_id)
        self.assertEqual(snapshot["status"], "done")
        self.assertEqual(snapshot["seq"], task_info["task"]["last_seq"])
        self.assertEqual([d["status"] for d in snapshot["documents"]], ["done", "done"])
        self.assertEqual(events[-1]["type"], "course_done")
        self.assertEqual(events[-1]["seq"], snapshot["seq"])
        self.assertEqual(events[-1]["status"], "ready")

        # 能力接口反映已配置模型；无节点/无隧道/无 relay.db
        caps = self.client.get("/api/capabilities", headers=self.ha).json()
        self.assertEqual(caps["features"]["course_generate"], "ready")
        caps_b = self.client.get("/api/capabilities", headers=self.hb).json()
        self.assertEqual(caps_b["features"]["course_generate"], "needs_model")
        self.assertEqual(self._tunnel_calls, [])
        self.assertEqual(self._relay_dbs(), [])

    # 2) staged 恢复：补提交不重复调用模型；孤立暂存文件清理；pending 继续调度
    def test_staged_recovery_commits_without_model_call_and_cleans_orphans(self) -> None:
        fake = FakeModel(outline_chapters=["第一章 基础", "第二章 进阶"])
        set_model_transport(fake.transport())
        self._configure(self.ha)
        seeded = self._seed_task_states(
            uid=self.uid_a,
            headers=self.ha,
            outline_chapters=["第一章 基础", "第二章 进阶"],
            step_states=["staged", "pending"],
            staged_bodies={
                0: "# 第一章 基础\n\n暂存正文已通过校验。\n\n<LEARNFLOW_META>\n{\"summary\":\"暂存摘要\"}\n</LEARNFLOW_META>"
            },
        )
        workspace = seeded["workspace"]
        course_id = seeded["course_id"]
        task_id = seeded["task_id"]
        doc0 = seeded["doc_ids"][0]
        # 孤立暂存文件 + 残留 tmp 文件
        orphan = workspace.resolve_file(f"courses/{course_id}/{doc0}/staged/orphan.md")
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_text("orphan", encoding="utf-8")
        tmp_file = workspace.resolve_file(f"courses/{course_id}/{doc0}/v1.md.tmp")
        tmp_file.write_text("tmp", encoding="utf-8")
        outline_calls_before = len(fake.requests)
        # 恢复：staged 直接补提交；pending 交给调度器
        pending = self.client.portal.call(
            recover_tenant_tasks, self.uid_a, seeded["session_gen"]
        )
        self.assertIn(task_id, pending)
        self.assertEqual(len(fake.requests), outline_calls_before)  # 不重复调用模型
        content0 = self.client.get(f"/api/documents/{doc0}/content", headers=self.ha).json()
        self.assertIn("暂存正文已通过校验", content0["markdown"])
        self.assertEqual(content0["document"]["version"], 1)
        self.assertEqual(content0["document"]["status"], "done")
        self.assertFalse(orphan.exists())
        self.assertFalse(tmp_file.exists())
        step0 = self.client.portal.call(
            _db_one, self.uid_a, "SELECT status, output_file_path FROM task_steps WHERE id = :id", {"id": seeded["step_ids"][0]}
        )
        self.assertEqual(step0["status"], "done")
        self.assertIsNone(step0["output_file_path"])
        # 调度剩余 pending 章节，只调用一次模型
        self.client.portal.call(
            generation_scheduler.schedule, self.uid_a, task_id, seeded["session_gen"]
        )
        self._wait_idle()
        self.assertEqual(len(fake.requests), outline_calls_before + 1)
        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual([d["status"] for d in detail["documents"]], ["done", "done"])
        self.assertEqual(detail["documents"][0]["version"], 1)  # 补提交不产生重复版本
        task_info = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task_info["task"]["status"], "done")
        self.assertEqual(task_info["usage"]["attempts"], 1)  # 只有第二章真实调用
        events = self.client.portal.call(
            _db_all,
            self.uid_a,
            "SELECT seq, event_type FROM task_events WHERE task_id = :tid ORDER BY seq",
            {"tid": task_id},
        )
        self.assertEqual([e["seq"] for e in events], [1, 2, 3, 4])
        self.assertEqual(
            [e["event_type"] for e in events],
            ["chapter_done", "chapter_start", "chapter_done", "course_done"],
        )

    # 3) running -> interrupted 明示确认，禁止后台盲重试；确认后同一步骤重试并保留旧 attempt
    def test_running_recovery_interrupted_requires_confirmation_then_retry(self) -> None:
        fake = FakeModel(outline_chapters=["第一章 基础", "第二章 进阶"])
        set_model_transport(fake.transport())
        self._configure(self.ha)
        seeded = self._seed_task_states(
            uid=self.uid_a,
            headers=self.ha,
            outline_chapters=["第一章 基础", "第二章 进阶"],
            step_states=["running", "pending"],
        )
        calls_before = len(fake.requests)
        pending = self.client.portal.call(
            recover_tenant_tasks, self.uid_a, seeded["session_gen"]
        )
        self.assertEqual(pending, [])
        self.assertEqual(len(fake.requests), calls_before)  # 不自动重试
        course_id = seeded["course_id"]
        doc0, doc1 = seeded["doc_ids"]
        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual(detail["status"], "ready")
        self.assertEqual(detail["documents"][0]["status"], "failed")
        self.assertIn("结果未知", detail["documents"][0]["error"])
        task_info = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task_info["task"]["status"], "interrupted")
        self.assertEqual(task_info["steps"][0]["status"], "interrupted")
        self.assertEqual(task_info["attempts"][0]["status"], "interrupted")
        events = self.client.portal.call(
            _db_all,
            self.uid_a,
            "SELECT seq, event_type, payload_json FROM task_events WHERE task_id = :tid",
            {"tid": seeded["task_id"]},
        )
        self.assertEqual(events[0]["event_type"], "task_interrupted")
        self.assertIn("额外费用", events[0]["payload_json"])

        # SSE 快照直接呈现 interrupted 终态与序号
        sse = self._read_sse(f"/api/courses/{course_id}/progress", self.ha)
        self.assertEqual(sse[0]["type"], "snapshot")
        self.assertEqual(sse[0]["status"], "interrupted")
        self.assertEqual(sse[-1]["type"], "task_interrupted")
        self.assertEqual(sse[-1]["seq"], sse[0]["seq"])

        # 未确认重试 -> 409 CONFIRM_RETRY_REQUIRED，模型调用数不变
        refused = self.client.post(
            f"/api/courses/{course_id}/generate", headers=self.ha, json={}
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["code"], "CONFIRM_RETRY_REQUIRED")
        self.assertEqual(len(fake.requests), calls_before)
        # 单章重试同样必须确认
        refused_doc = self.client.post(
            f"/api/documents/{doc0}/regenerate", headers=self.ha, json={}
        )
        self.assertEqual(refused_doc.status_code, 409, refused_doc.text)
        self.assertEqual(refused_doc.json()["code"], "CONFIRM_RETRY_REQUIRED")

        # 明示确认后重试同一步骤（同一 task/step/round），旧 attempt 保留
        confirmed = self.client.post(
            f"/api/courses/{course_id}/generate",
            headers=self.ha,
            json={"confirm_retry": True},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["task"]["id"], seeded["task_id"])
        self._wait_idle()
        self.assertEqual(len(fake.requests), calls_before + 2)  # 两章各一次
        detail2 = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual(detail2["status"], "ready")
        self.assertEqual([d["status"] for d in detail2["documents"]], ["done", "done"])
        task2 = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task2["task"]["status"], "done")
        self.assertEqual(task2["steps"][0]["id"], seeded["step_ids"][0])
        self.assertEqual(task2["steps"][0]["round"], 1)
        self.assertEqual(task2["steps"][0]["attempt_count"], 2)
        statuses = [a["status"] for a in task2["attempts"]]
        self.assertEqual(statuses.count("interrupted"), 1)
        self.assertEqual(statuses.count("ok"), 2)
        self.assertEqual(len(task2["attempts"]), 3)
        self.assertGreater(task2["usage"]["total_tokens"], 0)
        self.assertEqual(self._relay_dbs(), [])

    # 4) 章节失败确认重试 + 失败 attempt 用量保留 + 主动重新生成独立记录
    def test_all_failed_then_retry_only_selected_chapter(self):
        fake = FakeModel(outline_chapters=["甲章", "乙章"], fail_once_titles={"甲章", "乙章"})
        set_model_transport(fake.transport())
        self._configure(self.ha)
        created = self.client.post("/api/courses", headers=self.ha, json={"topic": "测试", "chapter_count": 2}).json()
        url = "/api/courses/" + created["course"]["id"]
        self.client.post(url + "/generate", headers=self.ha, json={})
        self._wait_idle()
        detail = self.client.get(url, headers=self.ha).json()
        self.assertEqual(detail["status"], "failed")
        before = len(fake.requests)
        doc = detail["documents"][0]["document_id"]
        retry = self.client.post(f"/api/documents/{doc}/regenerate", headers=self.ha, json={"confirm_retry": True})
        self.assertEqual(retry.status_code, 200, retry.text)
        self._wait_idle()
        self.assertEqual(len(fake.requests) - before, 1)
        docs = self.client.get(url, headers=self.ha).json()["documents"]
        self.assertEqual([d["status"] for d in docs], ["done", "failed"])

    def test_chapter_failure_confirm_retry_and_user_regenerate(self) -> None:
        fake = FakeModel(
            outline_chapters=["正常章", "失败章"], fail_once_titles={"失败章"}
        )
        set_model_transport(fake.transport())
        self._configure(self.ha)
        created = self.client.post(
            "/api/courses",
            headers=self.ha,
            json={"topic": "失败测试", "chapter_count": 2},
        ).json()
        course_id = created["course"]["id"]
        gen = self.client.post(
            f"/api/courses/{course_id}/generate", headers=self.ha, json={}
        )
        self.assertEqual(gen.status_code, 200, gen.text)
        self._wait_idle()
        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual(detail["status"], "ready")
        self.assertEqual([d["status"] for d in detail["documents"]], ["done", "failed"])
        doc_ok = detail["documents"][0]["document_id"]
        doc_fail = detail["documents"][1]["document_id"]
        self.assertIn("LLM 服务返回错误", detail["documents"][1]["error"])
        task1 = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task1["task"]["status"], "failed")
        self.assertEqual([s["status"] for s in task1["steps"]], ["done", "failed"])
        self.assertEqual(task1["usage"]["attempts"], 2)
        failed_attempt = next(a for a in task1["attempts"] if a["status"] == "failed")
        self.assertTrue(failed_attempt["usage_estimated"])
        self.assertNotIn("fake upstream failure", str(failed_attempt))
        self.assertGreater(failed_attempt["prompt_tokens"], 0)
        self.assertGreater(task1["usage"]["total_tokens"], 0)

        calls_before = len(fake.requests)
        # 未确认重试失败章节 -> 409，且不调用模型
        refused = self.client.post(
            f"/api/documents/{doc_fail}/regenerate", headers=self.ha, json={}
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["code"], "CONFIRM_RETRY_REQUIRED")
        self.assertEqual(len(fake.requests), calls_before)
        # 确认重试同一步骤
        retried = self.client.post(
            f"/api/documents/{doc_fail}/regenerate",
            headers=self.ha,
            json={"confirm_retry": True},
        )
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["task_id"], task1["task"]["id"])
        self._wait_idle()
        self.assertEqual(len(fake.requests), calls_before + 1)
        detail2 = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual([d["status"] for d in detail2["documents"]], ["done", "done"])
        content_fail = self.client.get(f"/api/documents/{doc_fail}/content", headers=self.ha).json()
        self.assertIn("星图协议正文-失败章", content_fail["markdown"])
        self.assertEqual(content_fail["document"]["version"], 1)
        task2 = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task2["task"]["status"], "done")
        self.assertEqual(task2["steps"][1]["status"], "done")
        self.assertEqual(task2["steps"][1]["attempt_count"], 2)
        statuses = [a["status"] for a in task2["attempts"]]
        self.assertEqual(statuses.count("failed"), 1)
        self.assertEqual(statuses.count("ok"), 2)
        self.assertEqual(len(task2["attempts"]), 3)

        # 用户主动重新生成已完成章节：新任务/新轮次，保留旧版本
        regen = self.client.post(
            f"/api/documents/{doc_ok}/regenerate",
            headers=self.ha,
            json={"instruction": "请补充更多例子"},
        )
        self.assertEqual(regen.status_code, 200, regen.text)
        new_task_id = regen.json()["task_id"]
        self.assertNotEqual(new_task_id, task1["task"]["id"])
        self._wait_idle()
        self.assertTrue(
            any("请补充更多例子" in json.dumps(r["payload"], ensure_ascii=False) for r in fake.requests)
        )
        content_v2 = self.client.get(f"/api/documents/{doc_ok}/content", headers=self.ha).json()
        self.assertEqual(content_v2["document"]["version"], 2)
        files_root = tenant_engine_pool.files_root_for(self.uid_a)
        self.assertTrue((files_root / "courses" / course_id / doc_ok / "v1.md").is_file())
        self.assertTrue((files_root / "courses" / course_id / doc_ok / "v2.md").is_file())
        task3 = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task3["task"]["kind"], "chapter_regenerate")
        self.assertEqual(task3["task"]["id"], new_task_id)
        self.assertEqual(task3["steps"][0]["operation"], "regenerate")
        self.assertEqual(task3["steps"][0]["round"], 2)
        self.assertEqual(task3["usage"]["attempts"], 1)

    # 4.5) 已提交但响应丢失：恢复直接返回已有版本，不重复调用模型
    def test_committed_step_recovery_returns_existing_version_without_model_call(self) -> None:
        fake = FakeModel(outline_chapters=["第一章 基础", "第二章 进阶"])
        set_model_transport(fake.transport())
        self._configure(self.ha)
        created = self.client.post(
            "/api/courses", headers=self.ha, json={"topic": "星图协议", "chapter_count": 2}
        ).json()
        course_id = created["course"]["id"]
        self.client.post(f"/api/courses/{course_id}/generate", headers=self.ha, json={})
        self._wait_idle()
        task_info = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        task_id = task_info["task"]["id"]
        calls_before = len(fake.requests)
        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        doc0 = detail["documents"][0]["document_id"]

        async def _simulate_crash_after_commit():
            async with tenant_engine_pool.session(self.uid_a) as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                await db.execute(
                    text(
                        "UPDATE generation_tasks SET status = 'running', finished_at = NULL, "
                        "error = NULL WHERE id = :id"
                    ),
                    {"id": task_id},
                )
                await db.commit()

        self.client.portal.call(_simulate_crash_after_commit)
        pending = self.client.portal.call(recover_tenant_tasks, self.uid_a, None)
        self.assertEqual(pending, [])
        self.assertEqual(len(fake.requests), calls_before)  # 不重复调用模型
        detail2 = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual([d["version"] for d in detail2["documents"]], [1, 1])
        self.assertEqual([d["status"] for d in detail2["documents"]], ["done", "done"])
        task2 = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(task2["task"]["status"], "done")
        files_root = tenant_engine_pool.files_root_for(self.uid_a)
        version_files = sorted(
            p.name for p in (files_root / "courses" / course_id / doc0).glob("v*.md")
        )
        self.assertEqual(version_files, ["v1.md"])

    # 4.6) 活跃生成期间 SSE 实时序号：先快照后只消费更高序号
    def test_live_progress_sse_sequence_monotonic(self) -> None:
        fake = FakeModel(
            outline_chapters=["第一章 基础", "第二章 进阶"], chapter_delay=0.25
        )
        set_model_transport(fake.transport())
        self._configure(self.ha)
        created = self.client.post(
            "/api/courses", headers=self.ha, json={"topic": "星图协议", "chapter_count": 2}
        ).json()
        course_id = created["course"]["id"]
        gen = self.client.post(
            f"/api/courses/{course_id}/generate", headers=self.ha, json={}
        )
        self.assertEqual(gen.status_code, 200, gen.text)
        events = self._read_sse(f"/api/courses/{course_id}/progress", self.ha)
        self._wait_idle()
        self.assertGreaterEqual(len(events), 3)
        snapshot = events[0]
        self.assertEqual(snapshot["type"], "snapshot")
        last_seq = int(snapshot["seq"])
        seen_types: list[str] = []
        for evt in events[1:]:
            seq = int(evt.get("seq") or 0)
            if evt.get("type") in ("course_done", "task_interrupted", "task_cancelled"):
                self.assertGreaterEqual(seq, last_seq)
            else:
                self.assertGreater(seq, last_seq)
            last_seq = max(last_seq, seq)
            seen_types.append(evt.get("type"))
        self.assertIn("course_done", seen_types)
        self.assertIn("chapter_done", seen_types)
        task_info = self.client.get(f"/api/courses/{course_id}/task", headers=self.ha).json()
        self.assertEqual(last_seq, task_info["task"]["last_seq"])
        self.assertEqual(task_info["task"]["status"], "done")

    # 4.65) SSE 订阅队列溢出：丢弃积压并要求重新查持久化快照
    def test_event_bus_overflow_signals_resync(self) -> None:
        from server.generation_store import TaskEventBus

        async def _check():
            bus = TaskEventBus(max_queue=2)
            queue = bus.subscribe("u1", "t1")
            for seq in range(1, 6):
                bus.publish("u1", "t1", {"type": "chapter_start", "seq": seq})
            items = []
            while not queue.empty():
                items.append(queue.get_nowait())
            self.assertTrue(any(i.get("type") == "resync" for i in items))
            bus.unsubscribe("u1", "t1", queue)
            bus.publish("u1", "t1", {"type": "chapter_done", "seq": 6})

        self.client.portal.call(_check)

    # 4.7) 启动恢复：发现已启用租户并调度 pending；无库用户不建目录
    def test_startup_recovers_enabled_tenants_only(self) -> None:
        fake = FakeModel(outline_chapters=["第一章 基础", "第二章 进阶"])
        set_model_transport(fake.transport())
        self._configure(self.ha)
        seeded = self._seed_task_states(
            uid=self.uid_a,
            headers=self.ha,
            outline_chapters=["第一章 基础", "第二章 进阶"],
            step_states=["pending", "pending"],
        )
        # B 无租户库：启动发现不得为其创建目录/数据库
        self.assertFalse(tenant_engine_pool.tenant_dir(self.uid_b).exists())
        self.client.portal.call(generation_scheduler.startup)
        self._wait_idle()
        self.assertFalse(tenant_engine_pool.tenant_dir(self.uid_b).exists())
        detail = self.client.get(
            f"/api/courses/{seeded['course_id']}", headers=self.ha
        ).json()
        self.assertEqual(detail["status"], "ready")
        self.assertEqual([d["status"] for d in detail["documents"]], ["done", "done"])
        task_info = self.client.get(
            f"/api/courses/{seeded['course_id']}/task", headers=self.ha
        ).json()
        self.assertEqual(task_info["task"]["status"], "done")
        self.assertEqual(task_info["usage"]["attempts"], 2)
        # 禁用账号：启动恢复跳过，不调度其任务
        admin_db.update_api_user(self.uid_a, enabled=False)
        self.client.portal.call(generation_scheduler.startup)
        self.assertEqual(
            self.client.portal.call(recover_tenant_tasks, self.uid_a, None), []
        )

    # 5) 租户隔离 + 禁用取消 + 删号排空（无迟到写入/目录不复活）
    def test_isolation_disable_cancel_and_delete_drain(self) -> None:
        fake = FakeModel(outline_chapters=["第一章 基础", "第二章 进阶"])
        set_model_transport(fake.transport())
        self._configure(self.ha, base_url="http://fake.local/v1/a", model="fake-model-a", api_key="sk-fake-a-12345678")
        self._configure(self.hb, base_url="http://fake.local/v1/b", model="fake-model-b", api_key="sk-fake-b-87654321")

        created_a = self.client.post(
            "/api/courses", headers=self.ha, json={"topic": "A主题", "chapter_count": 2}
        ).json()
        created_b = self.client.post(
            "/api/courses", headers=self.hb, json={"topic": "B主题", "chapter_count": 2}
        ).json()
        cid_a = created_a["course"]["id"]
        cid_b = created_b["course"]["id"]
        self.assertNotEqual(cid_a, cid_b)
        self.client.post(f"/api/courses/{cid_a}/generate", headers=self.ha, json={})
        self.client.post(f"/api/courses/{cid_b}/generate", headers=self.hb, json={})
        self._wait_idle()

        # 数据、任务、用量、文件按租户隔离
        self.assertEqual(self.client.get(f"/api/courses/{cid_a}", headers=self.hb).status_code, 404)
        self.assertEqual(self.client.get(f"/api/courses/{cid_a}/progress", headers=self.hb).status_code, 404)
        doc_a = self.client.get(f"/api/courses/{cid_a}", headers=self.ha).json()["documents"][0]["document_id"]
        doc_b = self.client.get(f"/api/courses/{cid_b}", headers=self.hb).json()["documents"][0]["document_id"]
        self.assertEqual(self.client.post(f"/api/documents/{doc_a}/regenerate", headers=self.hb, json={}).status_code, 404)
        self.assertIn(
            "星图协议正文",
            self.client.get(f"/api/documents/{doc_a}/content", headers=self.ha).json()["markdown"],
        )
        self.assertIn(
            "B用户正文",
            self.client.get(f"/api/documents/{doc_b}/content", headers=self.hb).json()["markdown"],
        )
        attempts_a = self.client.portal.call(_db_all, self.uid_a, "SELECT model FROM model_attempts")
        attempts_b = self.client.portal.call(_db_all, self.uid_b, "SELECT model FROM model_attempts")
        self.assertTrue(attempts_a and all(r["model"] == "fake-model-a" for r in attempts_a))
        self.assertTrue(attempts_b and all(r["model"] == "fake-model-b" for r in attempts_b))
        self.assertEqual(len(self.client.get("/api/courses", headers=self.ha).json()), 1)
        self.assertEqual(len(self.client.get("/api/courses", headers=self.hb).json()), 1)
        self.assertEqual(self._relay_dbs(), [])

        # 禁用 A：取消活动任务并标记 cancelled，旧凭据失效
        blocking = FakeModel(outline_chapters=["阻塞章一", "阻塞章二"], block=True)
        set_model_transport(blocking.transport())
        created_c = self.client.post(
            "/api/courses", headers=self.ha, json={"topic": "阻塞课", "chapter_count": 2}
        ).json()
        cid_block = created_c["course"]["id"]
        # 大纲调用也会 block，先换回非阻塞仅章节阻塞：用独立阻塞控制
        self.assertNotEqual(created_c["course"]["status"], "generating")
        # 新建阻塞生成：为 A 直接 seed 一个 pending 任务再调度，避免大纲阻塞
        seeded = self._seed_task_states(
            uid=self.uid_a,
            headers=self.ha,
            outline_chapters=["阻塞章一", "阻塞章二"],
            step_states=["pending", "pending"],
        )
        self.client.portal.call(
            generation_scheduler.schedule, self.uid_a, seeded["task_id"], seeded["session_gen"]
        )
        # 等待 attempt 进入 running（模型阻塞中）
        deadline = time.time() + 5.0
        running_attempt = None
        while time.time() < deadline:
            rows = self.client.portal.call(
                _db_all,
                self.uid_a,
                "SELECT status FROM model_attempts WHERE task_id = :tid",
                {"tid": seeded["task_id"]},
            )
            if any(r["status"] == "running" for r in rows):
                running_attempt = rows
                break
            time.sleep(0.05)
        self.assertIsNotNone(running_attempt, "假模型调用未进入 running")
        started = time.time()
        self.client.portal.call(
            generation_scheduler.cancel_user_tasks, self.uid_a, "account disabled"
        )
        self.assertLess(time.time() - started, 4.0)
        task_cancelled = self.client.portal.call(
            _db_one, self.uid_a, "SELECT status, error FROM generation_tasks WHERE id = :id", {"id": seeded["task_id"]}
        )
        self.assertEqual(task_cancelled["status"], "cancelled")
        steps_cancelled = self.client.portal.call(
            _db_all, self.uid_a, "SELECT status FROM task_steps WHERE task_id = :tid", {"tid": seeded["task_id"]}
        )
        self.assertTrue(all(s["status"] == "cancelled" for s in steps_cancelled))
        admin_db.update_api_user(self.uid_a, enabled=False)
        self.assertEqual(
            self.client.get("/api/courses", headers=self.ha).status_code, 401
        )

        # 删除 A：排空并删目录；B 完全不受影响
        admin_db.mark_api_user_deleting(self.uid_a)
        self.client.portal.call(generation_scheduler.drain_user, self.uid_a)
        self.client.portal.call(tenant_engine_pool.close_tenant, self.uid_a)
        delete_tenant_storage(self.uid_a)
        admin_db.delete_api_user(self.uid_a)
        self.assertFalse(tenant_engine_pool.tenant_dir(self.uid_a).exists())
        self.assertEqual(
            self.client.portal.call(recover_tenant_tasks, self.uid_a, None), []
        )
        self.assertFalse(tenant_engine_pool.tenant_dir(self.uid_a).exists())
        # B 的课程、任务、用量仍在
        self.assertEqual(self.client.get(f"/api/courses/{cid_b}", headers=self.hb).status_code, 200)
        task_b = self.client.get(f"/api/courses/{cid_b}/task", headers=self.hb).json()
        self.assertEqual(task_b["task"]["status"], "done")
        self.assertEqual(task_b["usage"]["attempts"], 2)

        # 删除运行中的 B：先 mark deleting，再排空，确认不复活目录
        set_model_transport(blocking.transport())
        seeded_b = self._seed_task_states(
            uid=self.uid_b,
            headers=self.hb,
            outline_chapters=["阻塞章一", "阻塞章二"],
            step_states=["pending", "pending"],
        )
        self.client.portal.call(
            generation_scheduler.schedule, self.uid_b, seeded_b["task_id"], seeded_b["session_gen"]
        )
        deadline = time.time() + 5.0
        while time.time() < deadline:
            rows = self.client.portal.call(
                _db_all,
                self.uid_b,
                "SELECT status FROM model_attempts WHERE task_id = :tid",
                {"tid": seeded_b["task_id"]},
            )
            if any(r["status"] == "running" for r in rows):
                break
            time.sleep(0.05)
        admin_db.mark_api_user_deleting(self.uid_b)
        self.client.portal.call(generation_scheduler.drain_user, self.uid_b)
        self.client.portal.call(tenant_engine_pool.close_tenant, self.uid_b)
        delete_tenant_storage(self.uid_b)
        admin_db.delete_api_user(self.uid_b)
        self.assertFalse(tenant_engine_pool.tenant_dir(self.uid_b).exists())
        time.sleep(0.1)
        self.assertFalse(tenant_engine_pool.tenant_dir(self.uid_b).exists())
        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
