"""批次 0.2 定向验收：桌面 GET /api/capabilities 可选认证、不谎报、不创建数据库。"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_TMP_DATA = Path(tempfile.mkdtemp(prefix="lf-local-cap-"))
os.environ["APP_DATA_DIR"] = str(_TMP_DATA)
os.environ["APP_OPEN_BROWSER"] = "false"
atexit.register(lambda: shutil.rmtree(_TMP_DATA, ignore_errors=True))

from starlette.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.workspace import LocalLearningWorkspace  # noqa: E402
from app.main import app  # noqa: E402
from app.services import system as system_service  # noqa: E402


def _reset_system_caches() -> None:
    system_service._TOKEN_CACHE = None  # noqa: SLF001
    system_service._LAN_CACHE = None  # noqa: SLF001


class LocalCapabilitiesBaselineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _TMP_DATA
        for name in ("access_token.txt", "lan_access_enabled.txt", "instance_id.txt"):
            p = self.tmp / name
            if p.exists():
                p.unlink()
        _reset_system_caches()

    def _client(self, host: str) -> TestClient:
        return TestClient(app, base_url="http://127.0.0.1:8420", client=(host, 50000))

    def test_loopback_capabilities_and_no_db_creation(self) -> None:
        client = self._client("127.0.0.1")
        r1 = client.get("/api/capabilities")
        r2 = client.get("/api/capabilities")
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.headers.get("cache-control"), "no-store, must-revalidate")
        body = r1.json()
        self.assertEqual(body["deployment"], "local")
        self.assertEqual(body["api_version"], "1.0")
        self.assertEqual(body["auth_status"], "authenticated")
        self.assertTrue(body["authenticated"])
        # 回环来源本身不授予桌面管理权限；前端自报头也不采信
        self.assertEqual(body["access_scope"], "local_browser")
        self.assertEqual(body["user"]["id"], "local")
        self.assertEqual(body["features"]["course_import"], "ready")
        self.assertEqual(body["features"]["course_generate"], "needs_model")
        self.assertEqual(body["features"]["code_execution"], "disabled")
        self.assertEqual(body["features"]["local_worker"], "not_applicable")
        self.assertEqual(body["instance_id"], r2.json()["instance_id"])
        self.assertTrue(body["instance_id"].startswith("inst_"))
        self.assertEqual(list(self.tmp.rglob("relay.db")), [])
        self.assertEqual(list(self.tmp.rglob("app.db")), [])

        spoof = client.get(
            "/api/capabilities",
            headers={
                "x-learnflow-runtime": "tauri",
                "x-learnflow-access-scope": "local_admin",
                "x-desktop-admin": "1",
            },
        )
        self.assertEqual(spoof.json()["access_scope"], "local_browser")
        self.assertFalse((self.tmp / "app.db").exists())

    def test_remote_anonymous_expired_and_lan_authenticated(self) -> None:
        remote = self._client("192.168.1.50")
        # 局域网关闭且无凭据：仅匿名部署级占位，不泄露用户/节点信息
        anon = remote.get("/api/capabilities")
        self.assertEqual(anon.status_code, 200, anon.text)
        body = anon.json()
        self.assertEqual(body["deployment"], "local")
        self.assertEqual(body["auth_status"], "anonymous")
        self.assertFalse(body["authenticated"])
        self.assertIsNone(body["user"])
        self.assertIsNone(body["access_scope"])
        self.assertEqual(set(body["features"].values()), {"unavailable"})
        # 其他业务接口仍被门禁拒绝
        self.assertIn(remote.get("/api/version").status_code, (401, 403))

        # 提供无效凭据 => expired
        expired = remote.get("/api/capabilities", headers={"x-access-token": "bad-token"})
        self.assertEqual(expired.json()["auth_status"], "expired")
        self.assertIsNone(expired.json()["user"])

        # 开启局域网访问并提供有效令牌 => lan_client
        token = "lan-token-1234567890"
        (self.tmp / "access_token.txt").write_text(token, encoding="utf-8")
        (self.tmp / "lan_access_enabled.txt").write_text("1", encoding="utf-8")
        _reset_system_caches()
        ok = remote.get("/api/capabilities", headers={"x-access-token": token})
        self.assertEqual(ok.status_code, 200, ok.text)
        ok_body = ok.json()
        self.assertEqual(ok_body["auth_status"], "authenticated")
        self.assertEqual(ok_body["access_scope"], "lan_client")
        self.assertEqual(ok_body["user"]["id"], "local")
        self.assertEqual(ok_body["features"]["code_execution"], "disabled")
        self.assertEqual(list(self.tmp.rglob("relay.db")), [])

    def test_local_workspace_adapter_and_prompt_shim(self) -> None:
        ws = LocalLearningWorkspace(files_root=self.tmp)
        self.assertEqual(ws.workspace_id, "local")
        self.assertEqual(ws.files_root, self.tmp)
        self.assertFalse((self.tmp / "relay.db").exists())
        from app.services.prompt import load_prompt, render_prompt

        text = render_prompt("import_title", CHAPTERS="[[CHAPTERS]]")
        self.assertIn("[[CHAPTERS]]", text)
        self.assertTrue(load_prompt("bank_default_ai").strip())


if __name__ == "__main__":
    unittest.main(verbosity=2)
