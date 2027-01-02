"""批次 1 桌面定向验收：手工建课/增章/版本编辑/幂等/批注重定位/导入预览确认。"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_TMP_DATA = Path(tempfile.mkdtemp(prefix="lf-local-course-"))
os.environ["APP_DATA_DIR"] = str(_TMP_DATA)
os.environ["APP_OPEN_BROWSER"] = "false"
atexit.register(lambda: shutil.rmtree(_TMP_DATA, ignore_errors=True))

from starlette.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.import_preview import cleanup_expired_imports  # noqa: E402


TWO_CHAPTER_MD = """# 第一章 基础

基础概念与示例。

## 1.1 小节

内容一。

# 第二章 进阶

进阶关键词：星图协议。

## 2.1 小节

内容二。
"""


def _clear_database() -> None:
    conn = sqlite3.connect(str(settings.db_path))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        for table in (
            "conversations",
            "messages",
            "annotations",
            "sections",
            "knowledge_points",
            "exercises",
            "exercise_attempts",
            "documents",
            "courses",
            "course_imports",
            "idempotency_keys",
            "fts_sections",
        ):
            try:
                conn.execute(f"DELETE FROM {table}")
            except sqlite3.OperationalError:
                pass
        conn.commit()
    finally:
        conn.close()


class LocalCourseBatch1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        )
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    def setUp(self) -> None:
        _clear_database()
        shutil.rmtree(settings.courses_dir, ignore_errors=True)
        settings.courses_dir.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(settings.data_dir / "imports", ignore_errors=True)

    def _manual_course(self, chapters=None, headers=None, title="星图入门"):
        body = {
            "title": title,
            "chapters": chapters
            or [
                {"title": "第一章 基础", "markdown": "# 第一章 基础\n\n第一段：核心概念锚点。\n\n第二段：需要保留的段落。\n"},
                {"title": "第二章 进阶", "markdown": "# 第二章 进阶\n\n进阶关键词：星图协议。\n"},
            ],
        }
        return self.client.post("/api/courses/manual", headers=headers or {}, json=body)

    # 1) 手工建课两章 + 请求 ID 幂等 + 列表/详情/正文/搜索/导出
    def test_manual_two_chapters_idempotency_read_search_export(self) -> None:
        headers = {"Idempotency-Key": "manual-req-1"}
        first = self._manual_course(headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        data = first.json()
        self.assertEqual(data["title"], "星图入门")
        self.assertEqual(data["status"], "ready")
        self.assertEqual(len(data["documents"]), 2)
        self.assertEqual([d["chapter_index"] for d in data["documents"]], [1, 2])
        self.assertEqual(data["outline"][0]["index"], 1)
        self.assertEqual(data["outline"][0]["points"], [])
        course_id = data["id"]
        doc_ids = [d["document_id"] for d in data["documents"]]
        self.assertEqual(len(set(doc_ids)), 2)

        repeat = self._manual_course(headers=headers)
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()["id"], course_id)
        conflict = self._manual_course(headers=headers, title="另一门课")
        self.assertEqual(conflict.status_code, 409, conflict.text)
        listed = self.client.get("/api/courses").json()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["total_chapters"], 2)
        self.assertEqual(listed[0]["done_chapters"], 2)
        self.assertEqual(listed[0]["first_document_id"], doc_ids[0])

        detail = self.client.get(f"/api/courses/{course_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["documents"][1]["document_id"], doc_ids[1])
        self.assertEqual(detail.json()["documents"][1]["source"], "generated")

        content = self.client.get(f"/api/documents/{doc_ids[1]}/content")
        self.assertEqual(content.status_code, 200, content.text)
        cbody = content.json()
        self.assertEqual(cbody["document"]["id"], doc_ids[1])
        self.assertEqual(cbody["document"]["version"], 1)
        self.assertIn("星图协议", cbody["markdown"])
        self.assertGreaterEqual(len(cbody["blocks"]), 2)
        self.assertEqual(cbody["blocks"][1]["heading_path"], ["第二章 进阶"])
        self.assertTrue(
            (settings.data_dir / "courses" / course_id / doc_ids[1] / "current.md").is_file()
        )

        hits = self.client.get("/api/search", params={"q": "星图协议"})
        self.assertEqual(hits.status_code, 200, hits.text)
        results = hits.json()["results"]
        self.assertTrue(results)
        self.assertEqual(results[0]["document_id"], doc_ids[1])
        self.assertIn("<mark>星图协议</mark>", results[0]["snippet"])

        export_md = self.client.get(f"/api/courses/{course_id}/export.md")
        self.assertEqual(export_md.status_code, 200)
        text = export_md.content.decode("utf-8")
        self.assertIn("星图入门", text)
        self.assertIn("星图协议", text)
        self.assertEqual(self.client.get(f"/api/courses/{course_id}/export.html").status_code, 200)

    # 2) 增章有序 + base_revision 编辑正文(409) + 重建索引与批注重定位
    def test_add_chapter_version_conflict_and_annotation_reanchor(self) -> None:
        created = self._manual_course(
            chapters=[
                {
                    "title": "第一章 基础",
                    "markdown": "# 第一章 基础\n\n第一段：核心概念锚点。\n\n第二段：需要保留的段落。\n",
                }
            ]
        )
        self.assertEqual(created.status_code, 200, created.text)
        course_id = created.json()["id"]
        doc_id = created.json()["documents"][0]["document_id"]

        added = self.client.post(
            f"/api/courses/{course_id}/documents",
            headers={"Idempotency-Key": "add-doc-1"},
            json={"title": "第二章 进阶", "markdown": "# 第二章 进阶\n\n新章节内容。\n"},
        )
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(added.json()["chapter_index"], 2)
        repeat_add = self.client.post(
            f"/api/courses/{course_id}/documents",
            headers={"Idempotency-Key": "add-doc-1"},
            json={"title": "第二章 进阶", "markdown": "# 第二章 进阶\n\n新章节内容。\n"},
        )
        self.assertEqual(repeat_add.status_code, 200, repeat_add.text)
        self.assertEqual(repeat_add.json()["id"], added.json()["id"])
        detail = self.client.get(f"/api/courses/{course_id}").json()
        self.assertEqual([d["chapter_index"] for d in detail["documents"]], [1, 2])
        self.assertEqual(len(detail["outline"]), 2)
        self.assertEqual(detail["outline"][1]["title"], "第二章 进阶")

        content_v1 = self.client.get(f"/api/documents/{doc_id}/content").json()
        anchor_section = next(
            b for b in content_v1["blocks"] if b["block_type"] == "paragraph"
        )
        ann = self.client.post(
            f"/api/documents/{doc_id}/annotations",
            json={
                "section_id": anchor_section["id"],
                "exact": "第一段：核心概念锚点。",
                "start_offset": 0,
                "end_offset": 11,
            },
        )
        self.assertEqual(ann.status_code, 200, ann.text)
        ann_id = ann.json()["annotation"]["id"]

        v2_md = (
            "# 第一章 基础\n\n新增开头段落。\n\n"
            "第一段：核心概念锚点。\n\n第二段：更新后的内容。\n"
        )
        saved = self.client.put(
            f"/api/documents/{doc_id}/content",
            headers={"Idempotency-Key": "save-v2"},
            json={"markdown": v2_md, "base_revision": 1},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        saved_body = saved.json()
        self.assertEqual(saved_body["document"]["version"], 2)
        self.assertIn("更新后的内容", saved_body["markdown"])
        saved_repeat = self.client.put(
            f"/api/documents/{doc_id}/content",
            headers={"Idempotency-Key": "save-v2"},
            json={"markdown": v2_md, "base_revision": 1},
        )
        self.assertEqual(saved_repeat.status_code, 200, saved_repeat.text)
        self.assertEqual(saved_repeat.json()["document"]["version"], 2)
        self.assertEqual(
            self.client.get(f"/api/documents/{doc_id}/content").json()["document"]["version"],
            2,
        )
        # 批注重定位：锚点段落内容未变，应保持 active 且 section_id 仍有效
        anns_v2 = self.client.get(f"/api/documents/{doc_id}/annotations").json()
        self.assertEqual(len(anns_v2), 1)
        self.assertEqual(anns_v2[0]["status"], "active")
        self.assertEqual(anns_v2[0]["section_id"], anchor_section["id"])
        # 搜索与导出索引更新到当前版本
        self.assertEqual(self.client.get("/api/search", params={"q": "需要保留"}).json()["results"], [])
        hits = self.client.get("/api/search", params={"q": "更新后的内容"}).json()["results"]
        self.assertTrue(hits)
        self.assertEqual(hits[0]["document_id"], doc_id)
        export = self.client.get(f"/api/courses/{course_id}/export.md").content.decode("utf-8")
        self.assertIn("更新后的内容", export)
        self.assertNotIn("需要保留的段落", export)
        # 旧版本快照保留
        versions_dir = settings.data_dir / "courses" / course_id / doc_id / "versions"
        self.assertTrue((versions_dir / "v1.md").is_file())

        # 旧页面 base_revision=1 保存 -> 409，不得覆盖 v2
        stale = self.client.put(
            f"/api/documents/{doc_id}/content",
            json={"markdown": "# 第一章\n\n旧页面编辑稿不得覆盖。\n", "base_revision": 1},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertIn("当前版本为 2", stale.json()["detail"])
        current = self.client.get(f"/api/documents/{doc_id}/content").json()
        self.assertEqual(current["document"]["version"], 2)
        self.assertIn("更新后的内容", current["markdown"])
        self.assertNotIn("旧页面编辑稿", current["markdown"])

        # 删除锚点段落 -> 批注转 orphan；正文与搜索仍为新版本
        v3_md = "# 第一章 基础\n\n新增开头段落。\n\n第二段：更新后的内容。\n"
        saved3 = self.client.put(
            f"/api/documents/{doc_id}/content",
            json={"markdown": v3_md, "base_revision": 2},
        )
        self.assertEqual(saved3.status_code, 200, saved3.text)
        anns_v3 = self.client.get(f"/api/documents/{doc_id}/annotations").json()
        self.assertEqual(anns_v3[0]["id"], ann_id)
        self.assertEqual(anns_v3[0]["status"], "orphan")

    # 3) Markdown 导入：无模型预览 import_id、JSON 确认、过期/重试/清理、原文归档
    def test_import_preview_confirm_idempotent_expiry_and_cleanup(self) -> None:
        files = [("files", ("教程.md", TWO_CHAPTER_MD.encode("utf-8"), "text/markdown"))]
        with patch(
            "app.api.imports.create_adapter_from_settings",
            side_effect=AssertionError("Markdown 导入不应调用模型"),
        ):
            analyzed = self.client.post("/api/courses/import/analyze", files=files)
            self.assertEqual(analyzed.status_code, 200, analyzed.text)
            analysis = analyzed.json()
            self.assertEqual(analysis["title"], "教程")
            self.assertFalse(analysis["title_from_llm"])
            self.assertFalse(analysis["llm_available"])
            self.assertEqual(analysis["files"], [{"name": "教程.md"}])
            self.assertEqual(len(analysis["chapters"]), 2)
            self.assertEqual(analysis["chapters"][1]["title"], "第二章 进阶")
            self.assertEqual(analysis["chapters"][1]["points"], ["2.1 小节"])
            import_id = analysis["import_id"]
            self.assertTrue(import_id)
            self.assertTrue(analysis["expires_at"])
            preview_dir = settings.data_dir / "imports" / import_id
            self.assertTrue((preview_dir / "meta.json").is_file())
            self.assertTrue((preview_dir / "0.txt").is_file())

            spec = {
                "title": "教程",
                "chapters": [
                    {k: c[k] for k in ("file_index", "title", "start_line", "end_line")}
                    for c in analysis["chapters"]
                ],
            }
            bad = self.client.post(
                "/api/courses/import",
                json={
                    "import_id": import_id,
                    "spec": {
                        **spec,
                        "chapters": [{**spec["chapters"][0], "end_line": 9999}],
                    },
                },
            )
            self.assertEqual(bad.status_code, 400, bad.text)
            self.assertTrue(preview_dir.exists())  # 无效切片不消耗预览

            confirmed = self.client.post(
                "/api/courses/import",
                json={"import_id": import_id, "spec": spec},
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            course = confirmed.json()
            self.assertEqual(course["title"], "教程")
            self.assertEqual(course["status"], "ready")
            self.assertNotIn("documents", course)
            self.assertFalse(preview_dir.exists())
            repeat = self.client.post(
                "/api/courses/import",
                json={"import_id": import_id, "spec": spec},
            )
            self.assertEqual(repeat.status_code, 200, repeat.text)
            self.assertEqual(repeat.json()["id"], course["id"])
            diff = self.client.post(
                "/api/courses/import",
                json={"import_id": import_id, "spec": {**spec, "title": "改标题"}},
            )
            self.assertEqual(diff.status_code, 409, diff.text)

            detail = self.client.get(f"/api/courses/{course['id']}").json()
            self.assertEqual(len(detail["documents"]), 2)
            self.assertEqual(detail["documents"][0]["source"], "imported")
            self.assertTrue(
                (
                    settings.data_dir
                    / "courses"
                    / course["id"]
                    / detail["documents"][1]["document_id"]
                    / "current.md"
                ).is_file()
            )
            originals = list(
                (settings.data_dir / "courses" / course["id"] / "originals").glob("00_*")
            )
            self.assertEqual(len(originals), 1)
            self.assertIn("星图协议", originals[0].read_text(encoding="utf-8"))
            hits = self.client.get("/api/search", params={"q": "星图协议"}).json()["results"]
            self.assertTrue(hits)
            self.assertEqual(hits[0]["course_id"], course["id"])
            export = self.client.get(f"/api/courses/{course['id']}/export.md").content.decode("utf-8")
            self.assertIn("星图协议", export)

            # 过期预览 -> 410 并清理
            analyzed2 = self.client.post("/api/courses/import/analyze", files=files).json()
            preview2 = settings.data_dir / "imports" / analyzed2["import_id"]
            meta_path = preview2 / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["expires_at"] = "2000-01-01T00:00:00+00:00"
            meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            expired = self.client.post(
                "/api/courses/import",
                json={"import_id": analyzed2["import_id"], "spec": spec},
            )
            self.assertEqual(expired.status_code, 410, expired.text)
            self.assertFalse(preview2.exists())

            missing = self.client.post(
                "/api/courses/import",
                json={"import_id": "0" * 32, "spec": spec},
            )
            self.assertEqual(missing.status_code, 404, missing.text)

            # 启动/懒清理函数：过期目录被移除
            analyzed3 = self.client.post("/api/courses/import/analyze", files=files).json()
            preview3 = settings.data_dir / "imports" / analyzed3["import_id"]
            meta_path = preview3 / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["expires_at"] = "2000-01-01T00:00:00+00:00"
            meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            self.assertGreaterEqual(cleanup_expired_imports(), 1)
            self.assertFalse(preview3.exists())

    # 4) 拒绝未预览就再次上传文件的旧格式
    def test_reject_legacy_multipart_confirm(self) -> None:
        spec = {
            "title": "旧入口",
            "chapters": [{"file_index": 0, "title": "整章", "start_line": 0, "end_line": 4}],
        }
        with patch(
            "app.api.imports.create_adapter_from_settings",
            side_effect=AssertionError("Markdown 导入不应调用模型"),
        ):
            resp = self.client.post(
                "/api/courses/import",
                data={"spec": json.dumps(spec, ensure_ascii=False)},
                files=[("files", ("旧.md", "# 整章\n\n正文\n".encode("utf-8"), "text/markdown"))],
            )
        self.assertEqual(resp.status_code, 400, resp.text)
        imports_dir = settings.data_dir / "imports"
        self.assertEqual(list(imports_dir.glob("*")) if imports_dir.exists() else [], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
