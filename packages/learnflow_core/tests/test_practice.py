"""learnflow_core.practice 定向测试：判分、草稿校验与隔天复做规则。"""
from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from learnflow_core.practice import (  # noqa: E402
    ExerciseDraftItem,
    REVISIT_CONSOLIDATED,
    REVISIT_NEED_FIX,
    REVISIT_RESULT_ASSISTED,
    REVISIT_RESULT_INDEPENDENT,
    REVISIT_WAITING,
    apply_assist_marker,
    apply_attempt_finished,
    apply_skip_today,
    check_math_equality,
    grade_choice,
    grade_fill,
)


class PracticeGradingTests(unittest.TestCase):
    def test_choice_fill_and_math(self) -> None:
        ok, fb = grade_choice("b", "B", '["甲","乙"]')
        self.assertTrue(ok)
        self.assertEqual(fb, "")
        bad, fb = grade_choice("A", "B", '["甲","乙"]')
        self.assertFalse(bad)
        self.assertIn("乙", fb)
        self.assertTrue(grade_fill(" O ( n ) ", '["O(n)","线性"]')[0])
        self.assertFalse(grade_fill("O(log n)", '["O(n)"]')[0])
        self.assertTrue(check_math_equality("x*x", "x**2"))
        self.assertTrue(check_math_equality("1/2", "0.5"))
        self.assertFalse(check_math_equality("x+1", "x+2"))
        self.assertFalse(check_math_equality("__import__('os')", "1"))

    def test_draft_validation(self) -> None:
        item = ExerciseDraftItem(
            kind="choice",
            title="题",
            task="选 B",
            options=["a", "b"],
            answer="B",
        )
        self.assertTrue(item.is_complete())
        self.assertEqual(item.stored_answer(), "B")
        fill = ExerciseDraftItem(kind="fill", title="题", task="____", answer=["1", "一"])
        self.assertEqual(fill.stored_answer(), '["1", "一"]')


class RevisitRulesTests(unittest.TestCase):
    def test_failure_enters_pool_then_next_day_pass_advances(self) -> None:
        day0 = date(2027, 1, 1)
        plan, event = apply_attempt_finished(
            None,
            exercise_id="e1",
            document_id="d1",
            knowledge_point_id="k1",
            passed=False,
            assisted=False,
            today=day0,
            now_iso="t0",
        )
        self.assertEqual(event, None)
        self.assertEqual(plan["next_date"], (day0 + timedelta(days=1)).isoformat())
        self.assertEqual(plan["status"], REVISIT_WAITING)
        self.assertEqual(plan["source"], "wrong")
        # 未到期不推进
        plan_same, event_same = apply_attempt_finished(
            dict(plan),
            exercise_id="e1",
            document_id="d1",
            knowledge_point_id="k1",
            passed=True,
            assisted=False,
            today=day0,
            now_iso="t1",
        )
        self.assertIsNone(event_same)
        self.assertEqual(plan_same["streak"], 0)
        # 次日独立通过
        day1 = day0 + timedelta(days=1)
        plan1, event1 = apply_attempt_finished(
            dict(plan),
            exercise_id="e1",
            document_id="d1",
            knowledge_point_id="k1",
            passed=True,
            assisted=False,
            today=day1,
            now_iso="t2",
        )
        self.assertEqual(event1["result"], REVISIT_RESULT_INDEPENDENT)
        self.assertEqual(plan1["streak"], 1)
        self.assertEqual(plan1["interval_days"], 3)
        self.assertEqual(plan1["next_date"], (day1 + timedelta(days=3)).isoformat())
        # 辅助通过重置
        plan2, event2 = apply_attempt_finished(
            dict(plan1),
            exercise_id="e1",
            document_id="d1",
            knowledge_point_id="k1",
            passed=True,
            assisted=True,
            today=day1 + timedelta(days=3),
            now_iso="t3",
        )
        self.assertEqual(event2["result"], REVISIT_RESULT_ASSISTED)
        self.assertEqual(plan2["status"], REVISIT_NEED_FIX)
        self.assertEqual(plan2["streak"], 0)

    def test_assist_skip_and_consolidation(self) -> None:
        day = date(2027, 1, 1)
        plan = apply_assist_marker(
            None,
            exercise_id="e1",
            document_id="d1",
            knowledge_point_id="k1",
            kind="favorite",
            today=day,
            now_iso="t0",
        )
        self.assertTrue(plan["is_manual"])
        self.assertEqual(plan["next_date"], (day + timedelta(days=1)).isoformat())
        skipped = apply_skip_today(dict(plan), day, "t1")
        self.assertEqual(skipped["skipped_date"], day.isoformat())
        consolidated = {
            **plan,
            "status": REVISIT_CONSOLIDATED,
            "streak": 3,
            "next_date": "",
        }
        # 已巩固计划不被旧失败记录重新入池
        same, event = apply_attempt_finished(
            dict(consolidated),
            exercise_id="e1",
            document_id="d1",
            knowledge_point_id="k1",
            passed=False,
            assisted=False,
            today=day,
            now_iso="t2",
        )
        self.assertIsNone(event)
        self.assertEqual(same["status"], REVISIT_CONSOLIDATED)
        # 手动收藏可重新入池
        reopened = apply_assist_marker(
            dict(consolidated),
            exercise_id="e1",
            document_id="d1",
            knowledge_point_id="k1",
            kind="favorite",
            today=day,
            now_iso="t3",
        )
        self.assertEqual(reopened["status"], REVISIT_WAITING)
        self.assertEqual(reopened["streak"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
