"""批次 1 定向验收：云端批注 CRUD/重定位/幂等 + 单课与账号导出 + 隔离/重启/禁用删号。"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.main import app
from server.tenancy import delete_tenant_storage
from server.tenant_db import tenant_engine_pool


class CloudAnnotationsAndExportsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        self.addCleanup(self._restore_secret_env)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="账号A")
        self.user_b, self.key_b = self.env.create_user(name="账号B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}

    def _exit_client(self) -> None:
        try:
            self.client.portal.call(tenant_engine_pool.close_all)
        finally:
            self.client.__exit__(None, None, None)

    def _restore_secret_env(self) -> None:
        if self._old_secret_env is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret_env

    def _relay_dbs(self) -> list[Path]:
        return list(self.env.tmp_dir.rglob("relay.db"))

    def _create_course(self, headers: dict[str, str], *, title="星图课程", chapters=None):
        body = {
            "title": title,
            "chapters": chapters
            or [
                {
                    "title": "第一章 基础",
                    "markdown": (
                        "# 第一章 基础\n\n"
                        "第一段：核心概念锚点。\n\n"
                        "第二段：需要保留的段落。\n"
                    ),
                }
            ],
        }
        resp = self.client.post("/api/courses/manual", headers=headers, json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        course = resp.json()
        return course, course["documents"][0]["document_id"]

    def _content_blocks(self, headers: dict[str, str], doc_id: str):
        resp = self.client.get(f"/api/documents/{doc_id}/content", headers=headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    # 1) 批注 CRUD + 请求键幂等 + 重启保留 + 跨账号隔离
    def test_annotation_crud_idempotency_restart_and_isolation(self) -> None:
        course_a, doc_a = self._create_course(self.ha)
        content = self._content_blocks(self.ha, doc_a)
        sec_para = content["blocks"][1]["id"]
        sec_para2 = content["blocks"][2]["id"]
        self.assertEqual(content["blocks"][1]["block_type"], "paragraph")

        create_body = {
            "section_id": sec_para,
            "exact": "第一段：核心概念锚点。",
            "prefix": "",
            "suffix": "",
            "start_offset": 0,
            "end_offset": 11,
            "color": "yellow",
            "note": "初版笔记",
        }
        create_headers = {**self.ha, "Idempotency-Key": "ann-create-1"}
        created = self.client.post(
            f"/api/documents/{doc_a}/annotations", headers=create_headers, json=create_body
        )
        self.assertEqual(created.status_code, 200, created.text)
        created_body = created.json()
        ann = created_body["annotation"]
        ann_id = ann["id"]
        conv_id = created_body["conversation_id"]
        self.assertEqual(ann["document_id"], doc_a)
        self.assertEqual(ann["section_id"], sec_para)
        self.assertEqual(ann["version"], 1)
        self.assertEqual(ann["status"], "active")
        self.assertEqual(ann["color"], "yellow")
        self.assertEqual(ann["note"], "初版笔记")
        self.assertEqual(ann["exact"], create_body["exact"])
        self.assertTrue(conv_id)

        repeat = self.client.post(
            f"/api/documents/{doc_a}/annotations", headers=create_headers, json=create_body
        )
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()["annotation"]["id"], ann_id)
        self.assertEqual(repeat.json()["conversation_id"], conv_id)
        conflict = self.client.post(
            f"/api/documents/{doc_a}/annotations",
            headers=create_headers,
            json={**create_body, "note": "不同参数"},
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)

        second = self.client.post(
            f"/api/documents/{doc_a}/annotations",
            headers=self.ha,
            json={
                "section_id": sec_para2,
                "exact": "第二段：需要保留的段落。",
                "start_offset": 0,
                "end_offset": 11,
                "color": "blue",
                "note": None,
            },
        )
        self.assertEqual(second.status_code, 200, second.text)
        second_id = second.json()["annotation"]["id"]
        listed = self.client.get(f"/api/documents/{doc_a}/annotations", headers=self.ha)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(len(listed.json()), 2)
        self.assertEqual(
            self.client.get(f"/api/annotations/{ann_id}/conversation", headers=self.ha).json(),
            {"conversation_id": conv_id},
        )

        patch_headers = {**self.ha, "Idempotency-Key": "ann-patch-1"}
        patched = self.client.patch(
            f"/api/annotations/{ann_id}",
            headers=patch_headers,
            json={"color": "green", "note": "更新后的笔记"},
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertEqual(patched.json()["color"], "green")
        self.assertEqual(patched.json()["note"], "更新后的笔记")
        patched_repeat = self.client.patch(
            f"/api/annotations/{ann_id}",
            headers=patch_headers,
            json={"color": "green", "note": "更新后的笔记"},
        )
        self.assertEqual(patched_repeat.status_code, 200, patched_repeat.text)
        self.assertEqual(patched_repeat.json()["note"], "更新后的笔记")
        patch_conflict = self.client.patch(
            f"/api/annotations/{ann_id}",
            headers=patch_headers,
            json={"color": "pink"},
        )
        self.assertEqual(patch_conflict.status_code, 409, patch_conflict.text)
        bad_anchor = self.client.patch(
            f"/api/annotations/{ann_id}",
            headers=self.ha,
            json={"anchor": {"section_id": "bad-section", "exact": "x"}},
        )
        self.assertEqual(bad_anchor.status_code, 400, bad_anchor.text)
        reanchor = self.client.patch(
            f"/api/annotations/{ann_id}",
            headers=self.ha,
            json={
                "anchor": {
                    "section_id": sec_para2,
                    "exact": "第二段：需要保留的段落。",
                    "start_offset": 0,
                    "end_offset": 5,
                }
            },
        )
        self.assertEqual(reanchor.status_code, 200, reanchor.text)
        self.assertEqual(reanchor.json()["section_id"], sec_para2)
        self.assertEqual(reanchor.json()["status"], "active")
        # 把第一条重新挂回原段落，方便后续正文编辑重定位断言
        reanchor_back = self.client.patch(
            f"/api/annotations/{ann_id}",
            headers=self.ha,
            json={
                "anchor": {
                    "section_id": sec_para,
                    "exact": "第一段：核心概念锚点。",
                    "start_offset": 0,
                    "end_offset": 11,
                }
            },
        )
        self.assertEqual(reanchor_back.status_code, 200, reanchor_back.text)

        delete_headers = {**self.ha, "Idempotency-Key": "ann-del-1"}
        deleted = self.client.delete(f"/api/annotations/{second_id}", headers=delete_headers)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {"ok": True})
        deleted_repeat = self.client.delete(
            f"/api/annotations/{second_id}", headers=delete_headers
        )
        self.assertEqual(deleted_repeat.status_code, 200, deleted_repeat.text)
        self.assertEqual(
            self.client.delete(f"/api/annotations/{second_id}", headers=self.ha).status_code,
            404,
        )
        remaining = self.client.get(f"/api/documents/{doc_a}/annotations", headers=self.ha).json()
        self.assertEqual([a["id"] for a in remaining], [ann_id])

        # 引擎池关闭重建（模拟重启）后仍只剩另一条批注
        self.client.portal.call(tenant_engine_pool.close_all)
        after_restart = self.client.get(f"/api/documents/{doc_a}/annotations", headers=self.ha)
        self.assertEqual(after_restart.status_code, 200, after_restart.text)
        self.assertEqual([a["id"] for a in after_restart.json()], [ann_id])
        self.assertEqual(after_restart.json()[0]["note"], "更新后的笔记")
        self.assertEqual(
            self.client.get(f"/api/annotations/{ann_id}/conversation", headers=self.ha).json(),
            {"conversation_id": conv_id},
        )

        # 跨账号隔离：B 看不到/改不了/删不了 A 的文档与批注
        self.assertEqual(
            self.client.get(f"/api/documents/{doc_a}/annotations", headers=self.hb).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/documents/{doc_a}/annotations",
                headers=self.hb,
                json=create_body,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/annotations/{ann_id}", headers=self.hb, json={"note": "hack"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f"/api/annotations/{ann_id}", headers=self.hb).status_code,
            404,
        )
        self.assertEqual(self.client.get("/api/courses", headers=self.hb).json(), [])
        self.assertEqual(self._relay_dbs(), [])

    # 2) 编辑章节时批注重定位 / 待重定位
    def test_annotation_reanchor_on_chapter_edit(self) -> None:
        course, doc_id = self._create_course(self.ha)
        content = self._content_blocks(self.ha, doc_id)
        sec_a = content["blocks"][1]["id"]
        created = self.client.post(
            f"/api/documents/{doc_id}/annotations",
            headers=self.ha,
            json={
                "section_id": sec_a,
                "exact": "第一段：核心概念锚点。",
                "start_offset": 0,
                "end_offset": 11,
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        ann_id = created.json()["annotation"]["id"]

        # v2：在前面插入段落并改写第二段，锚点段落原文不变 -> 保持 active 且 section_id 继承
        v2 = (
            "# 第一章 基础\n\n新增开头段落。\n\n"
            "第一段：核心概念锚点。\n\n第二段：更新后的内容。\n"
        )
        saved = self.client.put(
            f"/api/documents/{doc_id}/content",
            headers=self.ha,
            json={"markdown": v2, "base_revision": 1},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        anns_v2 = self.client.get(f"/api/documents/{doc_id}/annotations", headers=self.ha).json()
        self.assertEqual(anns_v2[0]["status"], "active")
        self.assertEqual(anns_v2[0]["section_id"], sec_a)
        self.assertIn(sec_a, [b["id"] for b in saved.json()["blocks"]])

        # v3：删除锚点段落 -> 转为 orphan（待重新定位）
        v3 = "# 第一章 基础\n\n新增开头段落。\n\n第二段：更新后的内容。\n"
        saved3 = self.client.put(
            f"/api/documents/{doc_id}/content",
            headers=self.ha,
            json={"markdown": v3, "base_revision": 2},
        )
        self.assertEqual(saved3.status_code, 200, saved3.text)
        anns_v3 = self.client.get(f"/api/documents/{doc_id}/annotations", headers=self.ha).json()
        self.assertEqual(anns_v3[0]["id"], ann_id)
        self.assertEqual(anns_v3[0]["status"], "orphan")
        self.assertNotIn(
            anns_v3[0]["section_id"], [b["id"] for b in saved3.json()["blocks"]]
        )

        # 手动重新挂载到新段落 -> 恢复 active
        new_para = next(b for b in saved3.json()["blocks"] if b["block_type"] == "paragraph")
        rebound = self.client.patch(
            f"/api/annotations/{ann_id}",
            headers=self.ha,
            json={
                "anchor": {
                    "section_id": new_para["id"],
                    "exact": "第二段：更新后的内容。",
                    "start_offset": 0,
                    "end_offset": 5,
                }
            },
        )
        self.assertEqual(rebound.status_code, 200, rebound.text)
        self.assertEqual(rebound.json()["status"], "active")
        self.assertEqual(rebound.json()["section_id"], new_para["id"])

    # 3) 单课导出安全转义 + 账号导出 JSON/ZIP 不含凭据 + 隔离/重启/禁用删号
    def test_exports_safety_isolation_restart_disable_delete(self) -> None:
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        secret = "sk-EXPORT-SECRET-1234"
        put_settings = self.client.put(
            "/api/settings",
            headers=self.ha,
            json={
                "llm": {
                    "base_url": "https://api.example/v1",
                    "model": "secret-model",
                    "api_key": secret,
                },
                "preferences": {"adhd_mode": "a"},
            },
        )
        self.assertEqual(put_settings.status_code, 200, put_settings.text)

        evil_title = '<script>alert("title")</script>课程'
        evil_md = (
            "# 第一章 <b>章</b>\n\n"
            '正文 <script>alert("md")</script> 与 **加粗** 内容。\n'
        )
        course_resp = self.client.post(
            "/api/courses/manual",
            headers=self.ha,
            json={
                "title": evil_title,
                "chapters": [{"title": "<b>章</b>标题", "markdown": evil_md}],
            },
        )
        self.assertEqual(course_resp.status_code, 200, course_resp.text)
        course_id = course_resp.json()["id"]
        doc_id = course_resp.json()["documents"][0]["document_id"]
        blocks = self._content_blocks(self.ha, doc_id)["blocks"]
        para_block = next(b for b in blocks if b["block_type"] == "paragraph")
        ann = self.client.post(
            f"/api/documents/{doc_id}/annotations",
            headers=self.ha,
            json={
                "section_id": para_block["id"],
                "exact": '正文 <script>alert("md")</script> 与 **加粗** 内容。',
                "start_offset": 0,
                "end_offset": 10,
                "color": "pink",
                "note": '<img src=x onerror=alert(1)> 笔记',
            },
        )
        self.assertEqual(ann.status_code, 200, ann.text)
        ann_id = ann.json()["annotation"]["id"]

        # 另一账号课程不得进入 A 的导出
        course_b, doc_b = self._create_course(
            self.hb,
            title="B私有课程",
            chapters=[{"title": "B章", "markdown": "# B章\n\nB独有正文SECRETB。\n"}],
        )

        md_resp = self.client.get(f"/api/courses/{course_id}/export.md", headers=self.ha)
        self.assertEqual(md_resp.status_code, 200, md_resp.text)
        self.assertIn("attachment", md_resp.headers.get("content-disposition", "").lower())
        md_text = md_resp.content.decode("utf-8")
        self.assertIn(evil_title, md_text)
        self.assertIn("加粗", md_text)
        self.assertNotIn("B独有正文SECRETB", md_text)

        html_resp = self.client.get(f"/api/courses/{course_id}/export.html", headers=self.ha)
        self.assertEqual(html_resp.status_code, 200, html_resp.text)
        self.assertIn("text/html", html_resp.headers.get("content-type", ""))
        html_text = html_resp.content.decode("utf-8")
        self.assertNotIn('<script>alert("title")</script>', html_text)
        self.assertNotIn('<script>alert("md")</script>', html_text)
        self.assertNotIn("<b>章</b>", html_text)
        self.assertIn("&lt;script&gt;", html_text)
        self.assertIn("&lt;b&gt;章&lt;/b&gt;", html_text)

        notes_resp = self.client.get(
            f"/api/courses/{course_id}/export-notes.md", headers=self.ha
        )
        self.assertEqual(notes_resp.status_code, 200, notes_resp.text)
        notes_text = notes_resp.content.decode("utf-8")
        self.assertIn(evil_title, notes_text)
        self.assertIn("笔记", notes_text)
        self.assertIn("onerror=alert(1)", notes_text)
        self.assertIn("pink", notes_text)

        # 关闭引擎池后导出仍可用（重启）
        self.client.portal.call(tenant_engine_pool.close_all)
        exp_json = self.client.get("/api/relay/export?format=json", headers=self.ha)
        self.assertEqual(exp_json.status_code, 200, exp_json.text)
        payload = exp_json.json()
        self.assertEqual(payload["user"]["id"], self.uid_a)
        self.assertEqual(payload["user"]["name"], "账号A")
        self.assertEqual(payload["workspace_id"], self.uid_a)
        self.assertEqual([c["id"] for c in payload["courses"]], [course_id])
        self.assertEqual(len(payload["documents"]), 1)
        self.assertIn("加粗", payload["documents"][0]["content_md"])
        self.assertEqual([a["id"] for a in payload["annotations"]], [ann_id])
        raw_json = exp_json.text
        self.assertNotIn(secret, raw_json)
        self.assertNotIn("api_key", raw_json)
        self.assertNotIn("secret-model", raw_json)
        self.assertNotIn("B独有正文SECRETB", raw_json)
        self.assertNotIn("B私有课程", raw_json)

        exp_zip = self.client.get("/api/relay/export?format=zip", headers=self.ha)
        self.assertEqual(exp_zip.status_code, 200, exp_zip.text)
        self.assertEqual(exp_zip.headers.get("content-type"), "application/zip")
        with zipfile.ZipFile(io.BytesIO(exp_zip.content)) as zf:
            names = zf.namelist()
            self.assertIn("backup.json", names)
            md_names = [n for n in names if n.endswith(".md")]
            self.assertTrue(md_names)
            backup = json.loads(zf.read("backup.json").decode("utf-8"))
            self.assertEqual(backup["user"]["id"], self.uid_a)
            self.assertEqual([a["id"] for a in backup["annotations"]], [ann_id])
            all_text = zf.read("backup.json").decode("utf-8") + "\n".join(
                zf.read(n).decode("utf-8") for n in md_names
            )
            self.assertNotIn(secret, all_text)
            self.assertNotIn("secret-model", all_text)
            self.assertNotIn("B独有正文SECRETB", all_text)
            self.assertNotIn("B私有课程", all_text)

        # B 的导出只含自己的数据
        b_json = self.client.get("/api/relay/export?format=json", headers=self.hb).json()
        self.assertEqual([c["id"] for c in b_json["courses"]], [course_b["id"]])
        self.assertNotIn(evil_title, json.dumps(b_json, ensure_ascii=False))
        self.assertNotIn("核心概念锚点", json.dumps(b_json, ensure_ascii=False))

        # 禁用账号：原凭据访问批注/导出均 401；另一账号不受影响
        admin_db.update_api_user(self.uid_a, enabled=False)
        self.assertEqual(
            self.client.get(f"/api/documents/{doc_id}/annotations", headers=self.ha).status_code,
            401,
        )
        self.assertEqual(
            self.client.get("/api/relay/export?format=json", headers=self.ha).status_code,
            401,
        )
        self.assertEqual(
            self.client.get("/api/courses", headers=self.hb).status_code, 200
        )
        # 禁用后永久删除：租户目录清理、旧凭据拒绝、无 relay.db
        admin_db.mark_api_user_deleting(self.uid_a)
        self.client.portal.call(tenant_engine_pool.close_tenant, self.uid_a)
        delete_tenant_storage(self.uid_a)
        admin_db.delete_api_user(self.uid_a)
        self.assertFalse(tenant_engine_pool.tenant_dir(self.uid_a).exists())
        self.assertEqual(
            self.client.get("/api/relay/export?format=json", headers=self.ha).status_code,
            401,
        )
        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
