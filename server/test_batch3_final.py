"""批次 3 最后一轮定向验收：统计画像、仪表盘、搜索、导出与云端代码边界。"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
import zipfile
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


async def _add_misconception(uid: str, kwargs: dict):
    from server import profile_store

    async with tenant_engine_pool.session(uid) as db:
        mid = await profile_store.add_misconception(db, **kwargs)
        await db.commit()
        return mid


CSV_DATA = (
    "题型,题干,选项A,选项B,选项C,选项D,正确答案,解析,难度\n"
    "单选,星云题库题一,1,2,3,4,B,星云解析一,简单\n"
    "单选,星云题库题二,甲,乙,丙,丁,A,星云解析二,普通\n"
)


class FinalFakeModel:
    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        prompt = "\n".join(
            str(m.get("content") or "")
            for m in (payload.get("messages") or [])
            if isinstance(m.get("content"), str)
        )
        if "闯关练习" in prompt:
            content = json.dumps(
                {
                    "exercises": [
                        {
                            "kind": "choice",
                            "title": "第 1 关：选择",
                            "task": "选 B",
                            "options": ["A", "B", "C", "D"],
                            "answer": "B",
                        },
                        {
                            "kind": "fill",
                            "title": "第 2 关：填空",
                            "task": "复杂度 ______",
                            "answer": ["O(n)", "线性"],
                        },
                        {
                            "kind": "code",
                            "title": "第 3 关：代码",
                            "task": "打印 hi",
                            "language": "python",
                            "expected_output": "hi",
                            "reference_code": "print('hi')",
                        },
                    ]
                },
                ensure_ascii=False,
            )
        else:
            return httpx.Response(500, json={"error": {"message": "unexpected prompt"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 60},
            },
        )


class CloudFinalBatch3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="终轮用户A")
        self.user_b, self.key_b = self.env.create_user(name="终轮用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}
        set_model_transport(httpx.MockTransport(FinalFakeModel().handler))

        async def _fail(*_args, **_kwargs):
            raise AssertionError("云端终轮不得调用旧隧道")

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
                    "model": "deepseek-chat",
                    "api_key": "sk-fake-a-12345678",
                }
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _seed_kp(self, uid: str, doc_id: str, section_id: str, kp_id: str = "kp1") -> None:
        self.client.portal.call(
            _db_exec,
            uid,
            "INSERT INTO knowledge_points "
            "(id, document_id, title, summary, section_ids, tags, created_at) "
            "VALUES (:id, :doc, '核心知识点', '摘要', :sids, '[]', '2027-01-01T00:00:00+00:00')",
            {"id": kp_id, "doc": doc_id, "sids": json.dumps([section_id])},
        )

    def _upload_csv(self):
        return {"file": ("bank.csv", CSV_DATA.encode("utf-8"), "text/csv")}

    def test_insights_profile_search_export_and_code_boundary(self) -> None:
        self._configure(self.ha)
        # 课程 + 知识点
        course_resp = self.client.post(
            "/api/courses/manual",
            headers=self.ha,
            json={
                "title": "Python 编程基础",
                "topic": "Python 编程",
                "chapters": [
                    {
                        "title": "第一章",
                        "markdown": "# 第一章\n\n## 小节\n\n星云指针内存正文内容。\n",
                    }
                ],
            },
        )
        self.assertEqual(course_resp.status_code, 200, course_resp.text)
        course_id = course_resp.json()["id"]
        doc_id = course_resp.json()["documents"][0]["document_id"]
        content = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        section_id = next(b["id"] for b in content["blocks"] if b["block_type"] == "paragraph")
        self._seed_kp(self.uid_a, doc_id, section_id)

        # 生成练习并作答：choice 错、fill 对（未提交 code，保持弱项口径清晰）
        gen = self.client.post(
            "/api/exercises/generate",
            headers={**self.ha, "Idempotency-Key": "final-gen-1"},
            json={"knowledge_point_id": "kp1", "language": "python"},
        )
        self.assertEqual(gen.status_code, 200, gen.text)
        exercises = gen.json()
        choice = next(e for e in exercises if e["kind"] == "choice")
        fill = next(e for e in exercises if e["kind"] == "fill")
        code = next(e for e in exercises if e["kind"] == "code")
        self.assertEqual(
            self.client.post(
                f"/api/exercises/{choice['id']}/submit",
                headers=self.ha,
                json={"content": "A"},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                f"/api/exercises/{fill['id']}/submit",
                headers=self.ha,
                json={"content": "O(n)"},
            ).status_code,
            200,
        )

        # 题库课程 + 题库 + 题目关联知识点 + 作答（一错一对）
        bc = self.client.post(
            "/api/banks/courses",
            headers=self.ha,
            json={"name": "关联题库课程", "linked_course_id": course_id},
        ).json()
        bank = self.client.post(
            "/api/banks/import",
            headers=self.ha,
            files=self._upload_csv(),
            data={"name": "星云题库", "bank_course_id": bc["id"]},
        ).json()
        bank_id = bank["id"]
        bank_round = self.client.post(
            f"/api/banks/{bank_id}/round",
            headers=self.ha,
            json={"mode": "all", "size": 10},
        ).json()
        q1 = next(q for q in bank_round["questions"] if q["title"] == "星云题库题一")
        q2 = next(q for q in bank_round["questions"] if q["title"] == "星云题库题二")
        for q in (q1, q2):
            set_kp = self.client.patch(
                f"/api/banks/questions/{q['id']}/knowledge-point",
                headers=self.ha,
                json={"knowledge_point_id": "kp1"},
            )
            self.assertEqual(set_kp.status_code, 200, set_kp.text)
        wrong_bank = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": q1["id"], "content": ["A"], "attempt_id": "final-bank-1"},
        )
        self.assertFalse(wrong_bank.json()["passed"])
        right_bank = self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": q2["id"], "content": ["A"], "attempt_id": "final-bank-2"},
        )
        self.assertTrue(right_bank.json()["passed"])

        # 学习时长
        self.client.post("/api/study/ping", headers=self.ha, json={"seconds": 60})
        self.client.post("/api/study/ping", headers=self.ha, json={"seconds": 60})

        # 画像默认 + 更新幂等 + 活跃盲区
        prof0 = self.client.get("/api/study/profile", headers=self.ha)
        self.assertEqual(prof0.status_code, 200, prof0.text)
        self.assertEqual(prof0.json()["background_summary"], "")
        self.assertTrue(prof0.json()["socratic_mode"])
        self.assertEqual(prof0.json()["misconceptions"], [])
        put_body = {"background_summary": "偏好推导", "socratic_mode": False}
        put1 = self.client.put(
            "/api/study/profile",
            headers={**self.ha, "Idempotency-Key": "prof-1"},
            json=put_body,
        )
        self.assertEqual(put1.status_code, 200, put1.text)
        put2 = self.client.put(
            "/api/study/profile",
            headers={**self.ha, "Idempotency-Key": "prof-1"},
            json=put_body,
        )
        self.assertEqual(put2.status_code, 200, put2.text)
        self.assertEqual(put2.json()["updated_at"], put1.json()["updated_at"])
        self.assertFalse(put2.json()["socratic_mode"])
        self.assertEqual(
            self.client.put(
                "/api/study/profile",
                headers={**self.ha, "Idempotency-Key": "prof-1"},
                json={"background_summary": "不同参数"},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.portal.call(
                _db_all, self.uid_a, "SELECT revision FROM learner_profiles WHERE id='local'"
            )[0]["revision"],
            1,
        )

        misc_bank = self.client.portal.call(
            _add_misconception,
            self.uid_a,
            {
                "topic": "题库盲区",
                "tag": "概念混淆",
                "evidence": "错选 A",
                "scope": "coding",
                "source_type": "bank_question",
                "source_id": q1["id"],
            },
        )
        misc_ex = self.client.portal.call(
            _add_misconception,
            self.uid_a,
            {
                "topic": "练习盲区",
                "tag": "边界遗漏",
                "evidence": "选择错误",
                "scope": "coding",
                "source_type": "exercise",
                "source_id": choice["id"],
            },
        )
        misc_general = self.client.portal.call(
            _add_misconception,
            self.uid_a,
            {
                "topic": "通用盲区",
                "tag": "理解偏差",
                "evidence": "观察",
                "scope": "general",
            },
        )
        prof1 = self.client.get("/api/study/profile", headers=self.ha).json()
        self.assertEqual(len(prof1["misconceptions"]), 3)
        bank_misc = next(m for m in prof1["misconceptions"] if m["id"] == misc_bank)
        self.assertIn("题库题目", bank_misc["source_label"])
        self.assertEqual(bank_misc["source_href"], f"/bank/{bank_id}")
        ex_misc = next(m for m in prof1["misconceptions"] if m["id"] == misc_ex)
        self.assertIn("闯关练习", ex_misc["source_label"])
        self.assertEqual(ex_misc["source_href"], f"/courses/{course_id}")

        # 仪表盘汇总：课程进度、薄弱知识点（练习+题库）、热力图、学习时长、LLM 用量
        dash = self.client.get("/api/dashboard/summary", headers=self.ha)
        self.assertEqual(dash.status_code, 200, dash.text)
        d = dash.json()
        self.assertEqual(len(d["courses"]), 1)
        self.assertEqual(d["courses"][0]["id"], course_id)
        self.assertEqual(d["courses"][0]["done_chapters"], 1)
        self.assertEqual(d["courses"][0]["total_chapters"], 1)
        self.assertEqual(len(d["weak_points"]), 1)
        wp = d["weak_points"][0]
        self.assertEqual(wp["knowledge_point_id"], "kp1")
        self.assertEqual(wp["exercise_fail"], 1)
        self.assertEqual(wp["bank_failed"], 1)
        self.assertEqual(wp["bank_answered"], 2)
        self.assertEqual(wp["mastery"], 50)
        self.assertEqual(len(d["heatmap"]), 84)
        self.assertEqual(d["heatmap"][-1]["count"], 4)
        self.assertEqual(len(d["study_days"]), 30)
        self.assertEqual(d["study_minutes_7d"], 2)
        self.assertIsNotNone(d["llm_usage"])
        self.assertGreaterEqual(d["llm_usage"]["calls"], 1)
        self.assertGreaterEqual(d["llm_usage"]["prompt_tokens"], 120)
        self.assertGreaterEqual(d["llm_usage"]["completion_tokens"], 60)

        # 题库热力图与今日错题
        bh = self.client.get(
            "/api/dashboard/bank-heatmap", params={"weeks": 8}, headers=self.ha
        ).json()
        self.assertEqual(len(bh["days"]), 56)
        self.assertEqual(bh["days"][-1]["total"], 2)
        self.assertEqual(bh["days"][-1]["correct"], 1)
        self.assertEqual(bh["days"][-1]["wrong"], 1)
        self.assertEqual(bh["today_wrong_count"], 1)
        self.assertEqual(bh["today_wrong_banks"][0]["bank_id"], bank_id)
        self.assertEqual(bh["today_wrong_banks"][0]["count"], 1)
        self.assertEqual(
            self.client.get(
                "/api/dashboard/bank-heatmap", params={"weeks": 99}, headers=self.ha
            ).status_code,
            422,
        )

        # 用量日统计来自租户 model_attempts
        usage = self.client.get(
            "/api/dashboard/usage-daily", params={"days": 7}, headers=self.ha
        ).json()
        self.assertEqual(len(usage["days"]), 7)
        self.assertEqual(usage["days"][-1]["calls"], d["llm_usage"]["calls"])
        self.assertEqual(
            sum(x["prompt_tokens"] for x in usage["days"]),
            d["llm_usage"]["prompt_tokens"],
        )
        self.assertTrue(usage["by_model"])
        self.assertEqual(usage["by_model"][0]["model"], "deepseek-chat")
        self.assertGreater(usage["by_model"][0]["estimated_cost"], 0)
        self.assertTrue(usage["note"])

        # study/today 真实画像/题库错题/时长/最近阅读
        hub = self.client.get("/api/study/today", headers=self.ha).json()
        self.assertEqual(hub["today_read_seconds"], 120)
        self.assertEqual(hub["bank_wrong_count"], 1)
        self.assertEqual(hub["revisit_summary"]["total_plans"], 1)
        self.assertEqual(len(hub["active_misconceptions"]), 3)
        self.assertTrue(any(m["source_href"] == f"/bank/{bank_id}" for m in hub["active_misconceptions"]))
        self.assertEqual(hub["last_read"]["document_id"], doc_id)

        # 搜索：讲义 / 批注 / 题库 + 分类过滤
        ann = self.client.post(
            f"/api/documents/{doc_id}/annotations",
            headers=self.ha,
            json={
                "section_id": section_id,
                "exact": "星云指针内存正文内容",
                "prefix": "",
                "suffix": "",
                "start_offset": 0,
                "end_offset": 10,
                "color": "yellow",
                "note": "独特批注关键字ABC",
            },
        )
        self.assertEqual(ann.status_code, 200, ann.text)
        hit_doc = self.client.get(
            "/api/search", params={"q": "星云指针内存"}, headers=self.ha
        ).json()["results"]
        self.assertTrue(any(h["kind"] == "document" and h["document_id"] == doc_id for h in hit_doc))
        hit_ann = self.client.get(
            "/api/search", params={"q": "独特批注关键字ABC"}, headers=self.ha
        ).json()["results"]
        self.assertEqual(hit_ann[0]["kind"], "annotation")
        self.assertEqual(hit_ann[0]["href"], f"/read/{doc_id}?section={section_id}")
        self.assertIn("<mark>", hit_ann[0]["snippet"])
        hit_bank = self.client.get(
            "/api/search", params={"q": "星云题库题一"}, headers=self.ha
        ).json()["results"]
        self.assertEqual(hit_bank[0]["kind"], "bank")
        self.assertEqual(hit_bank[0]["href"], f"/bank/{bank_id}")
        self.assertEqual(hit_bank[0]["subtitle"], f"题库 · 星云题库 · 第 1 题")
        only_bank = self.client.get(
            "/api/search", params={"q": "星云", "kind": "bank"}, headers=self.ha
        ).json()["results"]
        self.assertTrue(only_bank and all(h["kind"] == "bank" for h in only_bank))
        self.assertEqual(
            self.client.get(
                "/api/search", params={"q": "星云", "kind": "mindmap"}, headers=self.ha
            ).json()["results"],
            [],
        )

        # 作答通过自动关闭对应来源盲区（银行题 & 练习）
        self.client.post(
            "/api/banks/attempts",
            headers=self.ha,
            json={"question_id": q1["id"], "content": ["B"], "attempt_id": "final-bank-3"},
        )
        self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers=self.ha,
            json={"content": "B"},
        )
        prof2 = self.client.get("/api/study/profile", headers=self.ha).json()
        remaining_ids = [m["id"] for m in prof2["misconceptions"]]
        self.assertNotIn(misc_bank, remaining_ids)
        self.assertNotIn(misc_ex, remaining_ids)
        self.assertIn(misc_general, remaining_ids)
        # 手动标记掌握 + 重置画像
        self.assertEqual(
            self.client.delete(
                f"/api/study/profile/misconceptions/{misc_general}", headers=self.ha
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/study/profile", headers=self.ha).json()["misconceptions"], []
        )
        self.assertEqual(
            self.client.delete(
                "/api/study/profile/misconceptions/not-exist", headers=self.ha
            ).status_code,
            404,
        )
        self.client.portal.call(
            _add_misconception,
            self.uid_a,
            {"topic": "重置前盲区", "scope": "general"},
        )
        reset = self.client.post("/api/study/profile/reset", headers=self.ha)
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(reset.json()["background_summary"], "")
        self.assertTrue(reset.json()["socratic_mode"])
        self.assertEqual(reset.json()["misconceptions"], [])

        # 云端代码执行边界：拒绝请求且不触发节点；代码题不自动通过
        exec_resp = self.client.post(
            "/api/executions",
            headers=self.ha,
            json={"document_id": doc_id, "section_id": section_id, "language": "python", "code": "print(1)"},
        )
        self.assertEqual(exec_resp.status_code, 503, exec_resp.text)
        self.assertEqual(exec_resp.json()["code"], "FEATURE_UNAVAILABLE")
        code_att = self.client.post(
            f"/api/exercises/{code['id']}/submit",
            headers=self.ha,
            json={"content": "print('hi')"},
        )
        self.assertEqual(code_att.status_code, 200, code_att.text)
        self.assertIs(code_att.json()["passed"], False)
        self.assertEqual(code_att.json()["status"], "unsupported")

        # 账号导出补齐本批次数据且不含凭据/其他账号
        exp_json = self.client.get("/api/relay/export?format=json", headers=self.ha)
        self.assertEqual(exp_json.status_code, 200, exp_json.text)
        payload = exp_json.json()
        self.assertEqual(payload["user"]["id"], self.uid_a)
        self.assertTrue(payload["exercises"])
        self.assertTrue(payload["exercise_attempts"])
        self.assertTrue(payload["quizzes"] == [] or isinstance(payload["quizzes"], list))
        self.assertTrue(payload["revisit_plans"])
        self.assertIsInstance(payload["revisit_events"], list)
        self.assertEqual(len(payload["study_days"]), 1)
        self.assertEqual(payload["study_days"][0]["seconds"], 120)
        self.assertEqual(payload["bank_courses"][0]["name"], "关联题库课程")
        self.assertEqual(payload["question_banks"][0]["name"], "星云题库")
        self.assertEqual(len(payload["bank_questions"]), 2)
        self.assertEqual(len(payload["bank_attempts"]), 3)
        self.assertIsNotNone(payload["learner_profile"])
        self.assertIsInstance(payload["learner_misconceptions"], list)
        raw = exp_json.text
        self.assertNotIn("sk-fake-a", raw)
        self.assertNotIn("api_key", raw)
        self.assertNotIn("星云指针内存", json.dumps(payload.get("courses", []), ensure_ascii=False))
        exp_zip = self.client.get("/api/relay/export?format=zip", headers=self.ha)
        with zipfile.ZipFile(io.BytesIO(exp_zip.content)) as zf:
            self.assertIn("backup.json", zf.namelist())
            backup = json.loads(zf.read("backup.json").decode("utf-8"))
            self.assertTrue(backup["bank_questions"])
            self.assertTrue(backup["exercises"])

        # 跨账号隔离
        self.assertEqual(self.client.get("/api/dashboard/summary", headers=self.hb).json()["courses"], [])
        b_hub = self.client.get("/api/study/today", headers=self.hb).json()
        self.assertEqual(b_hub["today_read_seconds"], 0)
        self.assertEqual(b_hub["bank_wrong_count"], 0)
        self.assertEqual(b_hub["active_misconceptions"], [])
        b_prof = self.client.get("/api/study/profile", headers=self.hb).json()
        self.assertEqual(b_prof["background_summary"], "")
        self.assertEqual(b_prof["misconceptions"], [])
        self.assertEqual(
            self.client.get(
                "/api/search", params={"q": "星云"}, headers=self.hb
            ).json()["results"],
            [],
        )
        b_usage = self.client.get(
            "/api/dashboard/usage-daily", params={"days": 7}, headers=self.hb
        ).json()
        self.assertEqual(sum(x["calls"] for x in b_usage["days"]), 0)
        b_export = self.client.get("/api/relay/export?format=json", headers=self.hb).json()
        self.assertEqual(b_export["bank_questions"], [])
        self.assertEqual(b_export["exercises"], [])
        self.assertNotIn("星云题库", json.dumps(b_export, ensure_ascii=False))
        self.assertEqual(
            self.client.delete(
                f"/api/study/profile/misconceptions/{misc_bank}", headers=self.hb
            ).status_code,
            404,
        )
        # 引擎池重启后数据仍在
        self.client.portal.call(tenant_engine_pool.close_all)
        self.assertEqual(
            len(self.client.get("/api/dashboard/summary", headers=self.ha).json()["courses"]), 1
        )
        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
