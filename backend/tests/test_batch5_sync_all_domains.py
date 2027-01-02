"""批次 5 后续：全部同步域双端真实联调（含父记录、自然键归并、作答去重、相反顺序收敛、二次零重复）。"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import httpx  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from backend.tests.test_batch5_sync_integration import (  # noqa: E402
    ACCOUNT_KEY,
    ADMIN_TOKEN,
    RealServerProcess,
    _free_port,
    _reset_local_state,
)

from app.core.config import settings  # noqa: E402
from app.core.db import async_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.services import desktop_auth  # noqa: E402
from app.services.desktop_auth import DESKTOP_ADMIN_HEADER, DESKTOP_ADMIN_TOKEN_ENV  # noqa: E402
from app.services.relay.client import relay_client  # noqa: E402
from app.services.relay.sync_store import apply_local_entity  # noqa: E402

T1 = "2026-01-01T00:00:01+00:00"
T2 = "2026-01-01T00:00:02+00:00"

SEED_ORDER = (
    "knowledge_points",
    "quizzes",
    "exercises",
    "exercise_attempts",
    "revisit_plans",
    "revisit_events",
    "bank_courses",
    "question_banks",
    "bank_questions",
    "bank_attempts",
    "conversations",
    "messages",
    "learner_profiles",
    "learner_misconceptions",
)

SERVER_TABLES = {
    "knowledge_points": "knowledge_points",
    "quizzes": "quizzes",
    "exercises": "exercises",
    "exercise_attempts": "exercise_attempts",
    "revisit_plans": "revisit_plans",
    "revisit_events": "revisit_events",
    "bank_courses": "bank_courses",
    "question_banks": "question_banks",
    "bank_questions": "bank_questions",
    "bank_attempts": "bank_attempts",
    "conversations": "conversations",
    "messages": "messages",
    "learner_profiles": "learner_profiles",
    "learner_misconceptions": "learner_misconceptions",
}


def _side_payloads(prefix: str, course_id: str, doc_id: str) -> dict[str, list[dict[str, Any]]]:
    """构造一侧的全域数据；a/b 两侧使用相同自然键制造确定性归并场景。"""
    is_a = prefix == "a"
    ts = T1 if is_a else T2
    kp = f"kp_{prefix}"
    quiz = f"quiz_{prefix}"
    ex = f"ex_{prefix}"
    bank = f"bank_{prefix}"
    bank_course = f"bc_{prefix}"
    sq = f"sq_{prefix}"
    conv = f"conv_{prefix}"
    mis = f"mis_{prefix}"
    payloads: dict[str, list[dict[str, Any]]] = {
        "knowledge_points": [
            {
                "id": kp,
                "document_id": doc_id,
                "title": f"知识点{prefix}",
                "summary": f"摘要{prefix}",
                "section_ids": "[]",
                "tags": "[]",
                "created_at": ts,
            }
        ],
        "quizzes": [
            {
                "id": quiz,
                "document_id": doc_id,
                "course_id": course_id,
                "kp_ids": json.dumps([kp], ensure_ascii=False),
                "title": f"小测{prefix}",
                "created_at": ts,
            }
        ],
        "exercises": [
            {
                "id": ex,
                "knowledge_point_id": kp,
                "document_id": doc_id,
                "kind": "concept",
                "title": f"练习{prefix}",
                "task_md": f"题干{prefix}",
                "language": "",
                "skeleton_code": "",
                "expected_output": "",
                "reference_answer": "参考答案",
                "options": "",
                "answer": "",
                "quiz_id": quiz,
                "order_index": 1,
                "hints": "[]",
                "reference_code": "",
                "is_hard_bone": False,
                "parent_exercise_id": "",
                "self_verified": 0,
                "teaching_files": "[]",
                "created_at": ts,
            }
        ],
        "exercise_attempts": [
            {
                "id": f"exatt_{prefix}",
                "exercise_id": ex,
                "content": f"作答{prefix}",
                "status": "graded",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "duration_ms": None,
                "passed": True if is_a else False,
                "is_doubtful": False,
                "feedback": f"反馈{prefix}",
                "created_at": ts,
                "is_revoked": False,
                "updated_at": ts,
            },
            # 同一作答 ID 两端重复：按新者胜去重，不应冲突或双计
            {
                "id": "exatt_same",
                "exercise_id": ex,
                "content": "重复作答A" if is_a else "重复作答B",
                "status": "graded",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "duration_ms": None,
                "passed": is_a,
                "is_doubtful": False,
                "feedback": "旧" if is_a else "新",
                "created_at": ts,
                "is_revoked": False,
                "updated_at": T1 if is_a else T2,
            },
        ],
        "revisit_plans": [
            {
                "id": f"plan_{prefix}",
                "exercise_id": ex,
                "document_id": doc_id,
                "knowledge_point_id": kp,
                "source": "wrong",
                "status": "waiting",
                "next_date": "2026-01-02",
                "interval_days": 1,
                "streak": 0,
                "last_done_date": "",
                "skipped_date": "",
                "is_manual": False,
                "updated_at": ts,
                "created_at": ts,
            }
        ],
        "revisit_events": [
            {
                "id": f"rev_{prefix}",
                "plan_id": f"plan_{prefix}",
                "exercise_id": ex,
                "day": "2026-01-01",
                "result": "failed",
                "used_hint": False,
                "used_answer": False,
                "used_history": False,
                "content": f"复做{prefix}",
                "stdout": "",
                "stderr": "",
                "gap_days": 0,
                "status_after": "waiting",
                "created_at": ts,
            }
        ],
        "bank_courses": [
            {
                "id": bank_course,
                "name": f"题库课程{prefix}",
                "description": "",
                "linked_course_id": "",
                "sort_order": 1,
                "created_at": ts,
                "updated_at": ts,
            }
        ],
        "question_banks": [
            {
                "id": bank,
                "name": f"题库{prefix}",
                "source_file": "",
                "question_count": 1,
                "ai_prompt": "",
                "bank_course_id": bank_course,
                "chapter_order": 1,
                "sort_order": 1,
                "document_id": doc_id,
                "created_at": ts,
                "updated_at": ts,
            },
            # 两端共同父题库（同 ID），用于自然键冲突题目
            {
                "id": "bank_collision",
                "name": "碰撞题库",
                "source_file": "",
                "question_count": 2,
                "ai_prompt": "",
                "bank_course_id": "",
                "chapter_order": 0,
                "sort_order": 0,
                "document_id": "",
                "created_at": T1,
                "updated_at": T1,
            },
        ],
        "bank_questions": [
            {
                "id": sq,
                "bank_id": bank,
                "seq": 1,
                "qtype": "single",
                "title": f"题目{prefix}",
                "options": json.dumps(["A", "B"], ensure_ascii=False),
                "answer": "A",
                "answer_raw": "A",
                "difficulty": "",
                "explanation": "解析",
                "ai_explanation": "",
                "images": "[]",
                "knowledge_point_id": kp,
                "is_favorite": False,
                "is_key": False,
                "is_slain": False,
                "created_at": ts,
                "updated_at": ts,
            },
            # 同 (bank_collision, seq=1) 不同主键：确定性重排为 cq_a=1, cq_b=2
            {
                "id": f"cq_{prefix}",
                "bank_id": "bank_collision",
                "seq": 1,
                "qtype": "single",
                "title": f"碰撞题{prefix}",
                "options": json.dumps(["A", "B"], ensure_ascii=False),
                "answer": "A",
                "answer_raw": "A",
                "difficulty": "",
                "explanation": "",
                "ai_explanation": "",
                "images": "[]",
                "knowledge_point_id": "",
                "is_favorite": False,
                "is_key": False,
                "is_slain": False,
                "created_at": ts,
                "updated_at": ts,
            },
        ],
        "bank_attempts": [
            {
                "id": f"batt_{prefix}",
                "bank_id": bank,
                "question_id": sq,
                "content": "A",
                "passed": True,
                "is_doubtful": False,
                "is_revoked": False,
                "created_at": ts,
                "updated_at": ts,
            },
            # 同作答 ID 双端重复：按新者胜去重为 B 侧（引用 cq_b）
            {
                "id": "batt_same",
                "bank_id": "bank_collision",
                "question_id": f"cq_{prefix}",
                "content": "A" if is_a else "B",
                "passed": is_a,
                "is_doubtful": False,
                "is_revoked": False,
                "created_at": ts,
                "updated_at": T1 if is_a else T2,
            },
        ],
        "conversations": [
            # 同 (assistant, global, global) 不同主键：按最早 created_at/id 确定性归并为 conv_a
            {
                "id": conv,
                "kind": "assistant",
                "annotation_id": None,
                "context_type": "global",
                "context_id": "global",
                "created_at": T1 if is_a else T2,
            }
        ],
        "messages": [
            {
                "id": f"msg_{prefix}",
                "conversation_id": conv,
                "role": "user",
                "content": f"消息{prefix}",
                "meta": "{}",
                "created_at": ts,
            }
        ],
        "learner_profiles": (
            [
                {
                    "id": "local",
                    "background_summary": "画像A",
                    "socratic_mode": True,
                    "updated_at": T1,
                    "revision": 1,
                }
            ]
            if is_a
            else []
        ),
        "learner_misconceptions": [
            # 同 (general, 极限, 混淆) 不同主键：按证据来源去重合并，保留双方证据
            {
                "id": mis,
                "topic": "极限",
                "tag": "混淆",
                "evidence": f"证据{prefix}",
                "status": "active",
                "resolved_at": None,
                "scope": "general",
                "source_type": "exercise",
                "source_id": ex,
                "evidence_sources": "[]",
                "created_at": T1 if is_a else T2,
            }
        ],
    }
    return payloads


class AllDomainsSyncIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        import shutil

        self.server_data = Path(tempfile.mkdtemp(prefix="lf-batch5-all-server-"))
        self.addCleanup(lambda: shutil.rmtree(self.server_data, ignore_errors=True))
        self.port = _free_port()
        self.server = RealServerProcess(self.server_data, self.port)
        self.server.start()
        self.addCleanup(self.server.stop)
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN
        desktop_auth.reset_desktop_sessions()
        _reset_local_state()
        self.addCleanup(_reset_local_state)

    def _wait(self, predicate, timeout: float = 12.0, message: str = "等待超时"):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                value = predicate()
                if value:
                    return value
                last = value
            except Exception as exc:  # noqa: BLE001
                last = exc
            time.sleep(0.05)
        raise AssertionError(f"{message}: last={last!r}")

    def _client(self) -> TestClient:
        return TestClient(app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000))

    def _server_db(self) -> Path:
        return self.server_data / "users" / self.server.user_id / "learnflow.db"

    def _seed_server_payloads(self, payloads: dict[str, list[dict[str, Any]]]) -> None:
        db_path = self._server_db()
        with sqlite3.connect(str(db_path), timeout=30.0) as conn:
            for domain in SEED_ORDER:
                table = SERVER_TABLES[domain]
                cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for payload in payloads.get(domain, []):
                    use_cols = [c for c in payload.keys() if c in cols]
                    vals = []
                    for c in use_cols:
                        v = payload[c]
                        if isinstance(v, bool):
                            v = 1 if v else 0
                        vals.append(v)
                    placeholders = ",".join("?" for _ in use_cols)
                    conn.execute(
                        f"INSERT OR REPLACE INTO {table} ({','.join(use_cols)}) VALUES ({placeholders})",
                        vals,
                    )
            conn.commit()

    def _seed_local_payloads(self, client: TestClient, payloads: dict[str, list[dict[str, Any]]]) -> None:
        async def _seed() -> None:
            async with async_session_factory() as db:
                for domain in SEED_ORDER:
                    for payload in payloads.get(domain, []):
                        await apply_local_entity(db, domain, payload)
                await db.commit()

        client.portal.call(_seed)

    def _run_scenario(self, *, swap: bool) -> None:
        admin_h = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        account_h = {"x-server-token": ACCOUNT_KEY}
        with httpx.Client(
            base_url=self.server.base_url, timeout=20.0, trust_env=False
        ) as cloud, self._client() as local:
            for existing in local.get("/api/courses").json():
                local.delete(f"/api/courses/{existing['id']}")
            local.put("/api/relay/config", headers=admin_h, json={"auto_sync": False})
            code = cloud.post("/api/relay/pairing/codes", headers=account_h, json={}).json()["code"]
            claimed = local.post(
                "/api/relay/pairing/claim",
                headers=admin_h,
                json={"pairing_code": code, "server_url": self.server.base_url},
            )
            self.assertEqual(claimed.status_code, 200, claimed.text)
            device_id = claimed.json()["device_id"]
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] == "connected"
                and local.get("/api/relay/status", headers=admin_h).json()["sync_protocol"] == "lf-sync/1"
            )
            granted = cloud.post(
                f"/api/relay/devices/{device_id}/grants",
                headers=account_h,
                json={"sync": True},
            )
            self.assertEqual(granted.status_code, 200, granted.text)
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["grants"]["sync"] is True
            )

            # 两端各自建立课程/文档父记录（真实 API，落盘+索引）
            local_course = local.post(
                "/api/courses/manual",
                json={
                    "title": "本地课程",
                    "topic": "本地",
                    "chapters": [{"title": "本地章", "markdown": "本地正文"}],
                },
            ).json()
            local_course_id = local_course["id"]
            local_doc_id = local_course["documents"][0]["document_id"]
            server_course = cloud.post(
                "/api/courses/manual",
                headers=account_h,
                json={
                    "title": "云端课程",
                    "topic": "云端",
                    "chapters": [{"title": "云端章", "markdown": "云端正文"}],
                },
            )
            self.assertEqual(server_course.status_code, 200, server_course.text)
            server_course_json = server_course.json()
            server_course_id = server_course_json["id"]
            server_doc_id = server_course_json["documents"][0]["document_id"]

            # 互换哪一侧持有 a/b 数据集，验证相反顺序收敛到同一规范结果
            local_prefix = "b" if swap else "a"
            server_prefix = "a" if swap else "b"
            local_payloads = _side_payloads(local_prefix, local_course_id, local_doc_id)
            server_payloads = _side_payloads(server_prefix, server_course_id, server_doc_id)
            self._seed_local_payloads(local, local_payloads)
            self._seed_server_payloads(server_payloads)

            # 首次同步：全部域双端真实传输
            first = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()["counts"]["conflicts"], 0, first.text)

            def _assert_canonical() -> None:
                local_db = settings.db_path
                server_db = self._server_db()
                expected_counts = {
                    "courses": 2,
                    "documents": 2,
                    "knowledge_points": 2,
                    "quizzes": 2,
                    "exercises": 2,
                    "exercise_attempts": 3,
                    "revisit_plans": 2,
                    "revisit_events": 2,
                    "bank_courses": 2,
                    "question_banks": 3,
                    "bank_questions": 4,
                    "bank_attempts": 3,
                    "conversations": 1,
                    "messages": 2,
                    "learner_profiles": 1,
                    "learner_misconceptions": 1,
                }
                for label, db_path in (("local", local_db), ("server", server_db)):
                    with sqlite3.connect(str(db_path)) as conn:
                        conn.row_factory = sqlite3.Row
                        for table, expected in expected_counts.items():
                            actual = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                            self.assertEqual(actual, expected, f"{label}.{table} count")
                        # 引用完整性：无孤儿外键
                        fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
                        self.assertEqual(fk_errors, [], f"{label} foreign_key_check")
                        # 会话自然键归并到 conv_a，消息全部重映射
                        convs = conn.execute(
                            "SELECT id FROM conversations WHERE kind='assistant'"
                        ).fetchall()
                        self.assertEqual([r[0] for r in convs], ["conv_a"])
                        msgs = conn.execute(
                            "SELECT id, conversation_id FROM messages ORDER BY id"
                        ).fetchall()
                        self.assertEqual(
                            [(r["id"], r["conversation_id"]) for r in msgs],
                            [("msg_a", "conv_a"), ("msg_b", "conv_a")],
                        )
                        # 题目同库同 seq 冲突保留各自主键并确定性重排
                        qrows = conn.execute(
                            "SELECT id, seq FROM bank_questions WHERE bank_id='bank_collision' ORDER BY seq"
                        ).fetchall()
                        self.assertEqual(
                            [(r["id"], r["seq"]) for r in qrows],
                            [("cq_a", 1), ("cq_b", 2)],
                        )
                        # 作答同 ID 去重为新者 B 侧
                        att = conn.execute(
                            "SELECT content, question_id FROM bank_attempts WHERE id='batt_same'"
                        ).fetchone()
                        self.assertEqual((att["content"], att["question_id"]), ("B", "cq_b"))
                        exatt = conn.execute(
                            "SELECT content, feedback FROM exercise_attempts WHERE id='exatt_same'"
                        ).fetchone()
                        self.assertEqual((exatt["content"], exatt["feedback"]), ("重复作答B", "新"))
                        # 误区自然键合并：保留双证据来源与文本
                        misc = conn.execute(
                            "SELECT id, evidence, evidence_sources, status FROM learner_misconceptions"
                        ).fetchone()
                        self.assertEqual(misc["id"], "mis_b")
                        self.assertEqual(misc["status"], "active")
                        self.assertIn("证据a", misc["evidence"])
                        self.assertIn("证据b", misc["evidence"])
                        sources = json.loads(misc["evidence_sources"])
                        self.assertEqual(len(sources), 2)
                        # 画像与父记录引用
                        prof = conn.execute(
                            "SELECT background_summary, socratic_mode FROM learner_profiles WHERE id='local'"
                        ).fetchone()
                        self.assertEqual(prof["background_summary"], "画像A")
                        exs = conn.execute(
                            "SELECT id, knowledge_point_id FROM exercises ORDER BY id"
                        ).fetchall()
                        self.assertEqual(
                            [(r["id"], r["knowledge_point_id"]) for r in exs],
                            [("ex_a", "kp_a"), ("ex_b", "kp_b")],
                        )

            _assert_canonical()

            # 二次同步：零新增、零删除、零冲突，数据完全稳定
            second = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(second.json()["counts"]["written"], 0, second.text)
            self.assertEqual(second.json()["counts"]["deleted"], 0, second.text)
            self.assertEqual(second.json()["counts"]["conflicts"], 0, second.text)
            _assert_canonical()
            if not swap:
                cleared = cloud.delete("/api/conversations/conv_a/messages", headers=account_h)
                self.assertEqual(cleared.status_code, 200)
                big = cloud.post("/api/courses/manual", headers=account_h, json={
                    "title": "分片传输", "topic": "test", "chapters": [
                        {"title": str(i), "markdown": "X" * 60000} for i in range(10)
                    ],
                })
                self.assertEqual(big.status_code, 200)
                synced = local.post("/api/relay/sync/now", headers=admin_h)
                self.assertEqual(synced.status_code, 200, synced.text)
                with sqlite3.connect(settings.db_path) as check:
                    self.assertEqual(check.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
                    self.assertEqual(check.execute("SELECT count(*) FROM documents WHERE course_id=?", (big.json()["id"],)).fetchone()[0], 10)
            deleted = cloud.delete("/api/banks/bank_collision", headers=account_h)
            self.assertIn(deleted.status_code, (200, 204), deleted.text)
            for _ in range(2):
                synced = local.post("/api/relay/sync/now", headers=admin_h)
                self.assertEqual(synced.status_code, 200, synced.text)
                for path in (settings.db_path, self._server_db()):
                    with sqlite3.connect(path) as check:
                        for table in ("bank_attempts", "bank_questions", "question_banks"):
                            column = "id" if table == "question_banks" else "bank_id"
                            self.assertFalse(check.execute(
                                f"SELECT 1 FROM {table} WHERE {column}='bank_collision'"
                            ).fetchone(), table)

    def test_all_domains_convergence_forward_order(self) -> None:
        self._run_scenario(swap=False)

    def test_all_domains_convergence_reversed_order(self) -> None:
        self._run_scenario(swap=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
