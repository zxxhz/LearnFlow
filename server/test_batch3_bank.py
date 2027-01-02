"""批次 3 第二轮定向验收：独立题库导入/粘贴/替换重判/标记/知识点/导出/AI 与作答统计。"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from sqlalchemy import text
from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.main import app
from server.model_client import set_model_transport
from server.tenant_db import tenant_engine_pool
from server.tunnel import tunnel_manager


async def _db_exec(uid: str, sql: str, params: dict | None = None) -> None:
    async with tenant_engine_pool.session(uid) as db:
        await db.execute(text(sql), params or {})
        await db.commit()


async def _db_all(uid: str, sql: str, params: dict | None = None):
    async with tenant_engine_pool.session(uid) as db:
        rows = (await db.execute(text(sql), params or {})).mappings().all()
    return [dict(r) for r in rows]


CSV_HEADER = "题型,题干,选项A,选项B,选项C,选项D,正确答案,解析,难度\n"
CSV_ROWS = (
    "单选,1+1=?,1,2,3,4,B,基础加法,简单\n"
    "多选,选出偶数,1,2,3,4,\"A,C\",偶数是 2 和 4,普通\n"
    "判断,地球是圆的,,, , ,正确,常识,简单\n"
    "简答,解释 HTTP,,,,,请求响应协议,应用层,普通\n"
)
CSV_REPLACE = (
    "单选,1+1=?,1,2,3,4,C,基础加法,简单\n"
    "多选,选出偶数,1,2,3,4,\"A,C\",偶数是 2 和 4,普通\n"
    "判断,地球是圆的,,, , ,正确,常识,简单\n"
    "单选,新加的题,甲,乙,丙,丁,A,新题解析,普通\n"
)


class BankFakeModel:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        prompt = "\n".join(
            str(m.get("content") or "")
            for m in (payload.get("messages") or [])
            if isinstance(m.get("content"), str)
        )
        self.prompts.append(prompt)

        def ok(content: str) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 30},
                },
            )

        if "试题结构化提取专家" in prompt:
            return ok(
                json.dumps(
                    {
                        "bank_title": "粘贴题库",
                        "questions": [
                            {
                                "qtype": "single",
                                "title": "粘贴题",
                                "options": ["甲", "乙", "丙", "丁"],
                                "answer": "A",
                                "difficulty": "普通",
                                "explanation": "粘贴解析",
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )
        if "题库编校助手" in prompt:
            return ok(json.dumps({"answer": "B", "explanation": "AI 补全解析"}, ensure_ascii=False))
        if "学习规划助手" in prompt:
            m = re.search(r"id=([^\s|]+)", prompt)
            kp = m.group(1) if m else ""
            sm = re.search(r"第\s*(\d+)\s*题", prompt)
            seq = int(sm.group(1)) if sm else 1
            return ok(json.dumps({"seq": seq, "knowledge_point_id": kp}, ensure_ascii=False))
        if "提示词工程专家" in prompt:
            return ok("润色后的提示词")
        if "学生作答" in prompt or "核心考点" in prompt:
            return ok("### 1. 核心考点\n深度解析内容")
        return httpx.Response(500, json={"error": {"message": "unexpected prompt"}})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class CloudBankTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="题库用户A")
        self.user_b, self.key_b = self.env.create_user(name="题库用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}
        self.fake = BankFakeModel()
        set_model_transport(self.fake.transport())

        async def _fail(*_args, **_kwargs):
            raise AssertionError("云端题库不得调用旧隧道")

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
            self.client.portal.call(tenant_engine_pool.close_all)
        finally:
            self.client.__exit__(None, None, None)

    def _relay_dbs(self) -> list[Path]:
        return list(self.env.tmp_dir.rglob("relay.db"))

    def _configure(self, headers: dict[str, str]) -> None:
        resp = self.client.put(
            "/api/settings",
            headers=headers,
            json={
                "llm": {
                    "base_url": "http://fake.local/v1/a",
                    "model": "fake-model-a",
                    "api_key": "sk-fake-a-12345678",
                }
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _learning_course(self) -> tuple[str, str]:
        resp = self.client.post(
            "/api/courses/manual",
            headers=self.ha,
            json={
                "title": "计算机网络",
                "topic": "网络安全",
                "chapters": [
                    {"title": "第一章", "markdown": "# 第一章\n\n## 小节\n\n正文内容。\n"}
                ],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        doc_id = resp.json()["documents"][0]["document_id"]
        content = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        section_id = next(b["id"] for b in content["blocks"] if b["block_type"] == "paragraph")
        self.client.portal.call(
            _db_exec,
            self.uid_a,
            "INSERT INTO knowledge_points "
            "(id, document_id, title, summary, section_ids, tags, created_at) "
            "VALUES ('kpb1', :doc, 'TCP 基础', '摘要', :sids, '[]', '2027-01-01T00:00:00+00:00')",
            {"doc": doc_id, "sids": json.dumps([section_id])},
        )
        return resp.json()["id"], doc_id

    def _csv_upload(self, content: str, filename: str = "bank.csv"):
        return {"file": (filename, content.encode("utf-8"), "text/csv")}

    def _count(self, uid: str, table: str, where: str = "1=1", params: dict | None = None) -> int:
        rows = self.client.portal.call(
            _db_all, uid, f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params or {}
        )
        return int(rows[0]["n"]) if rows else 0

    def test_import_round_attempts_stats_replace_marks_kp_export_ai(self) -> None:
        self._configure(self.ha)
        course_id, _doc_id = self._learning_course()
        bank_course = self.client.post(
            "/api/banks/courses",
            headers=self.ha,
            json={"name": "网络题库课程", "linked_course_id": course_id},
        )
        self.assertEqual(bank_course.status_code, 200, bank_course.text)
        bc_id = bank_course.json()["id"]
        self.assertEqual(bank_course.json()["linked_course_title"], "计算机网络")

        # 导入预览（不下发答案）
        analyze = self.client.post(
            "/api/banks/import/analyze",
            headers=self.ha,
            files=self._csv_upload(CSV_HEADER + CSV_ROWS),
        )
        self.assertEqual(analyze.status_code, 200, analyze.text)
        a = analyze.json()
        self.assertEqual(a["question_count"], 4)
        self.assertEqual(a["by_type"]["single"], 1)
        self.assertTrue(all(s["answer"] == "" for s in a["samples"]))
        self.assertEqual(a["bundles"], [])

        # 确认导入并归入题库课程
        imported = self.client.post(
            "/api/banks/import",
            headers=self.ha,
            files=self._csv_upload(CSV_HEADER + CSV_ROWS),
            data={"name": "第一章题库", "bank_course_id": bc_id},
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        bank = imported.json()
        bank_id = bank["id"]
        self.assertEqual(bank["name"], "第一章题库")
        self.assertEqual(bank["question_count"], 4)
        self.assertEqual(bank["bank_course_id"], bc_id)
        self.assertEqual(bank["bank_course_name"], "网络题库课程")
        self.assertEqual(bank["chapter_order"], 1)
        self.assertEqual(bank["stats"]["attempts"], 0)
        self.assertEqual(bank["stats"]["question_count"], 4)

        # 新建空白章节题库
        empty_bank = self.client.post(
            "/api/banks",
            headers=self.ha,
            json={"name": "第二章题库", "bank_course_id": bc_id},
        )
        self.assertEqual(empty_bank.status_code, 200, empty_bank.text)
        self.assertEqual(empty_bank.json()["chapter_order"], 2)
        empty_bank_id = empty_bank.json()["id"]

        # 题库课程列表/详情/选项/知识点目标
        courses = self.client.get("/api/banks/courses", headers=self.ha).json()
        self.assertEqual(len(courses), 1)
        self.assertEqual(courses[0]["chapter_count"], 2)
        detail = self.client.get(f"/api/banks/courses/{bc_id}", headers=self.ha).json()
        self.assertEqual([c["id"] for c in detail["chapters"]], [bank_id, empty_bank_id])
        opts = self.client.get("/api/banks/course-options", headers=self.ha).json()
        self.assertEqual(opts[0]["course_id"], course_id)
        targets = self.client.get(
            "/api/banks/knowledge-point-targets",
            params={"bank_course_id": bc_id},
            headers=self.ha,
        ).json()
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["id"], "kpb1")
        self.assertEqual(
            self.client.get("/api/banks/chapter-options", headers=self.ha).status_code, 200
        )

        # 抽题：非 recite 不泄露答案/解析；recite 下发答案；essay 只抽主观题
        rnd = self.client.post(
            f"/api/banks/{bank_id}/round",
            headers=self.ha,
            json={"mode": "all", "size": 20},
        )
        self.assertEqual(rnd.status_code, 200, rnd.text)
        qs = rnd.json()["questions"]
        self.assertEqual(len(qs), 4)
        self.assertEqual(rnd.json()["wrong_pool_size"], 4)
        self.assertTrue(all(q["answer"] == "" and q["explanation"] == "" for q in qs))
        self.assertTrue(all(q["answer_raw"] == "" for q in qs))
        by_title = {q["title"]: q for q in qs}
        single_q = by_title["1+1=?"]
        multi_q = by_title["选出偶数"]
        judge_q = by_title["地球是圆的"]
        essay_q = by_title["解释 HTTP"]
        recite = self.client.post(
            f"/api/banks/{bank_id}/round",
            headers=self.ha,
            json={"mode": "recite", "size": 20},
        ).json()
        recite_single = next(q for q in recite["questions"] if q["title"] == "1+1=?")
        self.assertEqual(recite_single["answer"], "B")
        self.assertEqual(recite_single["answer_raw"], "B")
        essay_rnd = self.client.post(
            f"/api/banks/{bank_id}/round",
            headers=self.ha,
            json={"mode": "essay", "size": 20},
        ).json()
        self.assertEqual([q["title"] for q in essay_rnd["questions"]], ["解释 HTTP"])

        # 作答幂等：同 attempt_id 同答案复用、不同答案 409、跨题 409
        att1 = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": single_q["id"], "content": ["B"], "attempt_id": "bank-att-1"},
        )
        self.assertEqual(att1.status_code, 200, att1.text)
        self.assertTrue(att1.json()["passed"])
        self.assertEqual(att1.json()["attempt_id"], "bank-att-1")
        retry = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": single_q["id"], "content": ["B"], "attempt_id": "bank-att-1"},
        )
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["passed"], True)
        self.assertEqual(
            self._count(self.uid_a, "bank_attempts", "question_id = :q", {"q": single_q["id"]}),
            1,
        )
        changed = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": single_q["id"], "content": ["A"], "attempt_id": "bank-att-1"},
        )
        self.assertEqual(changed.status_code, 409, changed.text)
        cross_q = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": multi_q["id"], "content": ["A", "C"], "attempt_id": "bank-att-1"},
        )
        self.assertEqual(cross_q.status_code, 409, cross_q.text)
        got = self.client.get(
            "/api/banks/attempts/bank-att-1",
            params={"question_id": single_q["id"]},
            headers=self.ha,
        )
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["answer"], "B")
        self.assertEqual(
            self.client.get(
                "/api/banks/attempts/bank-att-1",
                params={"question_id": multi_q["id"]},
                headers=self.ha,
            ).status_code,
            409,
        )

        # 错题、撤销、重做、统计
        wrong_multi = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": multi_q["id"], "content": ["A"], "attempt_id": "bank-att-2"},
        )
        self.assertEqual(wrong_multi.status_code, 200, wrong_multi.text)
        self.assertFalse(wrong_multi.json()["passed"])
        self.assertEqual(wrong_multi.json()["correct_answer"], "A、C")
        wrongbook = self.client.get(f"/api/banks/{bank_id}/wrong", headers=self.ha).json()
        self.assertEqual([q["id"] for q in wrongbook], [multi_q["id"]])
        self.assertEqual(wrongbook[0]["answer"], "A,C")
        self.assertEqual(wrongbook[0]["is_doubtful"], False)
        stats1 = self.client.get(f"/api/banks/{bank_id}/stats", headers=self.ha).json()
        self.assertEqual(stats1["attempts"], 2)
        self.assertEqual(stats1["answered"], 2)
        self.assertEqual(stats1["correct"], 1)
        self.assertEqual(stats1["wrong_count"], 1)
        self.assertEqual(stats1["today_wrong_count"], 1)
        self.assertEqual(stats1["accuracy"], 50.0)
        self.assertEqual(stats1["new_count"], 2)
        hub_wrong = self.client.get("/api/study/today", headers=self.ha).json()
        self.assertEqual(hub_wrong["bank_wrong_count"], 1)
        revoke = self.client.post(
            "/api/banks/attempts/bank-att-2/revoke", headers=self.ha
        )
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.assertEqual(revoke.json(), {"ok": True, "question_id": multi_q["id"]})
        stats2 = self.client.get(f"/api/banks/{bank_id}/stats", headers=self.ha).json()
        self.assertEqual(stats2["attempts"], 1)
        self.assertEqual(stats2["wrong_count"], 0)
        self.assertEqual(stats2["accuracy"], 100.0)
        self.assertEqual(
            self.client.get("/api/study/today", headers=self.ha).json()["bank_wrong_count"], 0
        )
        self.assertEqual(
            self.client.get(f"/api/banks/{bank_id}/wrong", headers=self.ha).json(), []
        )
        # 只能撤销最近一次有效作答
        self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": multi_q["id"], "content": ["A"], "attempt_id": "bank-att-3"},
        )
        self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={
                "question_id": multi_q["id"],
                "content": ["A", "C"],
                "attempt_id": "bank-att-4",
            },
        )
        revoke_old = self.client.post(
            "/api/banks/attempts/bank-att-3/revoke", headers=self.ha
        )
        self.assertEqual(revoke_old.status_code, 409, revoke_old.text)
        self.assertEqual(
            self.client.post(
                "/api/banks/attempts/bank-att-4/revoke", headers=self.ha
            ).status_code,
            200,
        )
        wb2 = self.client.get(f"/api/banks/{bank_id}/wrong", headers=self.ha).json()
        self.assertEqual([q["id"] for q in wb2], [multi_q["id"]])
        # 主观题：先参考答案自查（不落库），再自评落库；同 ID 改自评/改答案 409
        pending = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": essay_q["id"], "content": ["我的回答"], "attempt_id": "essay-1"},
        )
        self.assertEqual(pending.status_code, 200, pending.text)
        self.assertTrue(pending.json()["grade_pending"])
        self.assertEqual(
            self._count(self.uid_a, "bank_attempts", "question_id = :q", {"q": essay_q["id"]}),
            0,
        )
        essay_ok = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={
                "question_id": essay_q["id"],
                "content": ["我的回答"],
                "attempt_id": "essay-1",
                "self_passed": True,
            },
        )
        self.assertEqual(essay_ok.status_code, 200, essay_ok.text)
        self.assertTrue(essay_ok.json()["passed"])
        self.assertFalse(essay_ok.json()["grade_pending"])
        conflict_self = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={
                "question_id": essay_q["id"],
                "content": ["我的回答"],
                "attempt_id": "essay-1",
                "self_passed": False,
            },
        )
        self.assertEqual(conflict_self.status_code, 409, conflict_self.text)
        self.assertEqual(conflict_self.json()["conflict_source"], "local")
        self.assertTrue(conflict_self.json()["conflict"]["passed"])
        conflict_answer = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={
                "question_id": essay_q["id"],
                "content": ["改了答案"],
                "attempt_id": "essay-1",
                "self_passed": True,
            },
        )
        self.assertEqual(conflict_answer.status_code, 409, conflict_answer.text)
        essay_fail = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={
                "question_id": essay_q["id"],
                "content": ["我的回答"],
                "attempt_id": "essay-2",
                "self_passed": False,
            },
        )
        self.assertFalse(essay_fail.json()["passed"])
        judge_ok = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": judge_q["id"], "content": ["A"], "attempt_id": "judge-1"},
        )
        self.assertTrue(judge_ok.json()["passed"])
        self.assertEqual(judge_ok.json()["correct_answer"], "正确")

        # 替换预览与替换：保留旧题 ID、继承作答、同事务重判、移出题清理、新增题入库
        rep_an = self.client.post(
            f"/api/banks/{bank_id}/replace-analyze",
            headers=self.ha,
            files=self._csv_upload(CSV_HEADER + CSV_REPLACE, "replace.csv"),
        )
        self.assertEqual(rep_an.status_code, 200, rep_an.text)
        ra = rep_an.json()
        self.assertEqual(ra["current_total"], 4)
        self.assertEqual(ra["new_total"], 4)
        self.assertEqual(ra["matched_count"], 3)
        self.assertEqual(ra["removed_count"], 1)
        self.assertEqual(ra["added_count"], 1)
        self.assertEqual(ra["recalibrated_count"], 1)
        self.assertEqual(ra["samples_recalibrated"][0]["old_answer"], "B")
        self.assertEqual(ra["samples_recalibrated"][0]["new_answer"], "C")
        self.assertEqual(ra["samples_recalibrated"][0]["user_answer"], "B")
        self.assertFalse(ra["samples_recalibrated"][0]["recalibrated_passed"])
        replaced = self.client.post(
            f"/api/banks/{bank_id}/replace",
            headers=self.ha,
            files=self._csv_upload(CSV_HEADER + CSV_REPLACE, "replace.csv"),
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual(replaced.json()["question_count"], 4)
        round_after = self.client.post(
            f"/api/banks/{bank_id}/round",
            headers=self.ha,
            json={"mode": "all", "size": 50},
        ).json()
        after_by_title = {q["title"]: q for q in round_after["questions"]}
        self.assertIn("新加的题", after_by_title)
        self.assertNotIn("解释 HTTP", after_by_title)
        self.assertEqual(after_by_title["1+1=?"]["id"], single_q["id"])
        att_after = self.client.get("/api/banks/attempts/bank-att-1", headers=self.ha).json()
        self.assertFalse(att_after["passed"])
        self.assertEqual(
            self._count(self.uid_a, "bank_attempts", "question_id = :q", {"q": single_q["id"]}),
            1,
        )
        # 编辑题目改回 B，重判最近作答为通过
        upd = self.client.patch(
            f"/api/banks/questions/{single_q['id']}",
            headers=self.ha,
            json={"answer": "B", "explanation": "人工修正解析", "recalibrate_attempts": True},
        )
        self.assertEqual(upd.status_code, 200, upd.text)
        self.assertEqual(upd.json()["question"]["answer"], "B")
        self.assertTrue(upd.json()["recalibrated_result"]["passed"])
        self.assertTrue(
            self.client.get("/api/banks/attempts/bank-att-1", headers=self.ha).json()["passed"]
        )

        # 标记与分组
        marked = self.client.patch(
            f"/api/banks/questions/{single_q['id']}/mark",
            headers=self.ha,
            json={"is_favorite": True, "is_key": True, "is_slain": True},
        )
        self.assertEqual(marked.status_code, 200, marked.text)
        self.assertTrue(marked.json()["question"]["is_favorite"])
        self.assertTrue(marked.json()["question"]["is_key"])
        self.assertTrue(marked.json()["question"]["is_slain"])
        for group in ("favorite", "key", "slain", "all"):
            items = self.client.get(
                f"/api/banks/{bank_id}/wrong", params={"group": group}, headers=self.ha
            ).json()
            self.assertIn(single_q["id"], [q["id"] for q in items], group)
        self.assertEqual(
            self.client.get(
                f"/api/banks/{bank_id}/wrong", params={"group": "bad"}, headers=self.ha
            ).status_code,
            400,
        )

        # 知识点关联与薄弱报告
        kp_set = self.client.patch(
            f"/api/banks/questions/{single_q['id']}/knowledge-point",
            headers=self.ha,
            json={"knowledge_point_id": "kpb1"},
        )
        self.assertEqual(kp_set.status_code, 200, kp_set.text)
        self.assertEqual(kp_set.json()["question"]["knowledge_point_id"], "kpb1")
        self.assertEqual(
            self.client.patch(
                f"/api/banks/questions/{single_q['id']}/knowledge-point",
                headers=self.ha,
                json={"knowledge_point_id": "not-mine"},
            ).status_code,
            400,
        )
        report = self.client.get(
            f"/api/banks/{bank_id}/knowledge-report", headers=self.ha
        ).json()
        self.assertEqual(len(report["items"]), 1)
        self.assertEqual(report["items"][0]["knowledge_point_id"], "kpb1")
        self.assertEqual(report["items"][0]["total_questions"], 1)
        self.assertEqual(report["items"][0]["answered"], 1)
        self.assertEqual(report["items"][0]["wrong"], 0)
        # 同题再答对一次达到默认掌握阈值 2
        self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": single_q["id"], "content": ["B"], "attempt_id": "bank-att-5"},
        )
        mastered = self.client.get(
            f"/api/banks/{bank_id}/wrong", params={"group": "mastered"}, headers=self.ha
        ).json()
        self.assertIn(single_q["id"], [q["id"] for q in mastered])
        stats_m = self.client.get(f"/api/banks/{bank_id}/stats", headers=self.ha).json()
        self.assertGreaterEqual(stats_m["mastered_count"], 1)

        # 导出 JSON / HTML
        exp_json = self.client.get(
            f"/api/banks/{bank_id}/export", params={"format": "json"}, headers=self.ha
        )
        self.assertEqual(exp_json.status_code, 200)
        payload = exp_json.json()
        self.assertEqual(payload["name"], "第一章题库")
        self.assertEqual(len(payload["questions"]), 4)
        self.assertEqual(
            next(q for q in payload["questions"] if q["title"] == "1+1=?")["answer"], "B"
        )
        exp_html = self.client.get(
            f"/api/banks/{bank_id}/export", params={"format": "html"}, headers=self.ha
        )
        self.assertIn("1+1=?", exp_html.text)
        self.assertIn("人工修正解析", exp_html.text)
        self.assertEqual(
            self.client.get(
                f"/api/banks/{bank_id}/export", params={"format": "xml"}, headers=self.ha
            ).status_code,
            400,
        )

        # 粘贴解析/导入、追加、文件追加、空答案题、AI 补全/关联/润色/讲解、图片压缩
        parsed = self.client.post(
            "/api/banks/paste-parse",
            headers=self.ha,
            json={"text": "1. 粘贴题 A.甲 B.乙 C.丙 D.丁 答案：A"},
        )
        self.assertEqual(parsed.status_code, 200, parsed.text)
        self.assertEqual(parsed.json()["questions"][0]["answer"], "A")
        pasted = self.client.post(
            "/api/banks/paste-import",
            headers=self.ha,
            json={"name": "粘贴库", "questions": parsed.json()["questions"]},
        )
        self.assertEqual(pasted.status_code, 200, pasted.text)
        paste_bank_id = pasted.json()["id"]
        self.assertEqual(pasted.json()["question_count"], 1)
        added = self.client.post(
            f"/api/banks/{paste_bank_id}/questions",
            headers=self.ha,
            json={
                "questions": [
                    {
                        "qtype": "single",
                        "title": "缺答案题",
                        "options": ["甲", "乙"],
                        "answer": "",
                        "difficulty": "普通",
                        "explanation": "",
                    }
                ]
            },
        )
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(added.json()["question_count"], 2)
        append_file = self.client.post(
            f"/api/banks/{paste_bank_id}/import-file",
            headers=self.ha,
            files=self._csv_upload(CSV_HEADER + "判断,追加判断题,,, , ,错,追加解析,普通\n"),
        )
        self.assertEqual(append_file.status_code, 200, append_file.text)
        self.assertEqual(append_file.json()["added"], 1)
        self.assertEqual(append_file.json()["question_count"], 3)
        # 缺答案客观题被抽题过滤
        missing_round = self.client.post(
            f"/api/banks/{paste_bank_id}/round",
            headers=self.ha,
            json={"mode": "all", "size": 50},
        )
        self.assertEqual(missing_round.status_code, 200, missing_round.text)
        self.assertEqual(
            sorted(q["title"] for q in missing_round.json()["questions"]),
            sorted(["粘贴题", "追加判断题"]),
        )
        missing_round_recite = self.client.post(
            f"/api/banks/{paste_bank_id}/round",
            headers=self.ha,
            json={"mode": "recite", "size": 50},
        ).json()
        missing_q = next(q for q in missing_round_recite["questions"] if q["title"] == "缺答案题")
        self.assertEqual(
            self.client.post(
                "/api/banks/attempts",
                headers=self.ha,
                json={"question_id": missing_q["id"], "content": ["A"]},
            ).status_code,
            400,
        )
        ai_fill = self.client.post(
            f"/api/banks/{paste_bank_id}/ai-fill",
            headers=self.ha,
            json={"scope": "missing", "style": "minimal", "limit": 5},
        )
        self.assertEqual(ai_fill.status_code, 200, ai_fill.text)
        self.assertGreaterEqual(ai_fill.json()["updated"], 1)
        self.assertEqual(ai_fill.json()["failed"], 0)
        all_paste = self.client.get(
            f"/api/banks/{paste_bank_id}/wrong", params={"group": "all"}, headers=self.ha
        ).json()
        filled = next(q for q in all_paste if q["title"] == "缺答案题")
        self.assertEqual(filled["answer"], "B")
        self.assertEqual(filled["explanation"], "AI 补全解析")

        ai_link = self.client.post(
            f"/api/banks/{bank_id}/ai-link-knowledge-points",
            headers=self.ha,
            json={"scope": "unlinked", "limit": 5},
        )
        self.assertEqual(ai_link.status_code, 200, ai_link.text)
        self.assertGreaterEqual(ai_link.json()["linked"], 1)
        self.assertEqual(ai_link.json()["failed"], 0)
        default_prompt = self.client.get("/api/banks/default-prompt", headers=self.ha).json()
        self.assertTrue(default_prompt["default_prompt"].strip())
        polish = self.client.post(
            "/api/banks/polish-prompt",
            headers=self.ha,
            json={"prompt": "请讲解", "bank_name": "第一章题库"},
        )
        self.assertEqual(polish.status_code, 200, polish.text)
        self.assertEqual(polish.json()["polished_prompt"], "润色后的提示词")
        explain = self.client.post(
            f"/api/banks/questions/{single_q['id']}/ai-explain",
            headers=self.ha,
            json={"picked": ["A"]},
        )
        self.assertEqual(explain.status_code, 200, explain.text)
        self.assertIn('"type": "delta"', explain.text)
        self.assertIn('"type": "done"', explain.text)
        all_after_explain = self.client.get(
            f"/api/banks/{bank_id}/wrong", params={"group": "all"}, headers=self.ha
        ).json()
        explained = next(q for q in all_after_explain if q["id"] == single_q["id"])
        self.assertIn("深度解析内容", explained["ai_explanation"])
        self.assertGreaterEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'bank_ai_fill'"), 1
        )
        self.assertGreaterEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'bank_ai_link_kp'"), 1
        )
        self.assertGreaterEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'bank_ai_explain'"), 1
        )
        # 图片压缩
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (24, 24), (200, 40, 40)).save(buf, format="PNG")
        compressed = self.client.post(
            "/api/banks/images/compress",
            headers=self.ha,
            files={"files": ("a.png", buf.getvalue(), "image/png")},
        )
        self.assertEqual(compressed.status_code, 200, compressed.text)
        self.assertTrue(compressed.json()["images"][0].startswith("data:image/jpeg;base64,"))

        # 题库课程跨章抽题/错题/统计；重排；删除
        course_round = self.client.post(
            f"/api/banks/courses/{bc_id}/round",
            headers=self.ha,
            json={"mode": "all", "size": 50, "bank_ids": [bank_id]},
        )
        self.assertEqual(course_round.status_code, 200, course_round.text)
        self.assertEqual(course_round.json()["bank_id"], f"course:{bc_id}")
        self.assertTrue(
            all(q["bank_name"] == "第一章题库" for q in course_round.json()["questions"])
        )
        course_stats = self.client.get(f"/api/banks/courses/{bc_id}/stats", headers=self.ha).json()
        self.assertEqual(course_stats["question_count"], 4)
        course_wrong = self.client.get(
            f"/api/banks/courses/{bc_id}/wrong", params={"group": "all"}, headers=self.ha
        ).json()
        self.assertEqual(len(course_wrong), 4)
        self.assertTrue(all(q["bank_name"] == "第一章题库" for q in course_wrong))
        imgs = self.client.post(
            f"/api/banks/courses/{bc_id}/question-images",
            headers=self.ha,
            json={"question_ids": [single_q["id"]]},
        )
        self.assertEqual(imgs.status_code, 200, imgs.text)
        self.assertEqual(imgs.json()["images"][single_q["id"]], [])
        reordered = self.client.put(
            f"/api/banks/courses/{bc_id}/reorder",
            headers=self.ha,
            json={"bank_ids": [empty_bank_id, bank_id]},
        )
        self.assertEqual(reordered.status_code, 200, reordered.text)
        self.assertEqual(reordered.json()["chapters"][0]["id"], empty_bank_id)
        # 删除题库与题库课程（保留章节）
        self.assertEqual(
            self.client.delete(f"/api/banks/{paste_bank_id}", headers=self.ha).status_code, 200
        )
        self.assertEqual(
            self.client.get(f"/api/banks/{paste_bank_id}/stats", headers=self.ha).status_code,
            404,
        )
        # 重启引擎池后数据仍在
        self.client.portal.call(tenant_engine_pool.close_all)
        self.assertEqual(
            self.client.get(f"/api/banks/{bank_id}/stats", headers=self.ha).json()["question_count"],
            4,
        )
        # 跨账号隔离
        self.assertEqual(self.client.get("/api/banks", headers=self.hb).json(), [])
        self.assertEqual(
            self.client.get(f"/api/banks/{bank_id}/stats", headers=self.hb).status_code, 404
        )
        self.assertEqual(
            self.client.post(
                f"/api/banks/{bank_id}/round",
                headers=self.hb,
                json={"mode": "all", "size": 5},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/banks/attempts",
                headers=self.hb,
                json={"question_id": single_q["id"], "content": ["B"]},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/api/banks/attempts/bank-att-1", headers=self.hb).status_code, 404
        )
        self.assertEqual(
            self.client.patch(
                f"/api/banks/questions/{single_q['id']}/mark",
                headers=self.hb,
                json={"is_key": True},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/banks/{bank_id}/export", headers=self.hb).status_code, 404
        )
        self.assertEqual(
            self.client.get(f"/api/banks/courses/{bc_id}", headers=self.hb).status_code, 404
        )
        self.assertEqual(self._relay_dbs(), [])

    def test_paste_no_model_and_delete_course_cascade(self) -> None:
        # B 无模型：粘贴解析明确拒绝，不写数据
        self.assertEqual(
            self.client.post(
                "/api/banks/paste-parse",
                headers=self.hb,
                json={"text": "1. 题 A.甲 B.乙 答案：A"},
            ).status_code,
            400,
        )
        # 空题库文件解析失败 400
        bad = self.client.post(
            "/api/banks/import/analyze",
            headers=self.ha,
            files=self._csv_upload("not a bank", "bad.txt"),
        )
        self.assertEqual(bad.status_code, 400, bad.text)
        # 题库课程删除：delete_banks=true 级联删除章节与题目
        bc = self.client.post("/api/banks/courses", headers=self.ha, json={"name": "级联课"}).json()
        imported = self.client.post(
            "/api/banks/import",
            headers=self.ha,
            files=self._csv_upload(CSV_HEADER + CSV_ROWS),
            data={"name": "级联章节", "bank_course_id": bc["id"]},
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        bank_id = imported.json()["id"]
        deleted = self.client.delete(
            f"/api/banks/courses/{bc['id']}",
            params={"delete_banks": "true"},
            headers=self.ha,
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(
            self.client.get(f"/api/banks/{bank_id}/stats", headers=self.ha).status_code, 404
        )
        self.assertEqual(
            self._count(self.uid_a, "bank_questions", "bank_id = :b", {"b": bank_id}), 0
        )
        # delete_banks=false 保留为独立题库
        bc2 = self.client.post("/api/banks/courses", headers=self.ha, json={"name": "保留课"}).json()
        b2 = self.client.post(
            "/api/banks", headers=self.ha, json={"name": "保留章节", "bank_course_id": bc2["id"]}
        ).json()
        self.assertEqual(
            self.client.delete(
                f"/api/banks/courses/{bc2['id']}", headers=self.ha
            ).status_code,
            200,
        )
        kept = self.client.get(f"/api/banks/{b2['id']}/stats", headers=self.ha)
        self.assertEqual(kept.status_code, 200, kept.text)
        self.assertEqual(
            self.client.get("/api/banks", params={"bank_course_id": ""}, headers=self.ha).json()[0]["id"],
            b2["id"],
        )
        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
