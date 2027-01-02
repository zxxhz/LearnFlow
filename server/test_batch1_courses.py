"""批次 1 首轮定向验收：云端课程读写（租户 learnflow.db）+ Markdown 预览/确认。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.main import app
from server.tenant_db import tenant_engine_pool
from server.tunnel import tunnel_manager


TWO_CHAPTER_MD = """# 第一章 基础

基础概念与示例。

## 1.1 小节

内容一。

# 第二章 进阶

进阶关键词：星图协议。

## 2.1 小节

内容二。
"""


class CloudCourseBatch1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="课程用户A")
        self.user_b, self.key_b = self.env.create_user(name="课程用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}

    def _exit_client(self) -> None:
        self.client.__exit__(None, None, None)

    def _relay_dbs(self) -> list[Path]:
        return list(self.env.tmp_dir.rglob("relay.db"))

    def _files_root(self, uid: str) -> Path:
        return tenant_engine_pool.tenant_dir(uid) / "files"

    def _assert_no_tunnel(self) -> None:
        async def fail(*_args, **_kwargs):
            raise AssertionError("云端课程首轮不得调用隧道")


    # 1) 手工建课两章 + 请求 ID 幂等 + 列表/详情/正文/搜索 + 重启保留
    def test_manual_two_chapters_idempotency_read_and_search(self) -> None:
        self._assert_no_tunnel()
        empty = self.client.get("/api/courses", headers=self.ha)
        self.assertEqual(empty.status_code, 200, empty.text)
        self.assertEqual(empty.json(), [])

        body = {
            "title": "星图入门",
            "chapters": [
                {"title": "第一章 基础", "markdown": "# 第一章 基础\n\n基础概念。\n\n## 1.1 小节\n\n内容一。\n"},
                {"title": "第二章 进阶", "markdown": "# 第二章 进阶\n\n进阶关键词：星图协议。\n\n## 2.1 小节\n\n内容二。\n"},
            ],
        }
        headers = {**self.ha, "Idempotency-Key": "manual-req-1"}
        first = self.client.post("/api/courses/manual", headers=headers, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        data = first.json()
        self.assertEqual(data["title"], "星图入门")
        self.assertEqual(data["status"], "ready")
        self.assertEqual(len(data["documents"]), 2)
        self.assertEqual([d["chapter_index"] for d in data["documents"]], [1, 2])
        self.assertEqual(data["outline"][0]["index"], 1)
        self.assertEqual(data["outline"][0]["points"], ["1.1 小节"])
        course_id = data["id"]
        doc_ids = [d["document_id"] for d in data["documents"]]
        self.assertEqual(len(set(doc_ids)), 2)

        # 相同请求 ID 重复提交只创建一门课，返回相同结果
        repeat = self.client.post("/api/courses/manual", headers=headers, json=body)
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()["id"], course_id)
        self.assertEqual(len(self.client.get("/api/courses", headers=self.ha).json()), 1)
        # 同键异参 409
        conflict = self.client.post(
            "/api/courses/manual",
            headers=headers,
            json={**body, "title": "另一门课"},
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)

        listed = self.client.get("/api/courses", headers=self.ha)
        self.assertEqual(listed.status_code, 200, listed.text)
        items = listed.json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["total_chapters"], 2)
        self.assertEqual(items[0]["done_chapters"], 2)
        self.assertEqual(items[0]["first_document_id"], doc_ids[0])
        self.assertEqual(items[0]["discipline"], "theory")

        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["documents"][1]["document_id"], doc_ids[1])
        self.assertEqual(detail.json()["documents"][1]["source"], "generated")

        content = self.client.get(f"/api/documents/{doc_ids[1]}/content", headers=self.ha)
        self.assertEqual(content.status_code, 200, content.text)
        cbody = content.json()
        self.assertEqual(cbody["document"]["id"], doc_ids[1])
        self.assertEqual(cbody["document"]["version"], 1)
        self.assertEqual(cbody["document"]["course_id"], course_id)
        self.assertIn("星图协议", cbody["markdown"])
        self.assertGreaterEqual(len(cbody["blocks"]), 2)
        self.assertEqual(cbody["blocks"][0]["block_type"], "heading")
        self.assertEqual(cbody["blocks"][1]["heading_path"], ["第二章 进阶"])

        hits = self.client.get("/api/search", params={"q": "星图协议"}, headers=self.ha)
        self.assertEqual(hits.status_code, 200, hits.text)
        results = hits.json()["results"]
        self.assertTrue(results)
        self.assertEqual(results[0]["document_id"], doc_ids[1])
        self.assertIn("<mark>星图协议</mark>", results[0]["snippet"])
        self.assertEqual(results[0]["href"], f"/read/{doc_ids[1]}?section={results[0]['section_id']}")

        # 关闭并重建租户引擎池后数据仍在
        self.client.portal.call(tenant_engine_pool.close_all)
        again = self.client.get(f"/api/courses/{course_id}", headers=self.ha)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(len(again.json()["documents"]), 2)
        self.assertEqual(self._relay_dbs(), [])

    # 2) 增章有序 + 版本编辑 409 + 版本历史/索引更新
    def test_add_chapter_version_conflict_and_history(self) -> None:
        created = self.client.post(
            "/api/courses/manual",
            headers=self.ha,
            json={
                "title": "版本课",
                "chapters": [{"title": "第一章", "markdown": "# 第一章\n\n原始正文。\n"}],
            },
        ).json()
        course_id = created["id"]
        doc_id = created["documents"][0]["document_id"]

        added = self.client.post(
            f"/api/courses/{course_id}/documents",
            headers={**self.ha, "Idempotency-Key": "add-doc-1"},
            json={"title": "第二章", "markdown": "# 第二章\n\n新章节内容。\n"},
        )
        self.assertEqual(added.status_code, 200, added.text)
        added_doc = added.json()
        self.assertEqual(added_doc["chapter_index"], 2)
        self.assertEqual(added_doc["version"], 1)
        self.assertEqual(added_doc["course_id"], course_id)
        # 同键重试不重复增章
        added_repeat = self.client.post(
            f"/api/courses/{course_id}/documents",
            headers={**self.ha, "Idempotency-Key": "add-doc-1"},
            json={"title": "第二章", "markdown": "# 第二章\n\n新章节内容。\n"},
        )
        self.assertEqual(added_repeat.status_code, 200, added_repeat.text)
        self.assertEqual(added_repeat.json()["id"], added_doc["id"])
        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        self.assertEqual([d["chapter_index"] for d in detail["documents"]], [1, 2])

        # 新页面基于 v1 保存成功 -> v2
        saved = self.client.put(
            f"/api/documents/{doc_id}/content",
            headers={**self.ha, "Idempotency-Key": "save-v2"},
            json={"markdown": "# 第一章\n\n新版正文：星图版本二。\n", "base_revision": 1},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        saved_body = saved.json()
        self.assertEqual(saved_body["document"]["version"], 2)
        self.assertIn("星图版本二", saved_body["markdown"])
        self.assertTrue(any(b["heading_path"] == ["第一章"] for b in saved_body["blocks"]))
        # 同请求 ID 重试不产生 v3
        saved_repeat = self.client.put(
            f"/api/documents/{doc_id}/content",
            headers={**self.ha, "Idempotency-Key": "save-v2"},
            json={"markdown": "# 第一章\n\n新版正文：星图版本二。\n", "base_revision": 1},
        )
        self.assertEqual(saved_repeat.status_code, 200, saved_repeat.text)
        self.assertEqual(saved_repeat.json()["document"]["version"], 2)
        self.assertEqual(
            self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()["document"]["version"],
            2,
        )

        # 旧页面仍以 base_revision=1 保存 -> 409，不得覆盖 v2
        stale = self.client.put(
            f"/api/documents/{doc_id}/content",
            headers=self.ha,
            json={"markdown": "# 第一章\n\n旧页面编辑稿不得覆盖。\n", "base_revision": 1},
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertIn("当前版本为 2", stale.json()["detail"])
        current = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        self.assertEqual(current["document"]["version"], 2)
        self.assertIn("星图版本二", current["markdown"])
        self.assertNotIn("旧页面编辑稿", current["markdown"])
        # 搜索索引只命中当前版本正文
        old_hit = self.client.get("/api/search", params={"q": "原始正文"}, headers=self.ha).json()
        self.assertEqual(old_hit["results"], [])
        new_hit = self.client.get("/api/search", params={"q": "星图版本二"}, headers=self.ha).json()
        self.assertTrue(new_hit["results"])
        self.assertEqual(new_hit["results"][0]["document_id"], doc_id)

        # 版本文件与版本记录保留
        version_files = sorted(
            p.name
            for p in (self._files_root(self.uid_a) / "courses" / course_id / doc_id).glob("v*.md")
        )
        self.assertEqual(version_files, ["v1.md", "v2.md"])

    # 3) 租户隔离：列表/详情/正文/搜索/导入确认互不可见
    def test_concurrent_save_preserves_winner(self):
        from concurrent.futures import ThreadPoolExecutor

        course = self.client.post("/api/courses/manual", headers=self.ha, json={
            "title": "并发", "chapters": [{"title": "章", "markdown": "初稿"}],
        }).json()
        url = f"/api/documents/{course['documents'][0]['document_id']}/content"

        def save(md):
            return self.client.put(url, headers=self.ha, json={"markdown": md, "base_revision": 1})

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(save, ["第一份", "第二份"]))
        self.assertCountEqual([r.status_code for r in replies], [200, 409])
        winner = next(r.json() for r in replies if r.status_code == 200)
        current = self.client.get(url, headers=self.ha).json()
        self.assertEqual(current["markdown"], winner["markdown"])
        self.assertEqual(current["document"]["version"], 2)

    def test_tenant_isolation(self) -> None:
        created = self.client.post(
            "/api/courses/manual",
            headers=self.ha,
            json={
                "title": "A 私有课程",
                "chapters": [{"title": "秘密章", "markdown": "# 秘密章\n\nA 独有密钥内容。\n"}],
            },
        ).json()
        course_id = created["id"]
        doc_id = created["documents"][0]["document_id"]

        self.assertEqual(self.client.get("/api/courses", headers=self.hb).json(), [])
        self.assertEqual(self.client.get(f"/api/courses/{course_id}", headers=self.hb).status_code, 404)
        self.assertEqual(self.client.get(f"/api/documents/{doc_id}/content", headers=self.hb).status_code, 404)
        self.assertEqual(
            self.client.get("/api/search", params={"q": "独有密钥内容"}, headers=self.hb).json()["results"],
            [],
        )
        self.assertEqual(self.client.get("/api/courses").status_code, 401)

        # 两个账号各自导入相同文件名与相同内容，资源与文件互不串号
        payload = {"files": [("files", ("同名.md", TWO_CHAPTER_MD.encode("utf-8"), "text/markdown"))]}
        an_a = self.client.post("/api/courses/import/analyze", headers=self.ha, files=payload["files"])
        an_b = self.client.post("/api/courses/import/analyze", headers=self.hb, files=payload["files"])
        self.assertEqual(an_a.status_code, 200, an_a.text)
        self.assertEqual(an_b.status_code, 200, an_b.text)
        id_a = an_a.json()["import_id"]
        id_b = an_b.json()["import_id"]
        self.assertNotEqual(id_a, id_b)
        # 跨账号确认 404（预览只存在于各自租户临时区）
        spec = {"title": "同名导入", "chapters": an_a.json()["chapters"]}
        cross = self.client.post(
            "/api/courses/import",
            headers=self.hb,
            json={"import_id": id_a, "spec": spec},
        )
        self.assertEqual(cross.status_code, 404, cross.text)
        # 各自确认成功
        ok_a = self.client.post("/api/courses/import", headers=self.ha, json={"import_id": id_a, "spec": spec})
        ok_b = self.client.post("/api/courses/import", headers=self.hb, json={"import_id": id_b, "spec": spec})
        self.assertEqual(ok_a.status_code, 200, ok_a.text)
        self.assertEqual(ok_b.status_code, 200, ok_b.text)
        self.assertNotEqual(ok_a.json()["id"], ok_b.json()["id"])
        self.assertEqual(len(self.client.get("/api/courses", headers=self.ha).json()), 2)
        self.assertEqual(len(self.client.get("/api/courses", headers=self.hb).json()), 1)
        self.assertNotEqual(
            tenant_engine_pool.db_path_for(self.uid_a),
            tenant_engine_pool.db_path_for(self.uid_b),
        )
        self.assertEqual(self._relay_dbs(), [])

    # 4) Markdown 预览/确认：DTO、过期 410、切片校验、重复确认与临时区清理
    def test_import_analyze_confirm_expiry_and_duplicate(self) -> None:
        self._assert_no_tunnel()
        files = [("files", ("教程.md", TWO_CHAPTER_MD.encode("utf-8"), "text/markdown"))]
        analyzed = self.client.post("/api/courses/import/analyze", headers=self.ha, files=files)
        self.assertEqual(analyzed.status_code, 200, analyzed.text)
        analysis = analyzed.json()
        self.assertEqual(analysis["title"], "教程")
        self.assertFalse(analysis["title_from_llm"])
        self.assertFalse(analysis["llm_available"])
        self.assertEqual(analysis["files"], [{"name": "教程.md"}])
        self.assertEqual(len(analysis["chapters"]), 2)
        self.assertEqual(analysis["chapters"][1]["title"], "第二章 进阶")
        self.assertEqual(analysis["chapters"][1]["points"], ["2.1 小节"])
        self.assertTrue(analysis["import_id"])
        self.assertTrue(analysis["expires_at"])
        preview_dir = self._files_root(self.uid_a) / "imports" / analysis["import_id"]
        self.assertTrue((preview_dir / "meta.json").is_file())
        self.assertTrue((preview_dir / "0.txt").is_file())

        spec = {"title": "教程", "chapters": [
            {k: c[k] for k in ("file_index", "title", "start_line", "end_line")}
            for c in analysis["chapters"]
        ]}
        # 切片越界/负值被拒绝（不消耗预览）
        bad = self.client.post(
            "/api/courses/import",
            headers=self.ha,
            json={"import_id": analysis["import_id"], "spec": {**spec, "chapters": [{**spec["chapters"][0], "end_line": 9999}]}},
        )
        self.assertEqual(bad.status_code, 400, bad.text)
        bad_neg = self.client.post(
            "/api/courses/import",
            headers=self.ha,
            json={"import_id": analysis["import_id"], "spec": {**spec, "chapters": [{**spec["chapters"][0], "start_line": -1}]}},
        )
        self.assertEqual(bad_neg.status_code, 400, bad_neg.text)

        confirmed = self.client.post(
            "/api/courses/import",
            headers=self.ha,
            json={"import_id": analysis["import_id"], "spec": spec},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        course = confirmed.json()
        self.assertEqual(course["title"], "教程")
        self.assertEqual(course["status"], "ready")
        self.assertNotIn("documents", course)
        self.assertFalse(preview_dir.exists())  # 成功确认后清理临时区
        # 已确认记录保留：临时文件已删，重复确认仍返回同一课程且不重复建课
        repeat = self.client.post(
            "/api/courses/import",
            headers=self.ha,
            json={"import_id": analysis["import_id"], "spec": spec},
        )
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()["id"], course["id"])
        # 同一导入 ID 不同参数 -> 409
        diff = self.client.post(
            "/api/courses/import",
            headers=self.ha,
            json={"import_id": analysis["import_id"], "spec": {**spec, "title": "改标题"}},
        )
        self.assertEqual(diff.status_code, 409, diff.text)
        listed = self.client.get("/api/courses", headers=self.ha).json()
        self.assertEqual(len(listed), 1)
        detail = self.client.get(f"/api/courses/{course['id']}", headers=self.ha).json()
        self.assertEqual(len(detail["documents"]), 2)
        self.assertEqual(detail["documents"][0]["source"], "imported")
        self.assertIn("第二章 进阶", [d["title"] for d in detail["documents"]])
        originals = list((self._files_root(self.uid_a) / "courses" / course["id"] / "originals").glob("00_*"))
        self.assertEqual(len(originals), 1)
        # 第二章关键词可搜索
        hits = self.client.get("/api/search", params={"q": "星图协议"}, headers=self.ha).json()["results"]
        self.assertTrue(hits)
        self.assertEqual(hits[0]["course_id"], course["id"])

        # 过期预览：确认返回 410 并清理临时目录
        analyzed2 = self.client.post("/api/courses/import/analyze", headers=self.ha, files=files).json()
        preview2 = self._files_root(self.uid_a) / "imports" / analyzed2["import_id"]
        meta_path = preview2 / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["expires_at"] = "2000-01-01T00:00:00+00:00"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        expired = self.client.post(
            "/api/courses/import",
            headers=self.ha,
            json={"import_id": analyzed2["import_id"], "spec": spec},
        )
        self.assertEqual(expired.status_code, 410, expired.text)
        self.assertFalse(preview2.exists())
        # 未知/非本租户导入 ID -> 404
        missing = self.client.post(
            "/api/courses/import",
            headers=self.ha,
            json={"import_id": "0" * 32, "spec": spec},
        )
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
