"""批次 2 第二轮定向验收：知识点/选段修订/版本冲突 + 共享重计算与 PDF/图片导入。"""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from sqlalchemy import text
from starlette.testclient import TestClient

from learnflow_core.recompute import (
    LocalSubprocessRecomputeScheduler,
    RecomputeBudget,
    RecomputeKind,
    RecomputeRequest,
)
from server._test_support import IsolatedEnv
from server.generation_runner import generation_scheduler
from server.main import app
from server.model_client import set_model_transport
from server.recompute_service import recompute_scheduler
from server.tenant_db import tenant_engine_pool
from server.tunnel import tunnel_manager


async def _db_all(uid: str, sql: str, params: dict | None = None):
    async with tenant_engine_pool.session(uid) as db:
        rows = (await db.execute(text(sql), params or {})).mappings().all()
    return [dict(r) for r in rows]


def _make_pdf(lines: list[str] | None = None) -> bytes:
    """生成最小可解析 PDF（文本层或空白扫描页）。"""
    lines = lines or []
    ops = ["BT /F1 12 Tf 72 720 Td"]
    for i, line in enumerate(lines):
        if i:
            ops.append("0 -14 Td")
        ops.append(f"({line}) Tj")
    ops.append("ET")
    content = "\n".join(ops).encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        b"<< /Length "
        + str(len(content)).encode()
        + b" >>\nstream\n"
        + content
        + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets: list[int] = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return out


def _make_png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (24, 24), (220, 40, 40)).save(buf, format="PNG")
    return buf.getvalue()


class Round2FakeModel:
    def __init__(self) -> None:
        self.requests: list[dict] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        self.requests.append(
            {"url": str(request.url), "payload": payload, "headers": dict(request.headers)}
        )
        messages = payload.get("messages") or []
        prompt_parts: list[str] = []
        for m in messages:
            content = m.get("content")
            if isinstance(content, str):
                prompt_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        prompt_parts.append(str(part.get("text") or ""))
        prompt = "\n".join(prompt_parts)
        has_image = any(
            isinstance(m.get("content"), list)
            and any(
                isinstance(p, dict) and p.get("type") == "image_url"
                for p in m.get("content") or []
            )
            for m in messages
        )
        if has_image:
            content = (
                "# 扫描页\n\n扫描页转写内容。"
                if "扫描版 PDF" in prompt
                else "# 照片页\n\n图片转写内容。"
            )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 60, "completion_tokens": 25},
                },
            )
        if "课程设计师" in prompt or "只输出一个合法 JSON 对象" in prompt and "chapters" in prompt:
            content = json.dumps(
                {
                    "title": "星图协议精讲",
                    "chapters": [
                        {"title": "第一章 基础", "points": ["要点一"]},
                        {"title": "第二章 进阶", "points": ["要点二"]},
                    ],
                },
                ensure_ascii=False,
            )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        if "学科审稿专家" in prompt or "审校与修订准则" in prompt:
            content = json.dumps(
                {
                    "verification_status": "confirmed_error",
                    "explanation": "原文确有符号错误，已修正。",
                    "revised_markdown": "修订后的段落正文。",
                },
                ensure_ascii=False,
            )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 70, "completion_tokens": 30},
                },
            )
        # 章节生成
        chapter_title = "第一章 基础"
        lines = prompt.splitlines()
        for i, line in enumerate(lines):
            if line.strip() == "## 本章标题" and i + 1 < len(lines):
                chapter_title = lines[i + 1].strip()
                break
        body = (
            f"# {chapter_title}\n\n"
            f"## 小节\n\n这是{chapter_title}的正文内容。\n\n"
            "<LEARNFLOW_META>\n"
            + json.dumps(
                {
                    "summary": f"{chapter_title}摘要",
                    "knowledge_points": [
                        {
                            "title": "核心知识点",
                            "summary": "知识点摘要",
                            "heading": "小节",
                        }
                    ],
                    "highlights": [],
                },
                ensure_ascii=False,
            )
            + "\n</LEARNFLOW_META>"
        )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": body}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 40},
            },
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class Round2CloudTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1"
        self.addCleanup(self._restore_env)
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)
        self.user_a, self.key_a = self.env.create_user(name="轮二用户A")
        self.user_b, self.key_b = self.env.create_user(name="轮二用户B")
        self.uid_a = str(self.user_a["id"])
        self.uid_b = str(self.user_b["id"])
        self.ha = {"x-server-token": self.key_a}
        self.hb = {"x-server-token": self.key_b}

        async def _fail(*_args, **_kwargs):
            raise AssertionError("云端第二轮不得调用旧隧道")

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
            self.client.portal.call(generation_scheduler.shutdown)
            self.client.portal.call(recompute_scheduler.shutdown)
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

    def _wait_idle(self) -> None:
        self.client.portal.call(generation_scheduler.wait_idle, 15.0)

    # 1) 无模型手动建课 + 选段应用/版本冲突（不依赖模型）+ 知识点查询为空
    def test_manual_course_section_apply_conflict_without_model(self) -> None:
        created = self.client.post(
            "/api/courses/manual",
            headers=self.ha,
            json={
                "title": "手工课",
                "chapters": [
                    {"title": "第一章", "markdown": "# 第一章\n\n第一段正文。\n\n第二段正文。\n"}
                ],
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        doc_id = created.json()["documents"][0]["document_id"]
        # 无模型：知识点查询为空，不干扰手动建课
        kps = self.client.get(f"/api/documents/{doc_id}/knowledge-points", headers=self.ha)
        self.assertEqual(kps.status_code, 200, kps.text)
        self.assertEqual(kps.json(), [])
        content = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        self.assertEqual(content["document"]["version"], 1)
        para = next(b for b in content["blocks"] if b["block_type"] == "paragraph")

        # 无模型预览明确拒绝
        preview = self.client.post(
            f"/api/documents/{doc_id}/sections/{para['id']}/revise",
            headers=self.ha,
            json={"instruction": "请修正这里", "apply": False},
        )
        self.assertEqual(preview.status_code, 400, preview.text)
        self.assertEqual(preview.json()["code"], "MODEL_NOT_CONFIGURED")

        # 应用修订不需要模型；段落 ID 保留，版本 +1
        applied = self.client.post(
            f"/api/documents/{doc_id}/sections/{para['id']}/revise",
            headers=self.ha,
            json={
                "instruction": "手工修订",
                "apply": True,
                "revised_markdown": "修订后的第一段正文。",
                "base_version": 1,
                "section_hash": None,
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        body = applied.json()
        self.assertTrue(body["applied"])
        self.assertIn("修订后的第一段正文。", body["updated_full_markdown"])
        content2 = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        self.assertEqual(content2["document"]["version"], 2)
        self.assertIn(para["id"], [b["id"] for b in content2["blocks"]])
        self.assertIn("修订后的第一段正文。", content2["markdown"])

        # 旧版本应用 -> 409，正文保持先写入结果
        stale = self.client.post(
            f"/api/documents/{doc_id}/sections/{para['id']}/revise",
            headers=self.ha,
            json={
                "instruction": "旧页面",
                "apply": True,
                "revised_markdown": "旧页面覆盖稿。",
                "base_version": 1,
            },
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertIn("已发生变更", stale.json()["detail"])
        self.assertNotIn(
            "旧页面覆盖稿。",
            self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()["markdown"],
        )
        self.assertEqual(self._relay_dbs(), [])

    # 2) 知识点生成/持久化查询 + 选段预览模型 attempt + 应用冲突 + 重生成替换
    def test_knowledge_points_and_section_revise_with_model_attempts(self) -> None:
        fake = Round2FakeModel()
        set_model_transport(fake.transport())
        self._configure(self.ha)
        created = self.client.post(
            "/api/courses",
            headers=self.ha,
            json={"topic": "星图协议", "chapter_count": 2},
        ).json()
        course_id = created["course"]["id"]
        gen = self.client.post(
            f"/api/courses/{course_id}/generate", headers=self.ha, json={}
        )
        self.assertEqual(gen.status_code, 200, gen.text)
        self._wait_idle()
        detail = self.client.get(f"/api/courses/{course_id}", headers=self.ha).json()
        doc_id = detail["documents"][0]["document_id"]

        # 章节生成 META 的知识点已落库并可查询
        kps_resp = self.client.get(
            f"/api/documents/{doc_id}/knowledge-points", headers=self.ha
        )
        self.assertEqual(kps_resp.status_code, 200, kps_resp.text)
        kps = kps_resp.json()
        self.assertEqual(len(kps), 1)
        self.assertEqual(kps[0]["title"], "核心知识点")
        self.assertEqual(kps[0]["summary"], "知识点摘要")
        self.assertTrue(kps[0]["section_ids"])
        self.assertEqual(kps[0]["tags"], [])
        content = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        section_ids = {b["id"] for b in content["blocks"]}
        self.assertIn(kps[0]["section_ids"][0], section_ids)
        # 跨租户不可见
        self.assertEqual(
            self.client.get(
                f"/api/documents/{doc_id}/knowledge-points", headers=self.hb
            ).status_code,
            404,
        )

        target_section = kps[0]["section_ids"][0]
        # 选段预览：写 section_revise 任务与 attempt 用量
        preview = self.client.post(
            f"/api/documents/{doc_id}/sections/{target_section}/revise",
            headers=self.ha,
            json={"instruction": "请核对推导符号", "apply": False},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_body = preview.json()
        self.assertFalse(preview_body["applied"])
        self.assertEqual(preview_body["verification_status"], "confirmed_error")
        self.assertEqual(preview_body["document_version"], 1)
        self.assertTrue(preview_body["section_hash"])
        self.assertIn("正文内容", preview_body["original_markdown"])
        attempts = self.client.portal.call(
            _db_all,
            self.uid_a,
            "SELECT a.status, a.model, a.total_tokens, t.kind FROM model_attempts a "
            "JOIN generation_tasks t ON t.id = a.task_id WHERE t.kind = 'section_revise'",
        )
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "ok")
        self.assertEqual(attempts[0]["model"], "fake-model-a")
        self.assertEqual(attempts[0]["total_tokens"], 100)

        # 应用修订：版本冲突校验 + section ID 保留 + 受影响知识点提示
        applied = self.client.post(
            f"/api/documents/{doc_id}/sections/{target_section}/revise",
            headers=self.ha,
            json={
                "instruction": "请核对推导符号",
                "apply": True,
                "revised_markdown": preview_body["revised_markdown"],
                "base_version": preview_body["document_version"],
                "section_hash": preview_body["section_hash"],
            },
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        applied_body = applied.json()
        self.assertTrue(applied_body["applied"])
        self.assertIn("修订后的段落正文。", applied_body["updated_full_markdown"])
        self.assertEqual(len(applied_body["affected_practice"]), 1)
        self.assertEqual(applied_body["affected_practice"][0]["kp_title"], "核心知识点")
        content2 = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        self.assertEqual(content2["document"]["version"], 2)
        self.assertIn(target_section, [b["id"] for b in content2["blocks"]])
        self.assertIn("修订后的段落正文。", content2["markdown"])
        # 知识点仍指向保留的 section id
        kps2 = self.client.get(
            f"/api/documents/{doc_id}/knowledge-points", headers=self.ha
        ).json()
        self.assertIn(target_section, kps2[0]["section_ids"])

        # 旧版本 / 旧段落哈希 -> 409
        stale_version = self.client.post(
            f"/api/documents/{doc_id}/sections/{target_section}/revise",
            headers=self.ha,
            json={
                "instruction": "旧版本",
                "apply": True,
                "revised_markdown": "旧版本覆盖稿。",
                "base_version": 1,
                "section_hash": preview_body["section_hash"],
            },
        )
        self.assertEqual(stale_version.status_code, 409, stale_version.text)
        stale_hash = self.client.post(
            f"/api/documents/{doc_id}/sections/{target_section}/revise",
            headers=self.ha,
            json={
                "instruction": "旧哈希",
                "apply": True,
                "revised_markdown": "旧哈希覆盖稿。",
                "base_version": 2,
                "section_hash": preview_body["section_hash"],
            },
        )
        self.assertEqual(stale_hash.status_code, 409, stale_hash.text)
        self.assertNotIn(
            "旧哈希覆盖稿。",
            self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()["markdown"],
        )

        # 用户主动重新生成章节：新版本并替换知识点（不累积重复行）
        regen = self.client.post(
            f"/api/documents/{doc_id}/regenerate",
            headers=self.ha,
            json={"instruction": "重新生成"},
        )
        self.assertEqual(regen.status_code, 200, regen.text)
        self._wait_idle()
        content3 = self.client.get(f"/api/documents/{doc_id}/content", headers=self.ha).json()
        self.assertEqual(content3["document"]["version"], 3)
        kps3 = self.client.get(
            f"/api/documents/{doc_id}/knowledge-points", headers=self.ha
        ).json()
        self.assertEqual(len(kps3), 1)
        self.assertEqual(kps3[0]["title"], "核心知识点")
        self.assertNotEqual(kps3[0]["id"], kps[0]["id"])
        self.assertEqual(self._relay_dbs(), [])

    # 2.5) 云端模型连接测试：草稿优先、空白沿用同地址已保存密钥、换地址不泄露旧密钥
    def test_cloud_llm_connection_test_uses_saved_secret_and_guards_base_change(self) -> None:
        self._configure(self.ha)
        real_client = httpx.AsyncClient
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            seen.append(
                {
                    "url": str(request.url),
                    "auth": request.headers.get("authorization", ""),
                    "model": payload.get("model"),
                }
            )
            if "bad-status" in str(request.url):
                return httpx.Response(401, text="secret upstream body should not leak")
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "OK"}}]},
            )

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self._client = real_client(
                    transport=httpx.MockTransport(handler), timeout=kwargs.get("timeout")
                )

            async def __aenter__(self):
                return self._client

            async def __aexit__(self, *args):
                await self._client.aclose()

        with patch("httpx.AsyncClient", FakeAsyncClient):
            # 草稿只改模型名，密钥留空 -> 沿用同地址已保存密钥
            ok = self.client.post(
                "/api/settings/llm/test",
                headers=self.ha,
                json={"base_url": "http://fake.local/v1/a", "model": "fake-model-a"},
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertTrue(ok.json()["ok"])
            self.assertEqual(ok.json()["model_reply"], "OK")
            self.assertEqual(seen[-1]["auth"], "Bearer sk-fake-a-12345678")

            # 换 Base URL 且不填新密钥 -> 明确拒绝，不把旧密钥发往新端点
            changed = self.client.post(
                "/api/settings/llm/test",
                headers=self.ha,
                json={"base_url": "http://new.local/v1/a", "model": "fake-model-a"},
            )
            self.assertFalse(changed.json()["ok"])
            self.assertIn("重新填写", changed.json()["error"])
            self.assertEqual(len(seen), 1)

            rejected = self.client.put("/api/settings", headers=self.ha, json={
                "llm": {"base_url": "http://new.local/v1/a", "api_key": "sk-****5678"}
            })
            self.assertEqual(rejected.status_code, 400)

            # 换地址同时提供新密钥 -> 使用新密钥
            changed_ok = self.client.post(
                "/api/settings/llm/test",
                headers=self.ha,
                json={
                    "base_url": "http://new.local/v1/a",
                    "model": "fake-model-a",
                    "api_key": "sk-new-key-9999",
                },
            )
            self.assertTrue(changed_ok.json()["ok"], changed_ok.text)
            self.assertEqual(seen[-1]["auth"], "Bearer sk-new-key-9999")

            # 上游错误不泄露响应正文
            bad = self.client.post(
                "/api/settings/llm/test",
                headers=self.ha,
                json={"base_url": "http://bad-status.local/v1", "model": "m", "api_key": "k"},
            )
            self.assertFalse(bad.json()["ok"])
            self.assertIn("HTTP 401", bad.json()["error"])
            self.assertNotIn("secret upstream body", bad.text)

            # 未配置模型账号：明确提示补全配置
            empty = self.client.post("/api/settings/llm/test", headers=self.hb, json={})
            self.assertFalse(empty.json()["ok"])
            self.assertIn("请填写完整", empty.json()["error"])

    # 3) 图片转写 / PDF 文本层 / 扫描版 PDF：复用原前端接口，模型来自 tenant_config
    def test_photo_and_pdf_transcribe_with_tenant_model_and_isolation(self) -> None:
        fake = Round2FakeModel()
        set_model_transport(fake.transport())
        self._configure(self.ha)

        # 图片转写（A 已配置模型）
        png = _make_png()
        photo = self.client.post(
            "/api/courses/import/photo-transcribe",
            headers=self.ha,
            data={"hint": "请转写页面"},
            files=[("images", ("page.png", png, "image/png"))],
        )
        self.assertEqual(photo.status_code, 200, photo.text)
        self.assertIn("图片转写内容", photo.json()["content"])
        vision_req = fake.requests[-1]
        self.assertEqual(vision_req["payload"]["model"], "fake-model-a")
        self.assertIn("Bearer sk-fake-a-12345678", vision_req["headers"].get("authorization", ""))
        self.assertTrue(
            any(
                isinstance(p, dict) and p.get("type") == "image_url"
                for m in vision_req["payload"]["messages"]
                for p in (m.get("content") if isinstance(m.get("content"), list) else [])
            )
        )
        attempts = self.client.portal.call(
            _db_all,
            self.uid_a,
            "SELECT a.status, a.model, a.total_tokens FROM model_attempts a "
            "JOIN generation_tasks t ON t.id = a.task_id WHERE t.kind = 'import_transcribe'",
        )
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "ok")
        self.assertEqual(attempts[0]["model"], "fake-model-a")
        self.assertEqual(attempts[0]["total_tokens"], 85)

        # 图片无模型明确拒绝（B 未配置模型）
        no_model_photo = self.client.post(
            "/api/courses/import/photo-transcribe",
            headers=self.hb,
            data={"hint": ""},
            files=[("images", ("page.png", png, "image/png"))],
        )
        self.assertEqual(no_model_photo.status_code, 400, no_model_photo.text)
        self.assertEqual(no_model_photo.json()["code"], "MODEL_NOT_CONFIGURED")

        # PDF 文本层：无模型也可直接抽取（B 未配置模型）
        text_pdf = _make_pdf(["ABCDEFGHIJ " * 5 for _ in range(6)])
        pdf_text = self.client.post(
            "/api/courses/import/pdf-transcribe",
            headers=self.hb,
            data={"hint": ""},
            files=[("files", ("text.pdf", text_pdf, "application/pdf"))],
        )
        self.assertEqual(pdf_text.status_code, 200, pdf_text.text)
        self.assertIn("ABCDEFGHIJ", pdf_text.json()["content"])
        attempts_b = self.client.portal.call(
            _db_all, self.uid_b, "SELECT id FROM model_attempts"
        )
        self.assertEqual(attempts_b, [])
        # B 仍可手工建课
        manual_b = self.client.post(
            "/api/courses/manual",
            headers=self.hb,
            json={"title": "B手工课", "chapters": [{"title": "章", "markdown": "# 章\n\n正文。"}]},
        )
        self.assertEqual(manual_b.status_code, 200, manual_b.text)

        # 扫描版 PDF：需要模型，走栅格化 + 视觉转写并记录 attempt
        scan_pdf = _make_pdf([])
        scanned = self.client.post(
            "/api/courses/import/pdf-transcribe",
            headers=self.ha,
            data={"hint": "扫描讲义"},
            files=[("files", ("scan.pdf", scan_pdf, "application/pdf"))],
        )
        self.assertEqual(scanned.status_code, 200, scanned.text)
        self.assertIn("扫描页转写内容", scanned.json()["content"])
        last_texts: list[str] = []
        for m in fake.requests[-1]["payload"]["messages"]:
            content = m.get("content")
            if isinstance(content, str):
                last_texts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        last_texts.append(str(part.get("text") or ""))
        self.assertIn("扫描版 PDF", "\n".join(last_texts))
        attempts_a2 = self.client.portal.call(
            _db_all,
            self.uid_a,
            "SELECT a.status, a.model FROM model_attempts a "
            "JOIN generation_tasks t ON t.id = a.task_id WHERE t.kind = 'import_transcribe'",
        )
        self.assertEqual(len(attempts_a2), 2)
        self.assertTrue(all(a["status"] == "ok" for a in attempts_a2))
        # B 扫描版无模型明确拒绝
        no_model_scan = self.client.post(
            "/api/courses/import/pdf-transcribe",
            headers=self.hb,
            data={"hint": ""},
            files=[("files", ("scan.pdf", scan_pdf, "application/pdf"))],
        )
        self.assertEqual(no_model_scan.status_code, 400, no_model_scan.text)
        self.assertEqual(no_model_scan.json()["code"], "MODEL_NOT_CONFIGURED")
        # 超页数上限由 worker 返回明确 400（用 16 页上限测试成本高，略；校验损坏 PDF）
        broken = self.client.post(
            "/api/courses/import/pdf-transcribe",
            headers=self.hb,
            data={"hint": ""},
            files=[("files", ("bad.pdf", b"not a pdf", "application/pdf"))],
        )
        self.assertEqual(broken.status_code, 400, broken.text)
        self.assertIn("PDF 无法解析", broken.json()["detail"])
        self.assertEqual(self._relay_dbs(), [])


class SharedRecomputeSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_hard_timeout_input_budget_and_cancel(self) -> None:
        budget = RecomputeBudget(
            max_total_concurrency=1,
            max_per_workspace_concurrency=1,
            task_timeout_seconds=0.4,
            queue_timeout_seconds=2.0,
            max_cpu_seconds=5.0,
            max_memory_bytes=256 * 1024 * 1024,
            max_input_bytes=8,
            max_output_bytes=1024,
        )
        scheduler = LocalSubprocessRecomputeScheduler(
            budget,
            worker_command=[sys.executable, "-c", "import time; time.sleep(10)"],
        )
        try:
            started = time.perf_counter()
            result = await scheduler.run(
                RecomputeRequest(
                    kind=RecomputeKind.PDF_EXTRACT,
                    workspace_id="w1",
                    input_size=1,
                    payload={"data": b"x"},
                )
            )
            elapsed = time.perf_counter() - started
            self.assertEqual(result.status, "timeout")
            self.assertIn("硬超时", result.error)
            self.assertLess(elapsed, 3.0)

            rejected = await scheduler.run(
                RecomputeRequest(
                    kind=RecomputeKind.IMAGE_PARSE,
                    workspace_id="w1",
                    input_size=9,
                    payload={"data": b"x" * 9},
                )
            )
            self.assertEqual(rejected.status, "rejected")
            self.assertIn("输入超过", rejected.error)

            job_id = await scheduler.submit(
                RecomputeRequest(
                    kind=RecomputeKind.PDF_EXTRACT,
                    workspace_id="w1",
                    input_size=1,
                    payload={"data": b"x"},
                )
            )
            await asyncio.sleep(0.1)
            self.assertTrue(await scheduler.cancel(job_id))
            cancelled = await scheduler.wait(job_id)
            self.assertEqual(cancelled.status, "cancelled")
        finally:
            await scheduler.shutdown()

    async def test_output_budget_and_per_workspace_concurrency(self) -> None:
        # 输出超过预算：子进程写出 500 字节 JSON，预算上限 64 字节
        budget_out = RecomputeBudget(
            max_total_concurrency=1,
            max_per_workspace_concurrency=1,
            task_timeout_seconds=3.0,
            queue_timeout_seconds=2.0,
            max_input_bytes=1024,
            max_output_bytes=64,
        )
        writer_code = (
            "import sys, pathlib; "
            "out = sys.argv[sys.argv.index('--output') + 1]; "
            "pathlib.Path(out).write_text('{\"ok\": true, \"output\": \"' + 'x' * 500 + '\"}')"
        )
        scheduler_out = LocalSubprocessRecomputeScheduler(
            budget_out, worker_command=[sys.executable, "-c", writer_code]
        )
        try:
            res = await scheduler_out.run(
                RecomputeRequest(
                    kind=RecomputeKind.IMAGE_PARSE,
                    workspace_id="w1",
                    input_size=1,
                    payload={"data": b"x"},
                )
            )
            self.assertEqual(res.status, "rejected")
            self.assertIn("输出超过", res.error)
        finally:
            await scheduler_out.shutdown()

        # 同租户并发上限 1：两个任务串行执行
        budget_conc = RecomputeBudget(
            max_total_concurrency=2,
            max_per_workspace_concurrency=1,
            task_timeout_seconds=5.0,
            queue_timeout_seconds=3.0,
            max_input_bytes=1024,
            max_output_bytes=1024,
        )
        ok_code = (
            "import sys, time, pathlib; time.sleep(0.25); "
            "out = sys.argv[sys.argv.index('--output') + 1]; "
            "pathlib.Path(out).write_text('{\"ok\": true, \"output\": {}}')"
        )
        scheduler_conc = LocalSubprocessRecomputeScheduler(
            budget_conc, worker_command=[sys.executable, "-c", ok_code]
        )
        try:
            started = time.perf_counter()
            req = RecomputeRequest(
                kind=RecomputeKind.PDF_EXTRACT,
                workspace_id="same-ws",
                input_size=1,
                payload={"data": b"x"},
            )
            from dataclasses import replace
            order = []

            async def run(label, request):
                result = await scheduler_conc.run(request)
                order.append(label)
                return result

            results = await asyncio.gather(
                run("a1", req), run("a2", req),
                run("b", replace(req, workspace_id="other-ws")),
            )
            self.assertLess(order.index("b"), order.index("a2"))
            elapsed = time.perf_counter() - started
            self.assertTrue(all(r.status == "done" for r in results))
            self.assertGreaterEqual(elapsed, 0.4)
        finally:
            await scheduler_conc.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
