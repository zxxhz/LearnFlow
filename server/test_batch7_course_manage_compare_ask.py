"""定向验收：Web 普通课程重命名/删除、章节高亮对比与整课问答云端路由。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from sqlalchemy import text
from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.generation_runner import generation_scheduler, run_task
from server.main import app
from server.model_client import set_model_transport
from server.tenant_db import tenant_engine_pool
from server.tunnel import tunnel_manager


def _parse_sse(lines) -> list[dict]:
    events: list[dict] = []
    for line in lines:
        s = str(line)
        if not s.startswith("data:"):
            continue
        data = s[5:].strip()
        if not data:
            continue
        try:
            events.append(json.loads(data))
        except Exception:  # noqa: BLE001
            pass
    return events


async def _db_all(uid: str, sql: str, params: dict | None = None) -> list[dict]:
    async with tenant_engine_pool.session(uid) as db:
        rows = (await db.execute(text(sql), params or {})).mappings().all()
    return [dict(r) for r in rows]


class FakeCloudModel:
    def __init__(self, *, block_chapter: bool = False) -> None:
        self.requests: list[dict] = []
        self.block_chapter = block_chapter
        self.stream_text = "云端模型回答：星图协议是课程核心。"

    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        messages = payload.get("messages") or []
        prompt = "\n".join(str(m.get("content") or "") for m in messages)
        self.requests.append({"payload": payload, "prompt": prompt})
        if payload.get("stream"):
            text = self.stream_text
            half = max(1, len(text) // 2)
            chunks = [
                {"choices": [{"delta": {"content": text[:half]}}]},
                {"choices": [{"delta": {"content": text[half:]}}]},
                {
                    "choices": [],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 12},
                },
            ]
            body = "".join(
                f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks
            ) + "data: [DONE]\n\n"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=body.encode("utf-8"),
            )
        if "课程设计师" in prompt:
            content = json.dumps(
                {
                    "title": "模型高亮测试课",
                    "chapters": [{"title": "第一章 模型重点", "points": ["重点一"]}],
                },
                ensure_ascii=False,
            )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 10},
                },
            )
        if self.block_chapter:
            await asyncio.sleep(5.0)
        body = (
            "# 第一章 模型重点\n\n"
            "模型提炼的核心重点句必须掌握。其他补充说明。\n\n"
            "<LEARNFLOW_META>\n"
            + json.dumps(
                {
                    "summary": "模型章节摘要",
                    "knowledge_points": [],
                    "highlights": [
                        {
                            "exact": "模型提炼的核心重点句必须掌握",
                            "note": "模型要点",
                            "color": "yellow",
                        }
                    ],
                },
                ensure_ascii=False,
            )
            + "\n</LEARNFLOW_META>"
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": body}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class CourseManageCompareAskTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="课程管理A")
        self.user_b, self.key_b = self.env.create_user(name="课程管理B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}
        self.fake = FakeCloudModel()
        set_model_transport(self.fake.transport())

        async def _fail(*_args, **_kwargs):
            raise AssertionError("新云端课程功能不得调用旧隧道")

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

    def _configure(self, headers: dict[str, str]) -> None:
        resp = self.client.put(
            "/api/settings",
            headers=headers,
            json={
                "llm": {
                    "base_url": "http://fake.local/v1",
                    "model": "fake-model",
                    "api_key": "sk-fake-12345678",
                }
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _wait_idle(self) -> None:
        self.client.portal.call(generation_scheduler.wait_idle, 15.0)

    def _db_all(self, uid: str, sql: str, params: dict | None = None) -> list[dict]:
        return self.client.portal.call(_db_all, uid, sql, params)

    def _create_manual(self, headers: dict[str, str], title: str = "星图入门") -> dict:
        resp = self.client.post(
            "/api/courses/manual",
            headers=headers,
            json={
                "title": title,
                "chapters": [
                    {
                        "title": "第一章 基础",
                        "markdown": "# 第一章 基础\n\n**核心概念必须牢牢掌握**，这是基础。\n\n注意：千万不要忽略边界条件，切记先检查输入。\n",
                    },
                    {
                        "title": "第二章 进阶",
                        "markdown": "# 第二章 进阶\n\n星图协议是核心关键词。\n",
                    },
                ],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    # 1) 重命名 / 设置更新 + 跨账号隔离
    def test_rename_course_and_isolation(self) -> None:
        created = self._create_manual(self.ha)
        cid = created["id"]
        old_updated = created["updated_at"]
        renamed = self.client.patch(
            f"/api/courses/{cid}",
            headers=self.ha,
            json={"title": "  新课程名  ", "auto_create_cards": False},
        )
        self.assertEqual(renamed.status_code, 200, renamed.text)
        data = renamed.json()
        self.assertEqual(data["title"], "新课程名")
        self.assertEqual(data["course_settings"], {"auto_create_cards": False})
        self.assertNotEqual(data["updated_at"], old_updated)
        listed = self.client.get("/api/courses", headers=self.ha).json()
        self.assertEqual(listed[0]["title"], "新课程名")
        # 空白标题拒绝；跨账号 404 且不改动
        self.assertEqual(
            self.client.patch(f"/api/courses/{cid}", headers=self.ha, json={"title": "  "}).status_code,
            422,
        )
        self.assertEqual(
            self.client.patch(f"/api/courses/{cid}", headers=self.hb, json={"title": "越权"}).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/courses/{cid}", headers=self.ha).json()["title"],
            "新课程名",
        )

    # 2) 删除：关联清理、外链解绑、同步墓碑、目录清理、跨账号隔离
    def test_delete_course_cleans_relations_and_writes_tombstones(self) -> None:
        created = self._create_manual(self.ha)
        other = self._create_manual(self.hb, title="B的课程")
        cid = created["id"]
        doc_ids = [d["document_id"] for d in created["documents"]]
        doc0 = doc_ids[0]
        content = self.client.get(f"/api/documents/{doc0}/content", headers=self.ha).json()
        section_id = content["blocks"][1]["id"]
        ann = self.client.post(
            f"/api/documents/{doc0}/annotations",
            headers=self.ha,
            json={
                "section_id": section_id,
                "exact": "核心概念必须牢牢掌握",
                "start_offset": 0,
                "end_offset": 10,
            },
        )
        self.assertEqual(ann.status_code, 200, ann.text)
        ann_id = ann.json()["annotation"]["id"]
        sess = self.client.post(
            "/api/assistant/session",
            headers=self.ha,
            json={"context_type": "document", "context_id": doc0},
        )
        self.assertEqual(sess.status_code, 200, sess.text)
        doc_conv_id = sess.json()["conversation_id"]
        ann_conv_id = ann.json()["conversation_id"]

        async def _seed():
            async with tenant_engine_pool.session(self.uid_a) as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                now = "2027-01-01T00:00:00+00:00"
                for conv in (ann_conv_id, doc_conv_id):
                    await db.execute(
                        text(
                            "INSERT INTO messages (id, conversation_id, role, content, meta, created_at) "
                            "VALUES (:id, :cid, 'user', 'hi', '{}', :now)"
                        ),
                        {"id": "m" + conv[:12], "cid": conv, "now": now},
                    )
                await db.execute(
                    text(
                        "INSERT INTO knowledge_points (id, document_id, title, summary, section_ids, tags, created_at) "
                        "VALUES ('kp1', :did, '知识点', '', '[]', '[]', :now)"
                    ),
                    {"did": doc0, "now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO quizzes (id, document_id, course_id, kp_ids, title, created_at) "
                        "VALUES ('quiz1', :did, :cid, '[\"kp1\"]', '小测', :now)"
                    ),
                    {"did": doc0, "cid": cid, "now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO exercises (id, knowledge_point_id, document_id, kind, title, task_md, language, created_at) "
                        "VALUES ('ex1', 'kp1', :did, 'code', '题', '做', 'python', :now)"
                    ),
                    {"did": doc0, "now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO exercise_attempts (id, exercise_id, content, status, created_at, updated_at) "
                        "VALUES ('att1', 'ex1', '', 'graded', :now, :now)"
                    ),
                    {"now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO revisit_plans (id, exercise_id, document_id, knowledge_point_id, created_at, updated_at) "
                        "VALUES ('plan1', 'ex1', :did, 'kp1', :now, :now)"
                    ),
                    {"did": doc0, "now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO revisit_events (id, plan_id, exercise_id, created_at) "
                        "VALUES ('rev1', 'plan1', 'ex1', :now)"
                    ),
                    {"now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO mind_maps (id, title, topic, root, settings, source, course_id, version, created_at, updated_at) "
                        "VALUES ('mm1', '导图', '', '{}', '{}', 'course', :cid, 1, :now, :now)"
                    ),
                    {"cid": cid, "now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO bank_courses (id, name, description, linked_course_id, sort_order, created_at, updated_at) "
                        "VALUES ('bc1', '题库课程', '', :cid, 0, :now, :now)"
                    ),
                    {"cid": cid, "now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO question_banks (id, name, source_file, question_count, ai_prompt, bank_course_id, chapter_order, sort_order, document_id, created_at, updated_at) "
                        "VALUES ('qb1', '题库', '', 1, '', 'bc1', 0, 0, :did, :now, :now)"
                    ),
                    {"did": doc0, "now": now},
                )
                await db.execute(
                    text(
                        "INSERT INTO bank_questions (id, bank_id, seq, qtype, title, options, answer, answer_raw, difficulty, explanation, ai_explanation, images, knowledge_point_id, is_favorite, is_key, is_slain, created_at, updated_at) "
                        "VALUES ('bq1', 'qb1', 1, 'single', '题', '[]', 'A', '', '', '', '', '[]', 'kp1', 0, 0, 0, :now, :now)"
                    ),
                    {"now": now},
                )
                await db.commit()

        self.client.portal.call(_seed)

        # 跨账号删除拒绝
        forbidden = self.client.delete(f"/api/courses/{cid}", headers=self.hb)
        self.assertEqual(forbidden.status_code, 404, forbidden.text)
        self.assertEqual(self.client.get(f"/api/courses/{cid}", headers=self.ha).status_code, 200)

        deleted = self.client.delete(f"/api/courses/{cid}", headers=self.ha)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {"ok": True})
        self.assertEqual(self.client.get(f"/api/courses/{cid}", headers=self.ha).status_code, 404)
        self.assertEqual(self.client.get(f"/api/courses/{cid}", headers=self.hb).status_code, 404)
        self.assertEqual(self.client.get(f"/api/documents/{doc0}/content", headers=self.ha).status_code, 404)
        self.assertEqual(self.client.get("/api/courses", headers=self.ha).json(), [])
        hits = self.client.get("/api/search", headers=self.ha, params={"q": "星图协议"}).json()["results"]
        self.assertEqual(hits, [])
        # 另一账号不受影响
        self.assertEqual(self.client.get(f"/api/courses/{other['id']}", headers=self.hb).status_code, 200)
        # 文件目录清理
        files_root = tenant_engine_pool.files_root_for(self.uid_a)
        self.assertFalse((files_root / "courses" / cid).exists())

        for table in (
            "documents",
            "document_versions",
            "sections",
            "annotations",
            "knowledge_points",
            "exercises",
            "exercise_attempts",
            "quizzes",
            "revisit_plans",
            "revisit_events",
        ):
            rows = self._db_all(self.uid_a, f"SELECT COUNT(*) AS n FROM {table}")
            self.assertEqual(rows[0]["n"], 0, table)
        fts = self._db_all(self.uid_a, "SELECT COUNT(*) AS n FROM fts_sections")
        self.assertEqual(fts[0]["n"], 0)
        convs = self._db_all(self.uid_a, "SELECT COUNT(*) AS n FROM conversations")
        self.assertEqual(convs[0]["n"], 0)
        msgs = self._db_all(self.uid_a, "SELECT COUNT(*) AS n FROM messages")
        self.assertEqual(msgs[0]["n"], 0)
        mm = self._db_all(self.uid_a, "SELECT source, course_id FROM mind_maps WHERE id = 'mm1'")[0]
        self.assertEqual((mm["source"], mm["course_id"]), ("manual", None))
        bc = self._db_all(self.uid_a, "SELECT linked_course_id FROM bank_courses WHERE id = 'bc1'")[0]
        self.assertEqual(bc["linked_course_id"], "")
        qb = self._db_all(self.uid_a, "SELECT document_id FROM question_banks WHERE id = 'qb1'")[0]
        self.assertEqual(qb["document_id"], "")
        bq = self._db_all(self.uid_a, "SELECT knowledge_point_id FROM bank_questions WHERE id = 'bq1'")[0]
        self.assertEqual(bq["knowledge_point_id"], "")
        tomb = self._db_all(
            self.uid_a, "SELECT entity_type, entity_id FROM tombstones ORDER BY entity_type, entity_id"
        )
        tomb_set = {(r["entity_type"], r["entity_id"]) for r in tomb}
        expected = {
            ("course", cid),
            ("document", doc_ids[0]),
            ("document", doc_ids[1]),
            ("annotation", ann_id),
            ("knowledge_point", "kp1"),
            ("quiz", "quiz1"),
            ("exercise", "ex1"),
            ("exercise_attempt", "att1"),
            ("revisit_plan", "plan1"),
            ("revisit_event", "rev1"),
            ("conversation", ann_conv_id),
            ("conversation", doc_conv_id),
        }
        self.assertTrue(expected.issubset(tomb_set), expected - tomb_set)
        # 再次删除 404
        self.assertEqual(self.client.delete(f"/api/courses/{cid}", headers=self.ha).status_code, 404)

    # 3) 删除在途生成：取消任务/步骤/attempt，迟到结果不复活
    def test_delete_stops_inflight_generation_and_blocks_late_revival(self) -> None:
        self._configure(self.ha)
        fake = FakeCloudModel(block_chapter=True)
        set_model_transport(fake.transport())
        created = self.client.post(
            "/api/courses",
            headers=self.ha,
            json={"topic": "删除竞态测试", "chapter_count": 1},
        )
        self.assertEqual(created.status_code, 200, created.text)
        cid = created.json()["course"]["id"]
        gen = self.client.post(f"/api/courses/{cid}/generate", headers=self.ha, json={})
        self.assertEqual(gen.status_code, 200, gen.text)
        task_id = gen.json()["task"]["id"]

        # 等待后台进入模型调用（attempt running）
        running = False
        for _ in range(100):
            rows = self._db_all(
                self.uid_a,
                "SELECT status FROM model_attempts WHERE task_id = :tid",
                {"tid": task_id},
            )
            if rows and rows[0]["status"] == "running":
                running = True
                break
            import time

            time.sleep(0.05)
        self.assertTrue(running, "生成任务未进入模型调用")

        deleted = self.client.delete(f"/api/courses/{cid}", headers=self.ha)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self._wait_idle()
        self.assertEqual(self.client.get(f"/api/courses/{cid}", headers=self.ha).status_code, 404)
        self.assertEqual(self._db_all(self.uid_a, "SELECT COUNT(*) AS n FROM courses")[0]["n"], 0)
        self.assertEqual(self._db_all(self.uid_a, "SELECT COUNT(*) AS n FROM documents")[0]["n"], 0)
        task_row = self._db_all(
            self.uid_a, "SELECT status, error FROM generation_tasks WHERE id = :tid", {"tid": task_id}
        )[0]
        self.assertEqual(task_row["status"], "cancelled")
        self.assertIn("课程已删除", task_row["error"])
        step_rows = self._db_all(
            self.uid_a, "SELECT status FROM task_steps WHERE task_id = :tid", {"tid": task_id}
        )
        self.assertEqual([r["status"] for r in step_rows], ["cancelled"])
        attempts = self._db_all(
            self.uid_a, "SELECT status FROM model_attempts WHERE task_id = :tid", {"tid": task_id}
        )
        self.assertEqual([r["status"] for r in attempts], ["cancelled"])
        self.assertFalse((tenant_engine_pool.files_root_for(self.uid_a) / "courses" / cid).exists())

        # 迟到提交/恢复不得复活课程与章节
        user = admin_db.get_api_user_by_id(self.uid_a)
        self.client.portal.call(run_task, self.uid_a, task_id, int(user["session_gen"]))
        self._wait_idle()
        self.assertEqual(self.client.get(f"/api/courses/{cid}", headers=self.ha).status_code, 404)
        self.assertEqual(self._db_all(self.uid_a, "SELECT COUNT(*) AS n FROM courses")[0]["n"], 0)
        self.assertEqual(self._db_all(self.uid_a, "SELECT COUNT(*) AS n FROM documents")[0]["n"], 0)

    # 4) 章节高亮对比：桌面兜底候选 + 模型 highlights 复用 + 采纳/匹配 + 跨账号
    def test_compare_highlights_fallback_and_model_meta(self) -> None:
        created = self._create_manual(self.ha)
        doc0 = created["documents"][0]["document_id"]
        content = self.client.get(f"/api/documents/{doc0}/content", headers=self.ha).json()
        section_id = content["blocks"][1]["id"]
        # 无划线：返回兜底提炼候选
        empty = self.client.get(f"/api/documents/{doc0}/compare-highlights", headers=self.ha)
        self.assertEqual(empty.status_code, 200, empty.text)
        ebody = empty.json()
        self.assertEqual(ebody["user_highlight_count"], 0)
        self.assertGreaterEqual(ebody["ai_candidate_count"], 1)
        self.assertIn("核心概念必须牢牢掌握", [c["exact"] for c in ebody["candidates"]])
        # 添加一条重合划线
        ann = self.client.post(
            f"/api/documents/{doc0}/annotations",
            headers=self.ha,
            json={
                "section_id": section_id,
                "exact": "核心概念必须牢牢掌握",
                "start_offset": 0,
                "end_offset": 10,
            },
        )
        self.assertEqual(ann.status_code, 200, ann.text)
        matched = self.client.get(f"/api/documents/{doc0}/compare-highlights", headers=self.ha).json()
        self.assertEqual(matched["user_highlight_count"], 1)
        self.assertGreaterEqual(matched["matched_count"], 1)
        cand = next(c for c in matched["candidates"] if c["exact"] == "核心概念必须牢牢掌握")
        self.assertTrue(cand["is_matched"])
        # 跨账号与缺失文档 404
        self.assertEqual(
            self.client.get(f"/api/documents/{doc0}/compare-highlights", headers=self.hb).status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/api/documents/missing/compare-highlights", headers=self.ha).status_code,
            404,
        )

        # 通过云端模型生成章节：高亮对比复用模型写入的 highlights 元数据
        self._configure(self.ha)
        gen_course = self.client.post(
            "/api/courses",
            headers=self.ha,
            json={"topic": "模型高亮", "chapter_count": 1},
        )
        self.assertEqual(gen_course.status_code, 200, gen_course.text)
        gid = gen_course.json()["course"]["id"]
        gen = self.client.post(f"/api/courses/{gid}/generate", headers=self.ha, json={})
        self.assertEqual(gen.status_code, 200, gen.text)
        self._wait_idle()
        gdoc = self.client.get(f"/api/courses/{gid}", headers=self.ha).json()["documents"][0][
            "document_id"
        ]
        gcompare = self.client.get(f"/api/documents/{gdoc}/compare-highlights", headers=self.ha)
        self.assertEqual(gcompare.status_code, 200, gcompare.text)
        gbody = gcompare.json()
        model_cand = next(
            (c for c in gbody["candidates"] if c["exact"] == "模型提炼的核心重点句必须掌握"),
            None,
        )
        self.assertIsNotNone(model_cand, gbody)
        self.assertEqual(model_cand["note"], "模型要点")

    # 5) 整课问答：复用云端模型链路、SSE 协议、用量记录、无模型 400、跨账号 404
    def test_course_ask_uses_cloud_model_chain(self) -> None:
        created = self._create_manual(self.ha)
        cid = created["id"]
        headers = {**self.ha, "accept": "text/event-stream"}
        # 未配置模型：400 明确提示
        no_model = self.client.post(
            f"/api/courses/{cid}/ask", headers=headers, json={"question": "星图协议是什么"}
        )
        self.assertEqual(no_model.status_code, 400, no_model.text)
        self.assertIn("模型", no_model.json()["detail"])
        # 跨账号 404
        self.assertEqual(
            self.client.post(
                f"/api/courses/{cid}/ask", headers=self.hb, json={"question": "hi"}
            ).status_code,
            404,
        )

        self._configure(self.ha)
        fake = FakeCloudModel()
        set_model_transport(fake.transport())
        with self.client.stream(
            "POST",
            f"/api/courses/{cid}/ask",
            headers=headers,
            json={"question": "星图协议是什么"},
        ) as resp:
            self.assertEqual(resp.status_code, 200, resp.read())
            events = _parse_sse(resp.iter_lines())
        deltas = "".join(str(e.get("text") or "") for e in events if e.get("type") == "delta")
        self.assertEqual(deltas, fake.stream_text)
        self.assertEqual(events[-1].get("type"), "done")
        self.assertTrue(fake.requests)
        sent_prompt = fake.requests[0]["prompt"]
        self.assertIn("星图入门", sent_prompt)
        self.assertIn("星图协议", sent_prompt)
        attempts = self._db_all(
            self.uid_a, "SELECT status, operation, model FROM model_attempts ORDER BY started_at DESC"
        )
        self.assertEqual(attempts[0]["operation"], "course_ask")
        self.assertEqual(attempts[0]["status"], "ok")
        tasks = self._db_all(
            self.uid_a, "SELECT kind, status FROM generation_tasks WHERE kind = 'course_ask'"
        )
        self.assertEqual(tasks, [{"kind": "course_ask", "status": "done"}])


if __name__ == "__main__":
    unittest.main()
