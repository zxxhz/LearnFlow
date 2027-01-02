"""learnflow_core 共享 Markdown 切章/切片/解析定向测试。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from learnflow_core.docparser import build_heading_path, chapter_outline_points, parse_blocks  # noqa: E402
from learnflow_core.imports import (  # noqa: E402
    build_markdown_analysis,
    decode_text,
    detect_chapters,
    parse_import_spec,
    slice_import_chapters,
    slice_text,
)

MD = """# 第一章 基础

基础内容。

## 1.1 小节

内容一。

# 第二章 进阶

进阶内容。

## 2.1 小节

内容二。
"""


class MarkdownImportCoreTests(unittest.TestCase):
    def test_detect_chapters_h1_and_preamble(self) -> None:
        chapters = detect_chapters(MD, file_index=0, filename="教程.md")
        self.assertEqual([c["title"] for c in chapters], ["第一章 基础", "第二章 进阶"])
        self.assertEqual(chapters[0]["start_line"], 0)
        self.assertEqual(chapters[1]["start_line"], 8)
        self.assertEqual(chapters[0]["points"], ["1.1 小节"])
        self.assertEqual(chapters[1]["points"], ["2.1 小节"])

        with_preamble = detect_chapters("前言文字\n\n# 一\n\nA\n\n# 二\n\nB\n", 0, "p.md")
        self.assertEqual([c["title"] for c in with_preamble], ["p", "一", "二"])
        self.assertEqual(with_preamble[0]["start_line"], 0)

    def test_fenced_heading_ignored_and_h2_split(self) -> None:
        md = "## 甲\n\n```md\n# 代码里的标题\n```\n\n## 乙\n\n正文\n"
        chapters = detect_chapters(md, 0, "note.md")
        self.assertEqual([c["title"] for c in chapters], ["甲", "乙"])
        self.assertIn("代码里的标题", slice_text(md, chapters[0]["start_line"], chapters[0]["end_line"]))

    def test_parse_spec_and_slice_validation(self) -> None:
        analysis = build_markdown_analysis([MD], ["教程.md"])
        self.assertEqual(analysis["title"], "教程")
        self.assertFalse(analysis["llm_available"])
        spec = parse_import_spec({"title": "  ", "chapters": analysis["chapters"]})
        self.assertEqual(spec.title, "导入课程")
        sliced = slice_import_chapters([MD], spec)
        self.assertEqual([t for t, _ in sliced], ["第一章 基础", "第二章 进阶"])
        self.assertIn("进阶内容", sliced[1][1])

        for bad in (
            {"title": "x", "chapters": []},
            {"title": "x", "chapters": [{"file_index": 0, "title": " ", "start_line": 0, "end_line": 1}]},
            {"title": "x", "chapters": [{"file_index": 0, "title": "a", "start_line": -1, "end_line": 1}]},
            {"title": "x", "chapters": [{"file_index": 0, "title": "a", "start_line": 2, "end_line": 2}]},
        ):
            with self.assertRaises(ValueError):
                parse_import_spec(bad)

        out_of_range = parse_import_spec(
            {"title": "x", "chapters": [{"file_index": 1, "title": "a", "start_line": 0, "end_line": 1}]}
        )
        with self.assertRaises(ValueError):
            slice_import_chapters([MD], out_of_range)

    def test_docparser_blocks_and_heading_path(self) -> None:
        blocks = parse_blocks("# 标题\n\n段落 **加粗**。\n\n```py\nprint(1)\n```\n")
        self.assertEqual([b.block_type for b in blocks], ["heading", "paragraph", "code"])
        self.assertEqual(build_heading_path(blocks, 1), ["标题"])
        self.assertEqual(chapter_outline_points("# 章\n\n## 要点\n\n正文\n"), ["要点"])

    def test_decode_text_fallback(self) -> None:
        self.assertEqual(decode_text("中文".encode("gbk")), "中文")
        self.assertEqual(decode_text("\ufeffabc".encode("utf-8")), "abc")


if __name__ == "__main__":
    unittest.main(verbosity=2)
