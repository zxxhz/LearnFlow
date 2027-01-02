"""第二轮独立审核修复回归测试（桌面后端 + 推理 Worker + 助教工具）。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from starlette.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services import update as update_svc
from app.services.agent_tools.registry import _tool_trigger_sync
from app.services.relay.worker import handle_inference_request


class Audit2DesktopFixesTests(unittest.TestCase):
    def test_capabilities_reports_local_model_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = settings.data_dir
            try:
                settings.data_dir = Path(tmp)
                client = TestClient(app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000))
                r1 = client.get("/api/capabilities")
                self.assertEqual(r1.status_code, 200, r1.text)
                self.assertEqual(r1.json()["features"]["course_generate"], "needs_model")

                conn = sqlite3.connect(str(settings.db_path))
                conn.execute("CREATE TABLE app_settings (id TEXT PRIMARY KEY, llm TEXT, preferences TEXT, updated_at TEXT)")
                conn.execute(
                    "INSERT INTO app_settings VALUES ('local', ?, '{}', '2027-01-01T00:00:00Z')",
                    (json.dumps({"base_url": "https://api.openai.com/v1", "api_key": "sk-abc", "model": "gpt-4o-mini"}),),
                )
                conn.commit()
                conn.close()

                r2 = client.get("/api/capabilities")
                self.assertEqual(r2.status_code, 200, r2.text)
                self.assertEqual(r2.json()["features"]["course_generate"], "ready")
            finally:
                settings.data_dir = old_dir

    def test_worker_incomplete_stream_emits_error_not_ok(self) -> None:
        sent: list[dict] = []

        async def _send(msg: dict) -> None:
            sent.append(msg)

        async def _incomplete_events(messages, options):
            yield {"type": "delta", "text": "partial without end"}

        with patch("app.services.relay.worker._iter_model_events", side_effect=_incomplete_events):
            asyncio.run(
                handle_inference_request(
                    _send,
                    {
                        "type": "infer_request",
                        "request_id": "req_1",
                        "payload": {"messages": [{"role": "user", "content": "hi"}]},
                    },
                    authorized=True,
                )
            )
        self.assertTrue(any(m.get("type") == "infer_error" and m.get("code") == "INCOMPLETE_STREAM" for m in sent))
        self.assertFalse(any(m.get("type") == "infer_end" and m.get("status") == "ok" for m in sent))

    def test_trigger_sync_tool_rejects_one_way_direction(self) -> None:
        res_pull = asyncio.run(_tool_trigger_sync({"direction": "pull"}))
        res_push = asyncio.run(_tool_trigger_sync({"direction": "push"}))
        self.assertEqual(res_pull["status"], "error")
        self.assertEqual(res_push["status"], "error")

    def test_aggregate_release_notes_ignores_component_tags(self) -> None:
        releases = [
            {"tag_name": "server-v1.0.0", "body": "server release notes", "draft": False},
            {"tag_name": "web-v1.0.0", "body": "web release notes", "draft": False},
            {"tag_name": "v0.6.9", "body": "desktop release notes", "draft": False},
        ]
        notes = update_svc.aggregate_release_notes(releases, current="0.6.8", latest="v0.6.9")
        self.assertIn("desktop release notes", notes)
        self.assertNotIn("server release notes", notes)
        self.assertNotIn("web release notes", notes)

    def test_check_update_ignores_component_tags_and_falls_back(self) -> None:
        component_only = [
            {"tag_name": "server-v1.0.0", "body": "server release", "draft": False, "prerelease": False},
            {"tag_name": "web-v1.0.0", "body": "web release", "draft": False, "prerelease": False},
        ]
        desktop_latest = {
            "tag": "v0.6.9",
            "url": "https://github.com/zxxhz/LearnFlow/releases/tag/v0.6.9",
            "notes": "desktop update notes",
            "prerelease": False,
        }
        old_cache = dict(update_svc._cache)
        try:
            with (
                patch.object(update_svc, "APP_VERSION", "0.6.8"),
                patch.object(update_svc, "fetch_releases_list", new=AsyncMock(return_value=component_only)),
                patch.object(update_svc, "fetch_latest_release", new=AsyncMock(return_value=desktop_latest)),
                patch.object(update_svc, "get_active_mirror", return_value={"name": "GitHub"}),
                patch.object(update_svc, "apply_mirror", side_effect=lambda u: u),
            ):
                res = asyncio.run(update_svc.check_update(None, force=True))  # type: ignore[arg-type]
            self.assertTrue(res["has_update"])
            self.assertEqual(res["latest"], "v0.6.9")
            self.assertEqual(res["notes"], "desktop update notes")
        finally:
            update_svc._cache.clear()
            update_svc._cache.update(old_cache)


if __name__ == "__main__":
    unittest.main()
