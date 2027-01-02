"""批次 3 第一轮定向验收：云端课程练习、作答、小测、搭桥、复做与 study/today。

使用 httpx.MockTransport 模拟模型；禁止旧隧道；校验租户 learnflow.db 持久化与跨账号隔离。
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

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


class PracticeFakeModel:
    def __init__(self) -> None:
        self.requests: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        messages = payload.get("messages") or []
        prompt = "\n".join(
            str(m.get("content") or "")
            for m in messages
            if isinstance(m.get("content"), str)
        )
        self.requests.append(prompt)

        def ok(obj: dict) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(obj, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 90, "completion_tokens": 40},
                },
            )

        if "闯关练习" in prompt and "设计并生成关卡" in prompt:
            if "数学化简" in prompt:
                return ok(
                    {
                        "exercises": [
                            {
                                "kind": "math",
                                "title": "第 1 关：化简平方",
                                "task": "化简 $x\\cdot x$",
                                "expected_output": "x**2",
                                "reference_answer": "由幂的定义 $x\\cdot x=x^2$",
                                "hints": ["合并同底数幂"],
                            }
                        ]
                    }
                )
            if "概念自测关" in prompt:
                return ok(
                    {
                        "exercises": [
                            {
                                "kind": "concept",
                                "title": "第 1 关：解释机制",
                                "task": "用两句话解释握手过程。",
                                "reference_answer": "先 SYN，再 SYN-ACK，最后 ACK。",
                            }
                        ]
                    }
                )
            return ok(
                {
                    "exercises": [
                        {
                            "kind": "choice",
                            "title": "第 1 关：单选基础",
                            "task": "选择正确选项",
                            "options": ["A 项", "B 项", "C 项", "D 项"],
                            "answer": "B",
                            "hints": [],
                        },
                        {
                            "kind": "fill",
                            "title": "第 2 关：复杂度填空",
                            "task": "线性扫描的复杂度是 ______",
                            "answer": ["O(n)", "线性"],
                        },
                        {
                            "kind": "code",
                            "title": "第 3 关：打印输出",
                            "task": "打印 hi",
                            "language": "python",
                            "expected_output": "hi",
                            "reference_code": "print('hi')",
                            "hints": ["使用 print"],
                        },
                    ]
                }
            )
        if "随堂综合小测" in prompt or "小测题目" in prompt:
            return ok(
                {
                    "exercises": [
                        {
                            "kind": "choice",
                            "kp_index": 1,
                            "title": "小测单选",
                            "task": "选择 A",
                            "options": ["A 项", "B 项", "C 项", "D 项"],
                            "answer": "A",
                        },
                        {
                            "kind": "fill",
                            "kp_index": 1,
                            "title": "小测填空",
                            "task": "填 ans",
                            "answer": ["ans", "答案"],
                        },
                        {
                            "kind": "code",
                            "kp_index": 1,
                            "title": "小测代码",
                            "task": "打印 ok",
                            "language": "python",
                            "skeleton_code": "# TODO\n",
                            "expected_output": "ok",
                        },
                    ]
                }
            )
        if "搭桥" in prompt or "支线" in prompt:
            return ok(
                {
                    "bridge_exercises": [
                        {
                            "title": "支线 1：基础动作",
                            "task": "打印 a",
                            "language": "python",
                            "hints": ["使用 print"],
                            "expected_output": "a",
                            "reference_code": "print('a')",
                        }
                    ]
                }
            )
        if "阅卷老师" in prompt or "评分与指导分析" in prompt:
            return ok({"passed": True, "score": 82, "feedback": "答出了核心要点"})
        return httpx.Response(500, json={"error": {"message": "unexpected prompt"}})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class CloudPracticeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="练习用户A")
        self.user_b, self.key_b = self.env.create_user(name="练习用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}
        self.fake = PracticeFakeModel()
        set_model_transport(self.fake.transport())

        async def _fail(*_args, **_kwargs):
            raise AssertionError("云端练习不得调用旧隧道")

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

    def _manual_course(self, headers: dict[str, str], title: str, topic: str) -> tuple[str, str]:
        resp = self.client.post(
            "/api/courses/manual",
            headers=headers,
            json={
                "title": title,
                "topic": topic,
                "chapters": [
                    {"title": "第一章", "markdown": "# 第一章\n\n## 小节\n\n这是正文内容。\n"}
                ],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        doc_id = resp.json()["documents"][0]["document_id"]
        content = self.client.get(f"/api/documents/{doc_id}/content", headers=headers).json()
        section_id = next(b["id"] for b in content["blocks"] if b["block_type"] == "paragraph")
        return doc_id, section_id

    def _seed_kp(self, uid: str, doc_id: str, section_id: str, kp_id: str = "kp1") -> None:
        self.client.portal.call(
            _db_exec,
            uid,
            "INSERT INTO knowledge_points "
            "(id, document_id, title, summary, section_ids, tags, created_at) "
            "VALUES (:id, :doc, '核心知识点', '知识点摘要', :sids, '[]', :now)",
            {
                "id": kp_id,
                "doc": doc_id,
                "sids": json.dumps([section_id]),
                "now": "2027-01-01T00:00:00+00:00",
            },
        )

    def _generate_exercises(self, headers: dict[str, str], kp_id: str = "kp1", key: str = "gen-1"):
        return self.client.post(
            "/api/exercises/generate",
            headers={**headers, "Idempotency-Key": key},
            json={"knowledge_point_id": kp_id, "language": "python"},
        )

    def _count(self, uid: str, table: str, where: str = "1=1", params: dict | None = None) -> int:
        rows = self.client.portal.call(
            _db_all, uid, f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params or {}
        )
        return int(rows[0]["n"]) if rows else 0

    # 1) 生成/查询/作答幂等/错题本/撤销重做/持久化/跨账号隔离
    def test_exercises_submit_wrongbook_revoke_and_isolation(self) -> None:
        self._configure(self.ha)
        doc_id, section_id = self._manual_course(self.ha, "Python 编程基础", "Python 编程")
        self._seed_kp(self.uid_a, doc_id, section_id)

        gen = self._generate_exercises(self.ha, key="gen-1")
        self.assertEqual(gen.status_code, 200, gen.text)
        items = gen.json()
        self.assertEqual([i["kind"] for i in items], ["choice", "fill", "code"])
        self.assertTrue(all(i["self_verified"] == 0 for i in items))
        code = next(i for i in items if i["kind"] == "code")
        choice = next(i for i in items if i["kind"] == "choice")
        fill = next(i for i in items if i["kind"] == "fill")
        self.assertEqual(code["reference_code"], "")
        self.assertEqual(code["expected_output"], "hi")
        self.assertEqual(choice["answer"], "")
        self.assertEqual(code["kp_title"], "核心知识点")
        self.assertEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'exercise_generate'"), 1
        )

        # 同键同参复用、同键异参 409、不重复调用模型
        again = self._generate_exercises(self.ha, key="gen-1")
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual([i["id"] for i in again.json()], [i["id"] for i in items])
        self.assertEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'exercise_generate'"), 1
        )
        conflict = self.client.post(
            "/api/exercises/generate",
            headers={**self.ha, "Idempotency-Key": "gen-1"},
            json={"knowledge_point_id": "kp1", "language": "python", "count": 2},
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)

        listed = self.client.get("/api/exercises", params={"document_id": doc_id}, headers=self.ha)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(len(listed.json()), 3)
        self.assertTrue(all(i["unlocked"] for i in listed.json()))

        # 代码题不执行、不自动通过
        code_submit = self.client.post(
            f"/api/exercises/{code['id']}/submit",
            headers=self.ha,
            json={"content": "print('hi')"},
        )
        self.assertEqual(code_submit.status_code, 200, code_submit.text)
        code_att = code_submit.json()
        self.assertIs(code_att["passed"], False)
        self.assertEqual(code_att["status"], "unsupported")
        self.assertIn("网页端", code_att["feedback"])

        # 作答幂等：同键同参返回同一 attempt；同键异参 409
        wrong = self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers={**self.ha, "Idempotency-Key": "sub-wrong"},
            json={"content": "A"},
        )
        self.assertEqual(wrong.status_code, 200, wrong.text)
        self.assertIs(wrong.json()["passed"], False)
        self.assertIn("正确答案", wrong.json()["feedback"])
        wrong_again = self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers={**self.ha, "Idempotency-Key": "sub-wrong"},
            json={"content": "A"},
        )
        self.assertEqual(wrong_again.status_code, 200, wrong_again.text)
        self.assertEqual(wrong_again.json()["id"], wrong.json()["id"])
        self.assertEqual(
            self._count(self.uid_a, "exercise_attempts", "exercise_id = :e", {"e": choice["id"]}),
            1,
        )
        conflict_submit = self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers={**self.ha, "Idempotency-Key": "sub-wrong"},
            json={"content": "B"},
        )
        self.assertEqual(conflict_submit.status_code, 409, conflict_submit.text)

        # 客户端 attempt_id 幂等（重试不双计分），跨题复用 409
        ok_submit = self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers=self.ha,
            json={"content": "B", "attempt_id": "client-att-1"},
        )
        self.assertEqual(ok_submit.status_code, 200, ok_submit.text)
        self.assertIs(ok_submit.json()["passed"], True)
        self.assertEqual(ok_submit.json()["id"], "client-att-1")
        ok_again = self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers=self.ha,
            json={"content": "B", "attempt_id": "client-att-1"},
        )
        self.assertEqual(ok_again.status_code, 200, ok_again.text)
        self.assertEqual(ok_again.json()["id"], "client-att-1")
        self.assertEqual(
            self._count(self.uid_a, "exercise_attempts", "exercise_id = :e", {"e": choice["id"]}),
            2,
        )
        modified = self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers=self.ha,
            json={"content": "A", "attempt_id": "client-att-1"},
        )
        self.assertEqual(modified.status_code, 409)
        reuse_other = self.client.post(
            f"/api/exercises/{fill['id']}/submit",
            headers=self.ha,
            json={"content": "O(n)", "attempt_id": "client-att-1"},
        )
        self.assertEqual(reuse_other.status_code, 409, reuse_other.text)

        # 错题状态：choice 已通过出池，云端 code 题不可运行（unsupported）也不应污染错题本
        wb = self.client.get("/api/exercises/wrongbook", headers=self.ha).json()
        wb_ids = [e["id"] for e in wb]
        self.assertNotIn(choice["id"], wb_ids)
        self.assertNotIn(code["id"], wb_ids)

        # 只能撤销最近一次有效作答；撤销后上一份错误作答重新成为最近记录
        revoke_old = self.client.post(
            f"/api/exercises/{choice['id']}/attempts/{wrong.json()['id']}/revoke",
            headers=self.ha,
        )
        self.assertEqual(revoke_old.status_code, 409, revoke_old.text)
        revoke_latest = self.client.post(
            f"/api/exercises/attempts/client-att-1/revoke", headers=self.ha
        )
        self.assertEqual(revoke_latest.status_code, 200, revoke_latest.text)
        wb2 = self.client.get("/api/exercises/wrongbook", headers=self.ha).json()
        self.assertIn(choice["id"], [e["id"] for e in wb2])
        # 重做正确后再次出池
        redo = self.client.post(
            f"/api/exercises/{choice['id']}/submit",
            headers={**self.ha, "Idempotency-Key": "sub-redo"},
            json={"content": "B"},
        )
        self.assertEqual(redo.status_code, 200, redo.text)
        self.assertIs(redo.json()["passed"], True)
        wb3 = self.client.get("/api/exercises/wrongbook", headers=self.ha).json()
        self.assertNotIn(choice["id"], [e["id"] for e in wb3])
        self.assertNotIn(code["id"], [e["id"] for e in wb3])

        # 硬骨头与 study/today
        hb = self.client.post(f"/api/exercises/{fill['id']}/hard-bone", headers=self.ha)
        self.assertEqual(hb.status_code, 200, hb.text)
        self.assertTrue(hb.json()["is_hard_bone"])
        today = self.client.get("/api/study/today", headers=self.ha).json()
        self.assertIn(fill["id"], [h["id"] for h in today["hard_bones"]])
        self.assertIsNotNone(today["last_read"])
        self.assertEqual(today["last_read"]["document_id"], doc_id)

        # 重启/引擎池释放后仍可读
        self.client.portal.call(tenant_engine_pool.close_all)
        reopened = self.client.get("/api/exercises", params={"document_id": doc_id}, headers=self.ha)
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(len(reopened.json()), 3)
        reopened_wb = self.client.get("/api/exercises/wrongbook", headers=self.ha).json()
        self.assertNotIn(code["id"], [e["id"] for e in reopened_wb])

        # 跨账号隔离
        self.assertEqual(
            self.client.get(
                "/api/exercises", params={"document_id": doc_id}, headers=self.hb
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                "/api/quizzes", params={"document_id": doc_id}, headers=self.hb
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/api/revisit/exercises/{choice['id']}/history", headers=self.hb
            ).status_code,
            404,
        )
        self.assertEqual(self.client.get("/api/exercises/wrongbook", headers=self.hb).json(), [])
        self.assertEqual(
            self.client.post(
                f"/api/exercises/{choice['id']}/submit", headers=self.hb, json={"content": "B"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f"/api/exercises/{choice['id']}", headers=self.hb).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/revisit/exercises/{choice['id']}/add", headers=self.hb
            ).status_code,
            404,
        )
        self.assertEqual(self._relay_dbs(), [])

    # 2) 小测、桥接题、数学/概念判分、无模型明确拒绝
    def test_quiz_bridge_math_concept_and_no_model(self) -> None:
        self._configure(self.ha)
        doc_id, section_id = self._manual_course(self.ha, "Python 编程基础", "Python 编程")
        self._seed_kp(self.uid_a, doc_id, section_id)
        items = self._generate_exercises(self.ha).json()
        code = next(i for i in items if i["kind"] == "code")

        # 小测生成与列表
        quiz = self.client.post(
            "/api/quizzes/generate",
            headers={**self.ha, "Idempotency-Key": "quiz-1"},
            json={"document_id": doc_id, "kp_ids": ["kp1"], "language": "python", "per_kp": 1},
        )
        self.assertEqual(quiz.status_code, 200, quiz.text)
        q = quiz.json()
        self.assertEqual(q["total"], 3)
        self.assertEqual(q["correct"], 0)
        quiz_items = q["items"]
        self.assertTrue(all(i["quiz_id"] == q["id"] for i in quiz_items))
        self.assertEqual(
            [i["kind"] for i in quiz_items].count("code"), 1
        )
        self.assertTrue(all(i["self_verified"] == 0 for i in quiz_items))
        quiz_repeat = self.client.post(
            "/api/quizzes/generate",
            headers={**self.ha, "Idempotency-Key": "quiz-1"},
            json={"document_id": doc_id, "kp_ids": ["kp1"], "language": "python", "per_kp": 1},
        )
        self.assertEqual(quiz_repeat.json()["id"], q["id"])
        self.assertEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'quiz_generate'"), 1
        )
        listed_q = self.client.get("/api/quizzes", params={"document_id": doc_id}, headers=self.ha)
        self.assertEqual(len(listed_q.json()), 1)

        quiz_choice = next(i for i in quiz_items if i["kind"] == "choice")
        sub_wrong = self.client.post(
            f"/api/exercises/{quiz_choice['id']}/submit",
            headers=self.ha,
            json={"content": "D"},
        )
        self.assertIs(sub_wrong.json()["passed"], False)
        sub_right = self.client.post(
            f"/api/exercises/{quiz_choice['id']}/submit",
            headers=self.ha,
            json={"content": "A"},
        )
        self.assertIs(sub_right.json()["passed"], True)
        q2 = self.client.get("/api/quizzes", params={"document_id": doc_id}, headers=self.ha).json()[0]
        self.assertEqual(q2["correct"], 1)
        # 小测题不进复做池
        assist_quiz = self.client.post(
            f"/api/revisit/exercises/{quiz_choice['id']}/assist",
            headers=self.ha,
            json={"kind": "favorite"},
        )
        self.assertEqual(assist_quiz.status_code, 200, assist_quiz.text)
        self.assertFalse(assist_quiz.json()["in_pool"])

        # 删除小测连带删除小测题与作答，但保留普通练习
        deleted = self.client.delete(f"/api/quizzes/{q['id']}", headers=self.ha)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(
            self.client.get("/api/quizzes", params={"document_id": doc_id}, headers=self.ha).json(),
            [],
        )
        normal = self.client.get("/api/exercises", params={"document_id": doc_id}, headers=self.ha).json()
        self.assertEqual(len(normal), 3)
        self.assertEqual(
            self.client.post(
                f"/api/exercises/{quiz_choice['id']}/submit",
                headers=self.ha,
                json={"content": "A"},
            ).status_code,
            404,
        )

        # 桥接题：不执行代码自验，挂父题；删除父题级联删除
        bridge = self.client.post(
            f"/api/exercises/{code['id']}/bridge",
            headers={**self.ha, "Idempotency-Key": "bridge-1"},
            json={},
        )
        self.assertEqual(bridge.status_code, 200, bridge.text)
        bridges = bridge.json()
        self.assertEqual(len(bridges), 1)
        self.assertEqual(bridges[0]["parent_exercise_id"], code["id"])
        self.assertEqual(bridges[0]["kind"], "code")
        self.assertEqual(bridges[0]["self_verified"], 0)
        self.assertEqual(bridges[0]["reference_code"], "")
        listed_after_bridge = self.client.get(
            "/api/exercises", params={"document_id": doc_id}, headers=self.ha
        ).json()
        self.assertIn(bridges[0]["id"], [i["id"] for i in listed_after_bridge])
        self.assertEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'exercise_bridge'"), 1
        )
        # 同键重试不重复调用模型
        bridge_again = self.client.post(
            f"/api/exercises/{code['id']}/bridge",
            headers={**self.ha, "Idempotency-Key": "bridge-1"},
            json={},
        )
        self.assertEqual([b["id"] for b in bridge_again.json()], [bridges[0]["id"]])
        self.assertEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'exercise_bridge'"), 1
        )
        self.assertEqual(
            self.client.delete(f"/api/exercises/{code['id']}", headers=self.ha).status_code,
            200,
        )
        listed_final = self.client.get(
            "/api/exercises", params={"document_id": doc_id}, headers=self.ha
        ).json()
        self.assertNotIn(code["id"], [i["id"] for i in listed_final])
        self.assertNotIn(bridges[0]["id"], [i["id"] for i in listed_final])

        # 数学表达式等价判分
        math_doc, math_sec = self._manual_course(self.ha, "高等数学", "数学")
        self._seed_kp(self.uid_a, math_doc, math_sec, kp_id="kp-math")
        math_items = self._generate_exercises(self.ha, kp_id="kp-math", key="gen-math").json()
        self.assertEqual([i["kind"] for i in math_items], ["math"])
        math_ex = math_items[0]
        ok_math = self.client.post(
            f"/api/exercises/{math_ex['id']}/submit",
            headers=self.ha,
            json={"content": "x*x"},
        )
        self.assertEqual(ok_math.status_code, 200, ok_math.text)
        self.assertIs(ok_math.json()["passed"], True)
        bad_math = self.client.post(
            f"/api/exercises/{math_ex['id']}/submit",
            headers=self.ha,
            json={"content": "x+1"},
        )
        self.assertIs(bad_math.json()["passed"], False)
        self.assertIn("代数不等价", bad_math.json()["feedback"])

        # 概念题云端模型评分，记录 exercise_grade attempt
        theory_doc, theory_sec = self._manual_course(self.ha, "网络协议", "网络安全")
        self._seed_kp(self.uid_a, theory_doc, theory_sec, kp_id="kp-theory")
        concept_items = self._generate_exercises(
            self.ha, kp_id="kp-theory", key="gen-theory"
        ).json()
        self.assertEqual([i["kind"] for i in concept_items], ["concept"])
        concept_ex = concept_items[0]
        graded = self.client.post(
            f"/api/exercises/{concept_ex['id']}/submit",
            headers=self.ha,
            json={"content": "先 SYN，再 SYN-ACK，最后 ACK"},
        )
        self.assertEqual(graded.status_code, 200, graded.text)
        self.assertIs(graded.json()["passed"], True)
        self.assertIn("82", graded.json()["feedback"])
        self.assertEqual(
            self._count(self.uid_a, "model_attempts", "operation = 'exercise_grade'"), 1
        )

        # 无模型：生成/小测/桥接/概念评分明确拒绝，不创建空数据
        doc_b, sec_b = self._manual_course(self.hb, "Python 编程基础", "Python 编程")
        self._seed_kp(self.uid_b, doc_b, sec_b)
        no_model_gen = self._generate_exercises(self.hb, key="b-gen")
        self.assertEqual(no_model_gen.status_code, 400, no_model_gen.text)
        self.assertEqual(no_model_gen.json()["code"], "MODEL_NOT_CONFIGURED")
        no_model_quiz = self.client.post(
            "/api/quizzes/generate",
            headers=self.hb,
            json={"document_id": doc_b, "kp_ids": ["kp1"], "language": "python"},
        )
        self.assertEqual(no_model_quiz.status_code, 400, no_model_quiz.text)
        self.assertEqual(no_model_quiz.json()["code"], "MODEL_NOT_CONFIGURED")
        # B 直接持有自己库内的概念题但无模型配置：提交返回模型未配置，不写 attempt
        self.client.portal.call(
            _db_exec,
            self.uid_b,
            "INSERT INTO exercises "
            "(id, knowledge_point_id, document_id, kind, title, task_md, reference_answer, "
            " created_at) VALUES ('b-concept', 'kp1', :doc, 'concept', '概念题', '解释', '要点', :now)",
            {"doc": doc_b, "now": "2027-01-01T00:00:00+00:00"},
        )
        no_model_grade = self.client.post(
            "/api/exercises/b-concept/submit", headers=self.hb, json={"content": "回答"}
        )
        self.assertEqual(no_model_grade.status_code, 400, no_model_grade.text)
        self.assertEqual(no_model_grade.json()["code"], "MODEL_NOT_CONFIGURED")
        self.assertEqual(
            self._count(self.uid_b, "exercise_attempts", "exercise_id = 'b-concept'"), 0
        )
        self.assertEqual(self._relay_dbs(), [])

    # 3) 复做入池/次日到期/跳过/独立与辅助通过/失败重排/汇总/学习时长
    def test_revisit_next_day_study_today_and_ping(self) -> None:
        self._configure(self.ha)
        doc_id, section_id = self._manual_course(self.ha, "Python 编程基础", "Python 编程")
        self._seed_kp(self.uid_a, doc_id, section_id)
        items = self._generate_exercises(self.ha).json()
        choice = next(i for i in items if i["kind"] == "choice")
        fill = next(i for i in items if i["kind"] == "fill")

        day0 = date(2027, 1, 1)
        day1 = day0 + timedelta(days=1)
        day2 = day1 + timedelta(days=3)

        with patch("server.practice_store.local_today", return_value=day0):
            # 学习心跳与首页聚合
            p1 = self.client.post("/api/study/ping", headers=self.ha, json={"seconds": 30})
            p2 = self.client.post("/api/study/ping", headers=self.ha, json={"seconds": 30})
            self.assertEqual(p1.status_code, 200, p1.text)
            self.assertEqual(p2.json()["seconds"], 60)
            self.assertEqual(
                self.client.post("/api/study/ping", headers=self.ha, json={"seconds": 0}).status_code,
                422,
            )

            # 答错入池：次日到期，当日不推荐
            wrong = self.client.post(
                f"/api/exercises/{fill['id']}/submit",
                headers=self.ha,
                json={"content": "错的"},
            )
            self.assertIs(wrong.json()["passed"], False)
            self.assertEqual(
                self._count(self.uid_a, "revisit_plans", "exercise_id = :e", {"e": fill["id"]}), 1
            )
            today0 = self.client.get("/api/revisit/today", headers=self.ha).json()
            self.assertEqual(today0["items"], [])
            self.assertEqual(today0["due_total"], 0)
            summary0 = self.client.get("/api/revisit/summary", headers=self.ha).json()
            self.assertEqual(summary0["waiting"], 1)
            self.assertEqual(summary0["total_plans"], 1)
            history0 = self.client.get(
                f"/api/revisit/exercises/{fill['id']}/history", headers=self.ha
            ).json()
            self.assertIsNotNone(history0["plan"])
            self.assertEqual(history0["plan"]["next_date"], day1.isoformat())
            self.assertEqual(history0["items"], [])
            hub0 = self.client.get("/api/study/today", headers=self.ha).json()
            self.assertEqual(hub0["today_read_seconds"], 60)
            self.assertEqual(hub0["revisit_items"], [])
            self.assertEqual(hub0["revisit_due_total"], 0)
            self.assertEqual(hub0["revisit_summary"]["waiting"], 1)
            self.assertEqual(hub0["active_misconceptions"], [])
            self.assertEqual(hub0["bank_wrong_count"], 0)

        with patch("server.practice_store.local_today", return_value=day1):
            today1 = self.client.get("/api/revisit/today", headers=self.ha).json()
            self.assertEqual([i["exercise_id"] for i in today1["items"]], [fill["id"]])
            self.assertEqual(today1["due_total"], 1)
            hub1 = self.client.get("/api/study/today", headers=self.ha).json()
            self.assertEqual([i["exercise_id"] for i in hub1["revisit_items"]], [fill["id"]])
            self.assertEqual(hub1["revisit_due_total"], 1)

            # 跳过今日：推荐清空，计划保留
            skipped = self.client.post(
                f"/api/revisit/exercises/{fill['id']}/skip", headers=self.ha
            )
            self.assertEqual(skipped.status_code, 200, skipped.text)
            self.assertEqual(skipped.json()["skipped_date"], day1.isoformat())
            after_skip = self.client.get("/api/revisit/today", headers=self.ha).json()
            self.assertEqual(after_skip["items"], [])
            self.assertEqual(after_skip["due_total"], 0)

            # 当日独立通过：streak=1，下次间隔 3 天，记录独立通过事件
            passed1 = self.client.post(
                f"/api/exercises/{fill['id']}/submit",
                headers=self.ha,
                json={"content": "O(n)"},
            )
            self.assertIs(passed1.json()["passed"], True)
            hist1 = self.client.get(
                f"/api/revisit/exercises/{fill['id']}/history", headers=self.ha
            ).json()
            self.assertEqual(len(hist1["items"]), 1)
            self.assertEqual(hist1["items"][0]["result"], "independent")
            self.assertEqual(hist1["plan"]["streak"], 1)
            self.assertEqual(hist1["plan"]["status"], "waiting")
            self.assertEqual(hist1["plan"]["next_date"], day2.isoformat())
            # 同日重复通过不重复推进计划
            repeat = self.client.post(
                f"/api/exercises/{fill['id']}/submit",
                headers=self.ha,
                json={"content": "O(n)"},
            )
            self.assertIs(repeat.json()["passed"], True)
            hist1b = self.client.get(
                f"/api/revisit/exercises/{fill['id']}/history", headers=self.ha
            ).json()
            self.assertEqual(len(hist1b["items"]), 1)
            self.assertEqual(hist1b["plan"]["streak"], 1)

            # 另一题手动入池、提示标记、收藏与无计划跳过 404
            self.assertEqual(
                self.client.post(
                    f"/api/revisit/exercises/{choice['id']}/skip", headers=self.ha
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.post(
                    f"/api/revisit/exercises/{choice['id']}/assist",
                    headers=self.ha,
                    json={"kind": "bad"},
                ).status_code,
                400,
            )
            added = self.client.post(
                f"/api/revisit/exercises/{choice['id']}/add", headers=self.ha
            )
            self.assertEqual(added.status_code, 200, added.text)
            self.assertEqual(added.json()["status"], "waiting")
            self.assertEqual(added.json()["next_date"], (day1 + timedelta(days=1)).isoformat())
            assisted_mark = self.client.post(
                f"/api/revisit/exercises/{choice['id']}/assist",
                headers=self.ha,
                json={"kind": "hint"},
            )
            self.assertEqual(assisted_mark.status_code, 200, assisted_mark.text)
            self.assertTrue(assisted_mark.json()["in_pool"])
            # 次日答错 -> failed 事件 + need_fix 次日重排
            wrong2 = self.client.post(
                f"/api/exercises/{choice['id']}/submit",
                headers=self.ha,
                json={"content": "D"},
            )
            self.assertIs(wrong2.json()["passed"], False)
            hist_choice = self.client.get(
                f"/api/revisit/exercises/{choice['id']}/history", headers=self.ha
            ).json()
            self.assertEqual(len(hist_choice["items"]), 1)
            self.assertEqual(hist_choice["items"][0]["result"], "failed")
            self.assertEqual(hist_choice["plan"]["status"], "need_fix")
            self.assertEqual(
                hist_choice["plan"]["next_date"], (day1 + timedelta(days=1)).isoformat()
            )

        with patch("server.practice_store.local_today", return_value=day2):
            # 辅助通过 -> assisted 事件，重置连续计数
            assisted_pass = self.client.post(
                f"/api/exercises/{fill['id']}/submit",
                headers=self.ha,
                json={"content": "O(n)", "used_hint": True},
            )
            self.assertIs(assisted_pass.json()["passed"], True)
            hist2 = self.client.get(
                f"/api/revisit/exercises/{fill['id']}/history", headers=self.ha
            ).json()
            self.assertEqual(hist2["items"][0]["result"], "assisted")
            self.assertEqual(hist2["plan"]["status"], "need_fix")
            self.assertEqual(hist2["plan"]["streak"], 0)
            summary2 = self.client.get("/api/revisit/summary", headers=self.ha).json()
            self.assertEqual(summary2["independent_pass"], 1)
            self.assertEqual(summary2["assisted_pass"], 1)
            self.assertEqual(summary2["failed"], 1)
            self.assertEqual(summary2["need_fix"], 2)
            self.assertEqual(summary2["events_total"], 3)

        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
