"""第二轮独立审核修复回归测试（服务端 + 共享核心 + 发布脚本）。"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

from learnflow_core.capabilities import cloud_features
from learnflow_core.sync_core import validate_sync_frame_common
from learnflow_core.sync_frames import Assembly, frames

from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.api_system import get_version_info
from server.main import app
from server.model_client import (
    LLMRuntimeConfig,
    ModelCaller,
    ModelServiceError,
    set_model_transport,
)
from server.tenant_config import has_model_config_readonly
from server.tenant_db import tenant_engine_pool
from server.tunnel import tunnel_manager

REPO_ROOT = Path(__file__).resolve().parent.parent


class Audit2ServerFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret = os.environ.get("SERVER_SECRET_KEYS")
        os.environ["SERVER_SECRET_KEYS"] = "k1:" + ("a" * 64)
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        set_model_transport(None)
        if self._old_secret is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret

    def test_p0_1_has_model_config_readonly_auto_and_local_modes(self) -> None:
        uid = "u_audit2_p0_1"
        dbp = tenant_engine_pool.db_path_for(uid)
        dbp.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(dbp))
        conn.execute("CREATE TABLE tenant_settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "CREATE TABLE tenant_secrets (key TEXT PRIMARY KEY, ciphertext TEXT, key_version TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO tenant_settings VALUES (?, ?)",
            ("preferences", json.dumps({"ai_mode": "auto"})),
        )
        conn.execute(
            "INSERT INTO tenant_settings VALUES (?, ?)",
            ("llm_meta", json.dumps({"base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5"})),
        )
        conn.commit()
        conn.close()

        with patch.object(tunnel_manager, "has_inference_node", return_value=False):
            self.assertTrue(has_model_config_readonly(uid))
            conn = sqlite3.connect(str(dbp))
            conn.execute(
                "UPDATE tenant_settings SET value = ? WHERE key = 'preferences'",
                (json.dumps({"ai_mode": "local"}),),
            )
            conn.commit()
            conn.close()
            self.assertFalse(has_model_config_readonly(uid))

        with patch.object(tunnel_manager, "has_inference_node", return_value=True):
            self.assertTrue(has_model_config_readonly(uid))

    def test_p1_11_cloud_features_needs_model_contract(self) -> None:
        feats = cloud_features(course_import=True, course_generate=False)
        self.assertEqual(feats["course_generate"], "needs_model")
        self.assertEqual(feats["code_execution"], "disabled")

    def test_p1_2_non_streaming_truncation_and_local_stream_eof(self) -> None:
        user, key = self.env.create_user(name="model-user")
        uid = user["id"]
        cfg = LLMRuntimeConfig(
            base_url="https://mock.llm.local/v1",
            api_key="sk-test",
            model="mock-model",
            scene="chat",
            ai_mode="cloud",
            cloud_configured=True,
        )

        # Initialize tenant DB
        with TestClient(app) as client:
            client.headers["x-server-token"] = key
            self.assertEqual(client.get("/api/settings").status_code, 200)

            def _trunc_handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {"content": "half output"},
                                "finish_reason": "length",
                            }
                        ]
                    },
                )

            set_model_transport(httpx.MockTransport(_trunc_handler))

            async def run_trunc() -> None:
                caller = ModelCaller(
                    user_id=uid,
                    session_gen=1,
                    task_id="t1",
                    step_id="s1",
                    config=cfg,
                    operation="test",
                )
                with self.assertRaises(ModelServiceError):
                    await caller.call([{"role": "user", "content": "hi"}])

            client.portal.call(run_trunc)

            async def _early_eof(*args, **kwargs):
                yield {"type": "delta", "text": "partial"}

            with patch.object(tunnel_manager, "dispatch_inference", _early_eof):
                async def run_local_eof() -> None:
                    local_cfg = LLMRuntimeConfig(
                        base_url="",
                        api_key="",
                        model="local-node",
                        scene="chat",
                        ai_mode="local",
                        cloud_configured=False,
                    )
                    caller = ModelCaller(
                        user_id=uid,
                        session_gen=1,
                        task_id="t2",
                        step_id="s2",
                        config=local_cfg,
                        operation="test",
                    )
                    with self.assertRaises(ModelServiceError):
                        async for _ in caller._stream_local([{"role": "user", "content": "hi"}]):
                            pass

                client.portal.call(run_local_eof)
            client.portal.call(tenant_engine_pool.close_all)

    def test_p1_4_sync_frames_timeout_validation_and_request_id_limit(self) -> None:
        ok, code, _ = validate_sync_frame_common(
            {
                "type": "sync_request",
                "request_id": "x" * 129,
                "device_id": "dev_1",
                "device_gen": 1,
                "sync_protocol": "lf-sync/1",
            }
        )
        self.assertFalse(ok)
        self.assertEqual(code, "SYNC_REQUEST_ID_TOO_LONG")

        asm = Assembly("sync_request", timeout=0.05)
        with self.assertRaises(ValueError):
            asm.accept({"offset": 0})
        with self.assertRaises(ValueError):
            asm.accept({"offset": True, "size": 10, "digest": "a" * 64, "data": ""})

        # 超时清理
        msg = {"type": "sync_request", "payload": "z" * (500 * 1024)}
        parts = [json.loads(p) for p in frames(msg)]
        self.assertGreaterEqual(len(parts), 2)
        self.assertIsNone(asm.accept(parts[0]))
        time.sleep(0.08)
        with self.assertRaises(ValueError):
            asm.accept(parts[1])
        self.assertEqual(len(asm.buffer), 0)

    def test_p1_8_devices_worker_online_field(self) -> None:
        user, key = self.env.create_user(name="dev-user")
        with TestClient(app) as client:
            client.headers["x-server-token"] = key
            code_resp = client.post("/api/relay/pairing/codes", json={"ttl_seconds": 600})
            self.assertEqual(code_resp.status_code, 200, code_resp.text)
            pairing_code = code_resp.json()["code"]
            claim = client.post(
                "/api/relay/pairing/claim",
                json={
                    "code": pairing_code,
                    "device_id": "dev_" + "1" * 24,
                    "device_secret": "lfdv_secret_audit2_test_123456",
                    "device_name": "PC",
                    "node_protocols": ["lf-node-infer/1"],
                    "sync_protocols": ["lf-sync/1"],
                },
            )
            self.assertEqual(claim.status_code, 200, claim.text)

            with patch.object(tunnel_manager, "is_device_online", return_value=True):
                listed = client.get("/api/relay/devices")
                self.assertEqual(listed.status_code, 200)
                devs = listed.json()["devices"]
                self.assertEqual(len(devs), 1)
                self.assertTrue(devs[0]["worker_online"])

            with patch.object(tunnel_manager, "is_device_online", return_value=False):
                listed = client.get("/api/relay/devices")
                self.assertFalse(listed.json()["devices"][0]["worker_online"])

    def test_p1_10_unsupported_code_exercise_excluded_from_wrongbook(self) -> None:
        user, key = self.env.create_user(name="code-user")
        with TestClient(app) as client:
            client.headers["x-server-token"] = key
            manual = client.post(
                "/api/courses/manual",
                json={
                    "title": "Python 课程",
                    "chapters": [{"title": "第一章", "markdown": "# 标题\n\n内容"}],
                },
            )
            self.assertEqual(manual.status_code, 200, manual.text)
            course_id = manual.json()["id"]
            doc_id = manual.json()["documents"][0]["document_id"]

            async def seed_code_exercise() -> str:
                from sqlalchemy import text
                from server.workspace import ServerLearningWorkspace

                ws = ServerLearningWorkspace(user["id"], session_gen=1)
                async with ws.session() as db:
                    await db.execute(
                        text(
                            "INSERT INTO knowledge_points (id, document_id, title, summary, created_at) "
                            "VALUES ('kp_code_1', :doc, '变量', '说明', '2027-01-01T00:00:00Z')"
                        ),
                        {"doc": doc_id},
                    )
                    await db.execute(
                        text(
                            "INSERT INTO exercises "
                            "(id, knowledge_point_id, document_id, kind, title, task_md, skeleton_code, "
                            " expected_output, language, quiz_id, parent_exercise_id, order_index, created_at) "
                            "VALUES ('ex_code_1', 'kp_code_1', :doc, 'code', '打印 hello', '打印', "
                            " 'print(1)', 'hello', 'python', '', '', 0, '2027-01-01T00:00:00Z')"
                        ),
                        {"doc": doc_id},
                    )
                    await db.commit()
                return "ex_code_1"

            ex_id = client.portal.call(seed_code_exercise)
            sub = client.post(f"/api/exercises/{ex_id}/submit", json={"content": "print('hello')"})
            self.assertEqual(sub.status_code, 200, sub.text)
            self.assertEqual(sub.json()["status"], "unsupported")
            self.assertFalse(sub.json()["passed"])

            wrong = client.get("/api/exercises/wrongbook")
            self.assertEqual(wrong.status_code, 200)
            self.assertEqual([x["id"] for x in wrong.json()], [])

            revisit = client.get("/api/revisit/today")
            self.assertEqual(revisit.status_code, 200)
            self.assertEqual(revisit.json().get("items") or [], [])
            client.portal.call(tenant_engine_pool.close_all)
            del course_id

    def test_p1_12_import_legacy_deprecated(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "server.admin_cli", "import-legacy", "--user-id", "u1"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("learnflow.db", proc.stdout + proc.stderr)

    def test_p2_5_deleting_user_cannot_be_reenabled(self) -> None:
        user, _ = self.env.create_user(name="del-user")
        admin_db.update_api_user(user["id"], enabled=False)
        admin_db.mark_api_user_deleting(user["id"])

        from fastapi import HTTPException
        from server.admin_api import UpdateUserRequest, admin_update_user

        class _Req:
            client = None
            headers: dict[str, str] = {}
            url = type("U", (), {"scheme": "http", "path": "/api/admin/users/" + user["id"]})()
            scope: dict = {"type": "http", "headers": [], "client": ("127.0.0.1", 12345), "scheme": "http"}

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                admin_update_user(
                    user["id"],
                    UpdateUserRequest(enabled=True),
                    _Req(),  # type: ignore[arg-type]
                    {"admin_username": "admin"},
                )
            )
        self.assertEqual(ctx.exception.status_code, 409)

    def test_p2_7_invalid_web_version_header_sanitized(self) -> None:
        class _Req:
            headers = {"x-learnflow-web-version": "not-a-semver!!!"}

        async def _fake_fetch(comp: str):
            return comp, {
                "version": "1.2.3",
                "digest": "sha256:" + "1" * 64,
                "published": True,
                "order": [comp],
            }

        with patch("server.api_system._fetch_component", side_effect=_fake_fetch):
            info = asyncio.run(get_version_info(_Req()))  # type: ignore[arg-type]
        self.assertEqual(info["components"]["web"]["current_version"], "")

    def test_p1_3_and_p2_1_release_manifest_merge_and_precheck(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import learnflow_release as lr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "server").mkdir()
            (root / "web").mkdir()
            (root / "server/VERSION").write_text("1.0.0\n", encoding="utf-8")
            (root / "web/VERSION").write_text("1.0.0\n", encoding="utf-8")
            (root / "server/api-compat.json").write_text(
                json.dumps({"api_version": "1.0", "supported_api": {"min": "1.0", "max": "1.0"}}),
                encoding="utf-8",
            )
            (root / "web/api-compat.json").write_text(
                json.dumps({"api_version": "1.0", "requires_server_api": {"min": "1.0", "max": "1.0"}}),
                encoding="utf-8",
            )
            lr.publish_manifests(
                server_digest="sha256:" + "1" * 64,
                web_digest="sha256:" + "2" * 64,
                notes="initial",
                order=["server", "web"],
                root=root,
            )
            # Single-component web bump must keep server in updates/version.json
            (root / "web/VERSION").write_text("1.0.1\n", encoding="utf-8")
            res = lr.publish_manifests(
                web_digest="sha256:" + "3" * 64,
                notes="web patch",
                order=["web"],
                root=root,
            )
            self.assertIn("server", res["release"]["components"])
            self.assertIn("web", res["release"]["components"])
            self.assertEqual(res["release"]["components"]["web"]["version"], "1.0.1")

            # precheck rejects same version and downgrade
            pre_same = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts/release_manifest.py"),
                    "precheck",
                    "--component",
                    "web",
                    "--version",
                    "1.0.1",
                    "--current-manifest",
                    str(root / "web-updates/version.json"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(pre_same.returncode, 0)
            pre_down = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts/release_manifest.py"),
                    "precheck",
                    "--component",
                    "web",
                    "--version",
                    "1.0.0",
                    "--current-manifest",
                    str(root / "web-updates/version.json"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(pre_down.returncode, 0)

    def test_p2_11_cloud_assistant_mindmap_tools_available(self) -> None:
        from learnflow_core.assistant_tools import CLOUD_TOOL_NAMES
        from server.assistant_tools import execute_cloud_read_tool

        for name in ("render_math_plot", "list_mindmaps", "get_mindmap"):
            self.assertIn(name, CLOUD_TOOL_NAMES)

        user, key = self.env.create_user(name="mm-tool-user")
        with TestClient(app) as client:
            client.headers["x-server-token"] = key
            self.assertEqual(client.get("/api/settings").status_code, 200)
            created = client.post("/api/mindmaps", json={"title": "测试导图", "root": {"id": "r1", "label": "根节点", "children": []}})
            self.assertEqual(created.status_code, 200, created.text)
            mm_id = created.json()["id"]

            from server.workspace import ServerLearningWorkspace
            ws = ServerLearningWorkspace(user["id"], session_gen=1)
            listed = client.portal.call(execute_cloud_read_tool, ws, "list_mindmaps", {})
            self.assertGreaterEqual(listed["count"], 1)
            detail = client.portal.call(execute_cloud_read_tool, ws, "get_mindmap", {"mindmap_id": mm_id})
            self.assertEqual(detail["id"], mm_id)
            client.portal.call(tenant_engine_pool.close_all)

    def test_p1_1_chapter_regenerate_does_not_block_pending_chapters(self) -> None:
        user, key = self.env.create_user(name="gen-user")
        with TestClient(app) as client:
            client.headers["x-server-token"] = key
            manual = client.post(
                "/api/courses/manual",
                json={
                    "title": "两章课",
                    "chapters": [
                        {"title": "第一章", "markdown": "# 第一章\n\n已写好"},
                        {"title": "第二章", "markdown": "# 第二章\n\n待生成"},
                    ],
                },
            )
            self.assertEqual(manual.status_code, 200, manual.text)
            cid = manual.json()["id"]
            doc1 = manual.json()["documents"][0]["document_id"]
            doc2 = manual.json()["documents"][1]["document_id"]

            async def setup_tasks() -> None:
                from sqlalchemy import text
                from server.workspace import ServerLearningWorkspace

                ws = ServerLearningWorkspace(user["id"], session_gen=1)
                async with ws.session() as db:
                    await db.execute(
                        text("UPDATE documents SET status = 'pending' WHERE id = :id"),
                        {"id": doc2},
                    )
                    await db.execute(
                        text(
                            "INSERT INTO generation_tasks "
                            "(id, kind, course_id, input_version, dedupe_key, session_gen, status, "
                            " request_json, created_at, updated_at, finished_at) "
                            "VALUES ('task_cg_done', 'course_generate', :cid, 1, 'k1', 1, 'done', '{}', "
                            " '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')"
                        ),
                        {"cid": cid},
                    )
                    await db.execute(
                        text(
                            "INSERT INTO generation_tasks "
                            "(id, kind, course_id, input_version, dedupe_key, session_gen, status, "
                            " request_json, created_at, updated_at, finished_at) "
                            "VALUES ('task_cr_done', 'chapter_regenerate', :cid, 1, 'k2', 1, 'done', '{}', "
                            " '2027-01-01T01:00:00Z', '2027-01-01T01:00:00Z', '2027-01-01T01:00:00Z')"
                        ),
                        {"cid": cid},
                    )
                    await db.commit()

            client.portal.call(setup_tasks)
            # 配置好模型后调用 /generate：因为 doc2 仍是 pending，不得短路返回旧 done 任务
            client.put(
                "/api/settings",
                json={
                    "llm": {
                        "base_url": "https://mock.llm.local/v1",
                        "api_key": "sk-test",
                        "model": "mock-model",
                    }
                },
            )
            with patch("server.api_generation.generation_scheduler.schedule") as mock_sched:
                resp = client.post(f"/api/courses/{cid}/generate")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertNotIn(resp.json().get("task", {}).get("id"), ("task_cg_done", "task_cr_done"))
                self.assertTrue(mock_sched.called)
            client.portal.call(tenant_engine_pool.close_all)


if __name__ == "__main__":
    unittest.main()
