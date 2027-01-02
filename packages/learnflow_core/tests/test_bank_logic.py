"""learnflow_core.bank 定向测试：解析、判分、替换对齐与导出。"""
from __future__ import annotations

import io
import json
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from learnflow_core import bank as logic  # noqa: E402


class BankParsingTests(unittest.TestCase):
    def test_csv_json_text_and_backup_bundles(self) -> None:
        csv_data = (
            "题型,题干,选项A,选项B,正确答案,解析,难度\n"
            "单选,1+1=?,1,2,B,加法,简单\n"
            "多选,选偶数,1,2,\"A,C\",偶数,普通\n"
        ).encode("utf-8")
        bundles = logic.parse_bank_bundles(csv_data, "bank.csv")
        self.assertEqual(len(bundles), 1)
        qs = bundles[0]["questions"]
        self.assertEqual(len(qs), 2)
        self.assertEqual(qs[0]["answer"], "B")
        self.assertEqual(qs[1]["answer"], "A,C")

        backup = {
            "schemaVersion": 1,
            "banks": [
                {
                    "id": "b1",
                    "name": "备份题库",
                    "results": {
                        "单选": [
                            {
                                "stem": "备份题",
                                "options": [
                                    {"letter": "A", "text": "甲"},
                                    {"letter": "B", "text": "乙"},
                                ],
                                "correctAnswer": "A",
                            }
                        ]
                    },
                }
            ],
        }
        parsed = logic.parse_bank_bundles(
            json.dumps(backup, ensure_ascii=False).encode("utf-8"), "backup.json"
        )
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["name"], "备份题库")
        self.assertEqual(parsed[0]["questions"][0]["qtype"], "single")

        text = "1. 地球是圆的\nA. 正确\nB. 错误\n答案：正确\n解析：常识\n".encode("utf-8")
        bundles = logic.parse_bank_bundles(text, "q.txt")
        self.assertEqual(bundles[0]["questions"][0]["qtype"], "judge")
        self.assertEqual(bundles[0]["questions"][0]["answer"], "A")

    def test_xlsx_stdlib_fallback(self) -> None:
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        shared = f'<sst xmlns="{ns}"><si><t>单选</t></si><si><t>1+1=?</t></si><si><t>B</t></si></sst>'
        sheet = (
            f'<worksheet xmlns="{ns}"><sheetData>'
            f'<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
            f'<row r="2">'
            f'<c r="A2" t="s"><v>0</v></c>'
            f'<c r="B2" t="s"><v>1</v></c>'
            f'<c r="C2"><v>1</v></c><c r="D2"><v>2</v></c>'
            f'<c r="K2" t="s"><v>2</v></c>'
            f"</row></sheetData></worksheet>"
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("xl/sharedStrings.xml", shared)
            zf.writestr("xl/worksheets/sheet1.xml", sheet)
        with patch.dict(sys.modules, {"openpyxl": None}):
            bundles = logic.parse_bank_bundles(buf.getvalue(), "bank.xlsx")
        q = bundles[0]["questions"][0]
        self.assertEqual(q["qtype"], "single")
        self.assertEqual(q["answer"], "B")
        self.assertEqual(q["options"][:2], ["1", "2"])


class BankRulesTests(unittest.TestCase):
    def test_judge_format_and_alignment(self) -> None:
        self.assertTrue(logic.judge_answer("single", "B", ["b"]))
        self.assertTrue(logic.judge_answer("multi", "A,C", ["C", "A"]))
        self.assertFalse(logic.judge_answer("essay", "参考", ["参考"]))
        self.assertEqual(
            logic.format_correct_answer({"qtype": "judge", "answer": "A", "answer_raw": "正确"}),
            "正确",
        )
        old = [
            {
                "id": "q1",
                "qtype": "single",
                "title": "1+1=?",
                "options": '["1", "2", "3"]',
                "answer": "B",
                "answer_raw": "B",
            },
            {
                "id": "q2",
                "qtype": "essay",
                "title": "简答",
                "options": "[]",
                "answer": "参考",
                "answer_raw": "参考",
            },
        ]
        new = [
            {
                "seq": 1,
                "qtype": "single",
                "title": "1+1=?",
                "options": ["1", "2", "3"],
                "answer": "C",
                "answer_raw": "C",
                "difficulty": "普通",
                "explanation": "",
                "images": [],
            },
            {
                "seq": 2,
                "qtype": "single",
                "title": "新题",
                "options": ["甲", "乙"],
                "answer": "A",
                "answer_raw": "A",
                "difficulty": "普通",
                "explanation": "",
                "images": [],
            },
        ]
        matched, added, removed = logic.align_questions_for_replacement(old, new)
        self.assertEqual(len(matched), 1)
        self.assertEqual(len(added), 1)
        self.assertEqual([q["id"] for q in removed], ["q2"])
        self.assertTrue(logic.replacement_content_changed(old[0], new[0]))

    def test_export_payload_and_html(self) -> None:
        bank = {"name": "题库<1>", "source_file": "a.csv"}
        qs = [
            {
                "qtype": "single",
                "title": "1<2?",
                "options": ["是", "否"],
                "answer": "A",
                "answer_raw": "A",
                "explanation": "因为 1<2",
                "difficulty": "简单",
                "images": "[]",
                "knowledge_point_id": "",
            }
        ]
        payload = logic.build_bank_export_payload(bank, qs, "2027-01-01T00:00:00+00:00")
        self.assertEqual(payload["name"], "题库<1>")
        self.assertEqual(payload["questions"][0]["options"], ["是", "否"])
        html = logic.render_bank_export_html(bank, qs, "2027-01-01T00:00:00+00:00")
        self.assertIn("1&lt;2?", html)
        self.assertIn("题库&lt;1&gt;", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
