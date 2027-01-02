"""批次 0.2 定向验收：云端 GET /api/capabilities 可选认证与零 relay.db。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.main import app
from server.workspace import ServerLearningWorkspace
from learnflow_core.workspace import WorkspaceError


class CloudCapabilitiesBaselineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(app)

    def _relay_dbs(self) -> list[Path]:
        return list(self.env.tmp_dir.rglob("relay.db"))

    def test_startup_and_anonymous_capabilities_create_no_relay_db(self) -> None:
        # 触发 lifespan 启动（admin.db 初始化），再查匿名能力
        with TestClient(app) as client:
            r1 = client.get("/api/capabilities")
            r2 = client.get("/api/capabilities")
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r1.headers.get("cache-control"), "no-store, must-revalidate")
        body = r1.json()
        self.assertEqual(body["deployment"], "cloud")
        self.assertEqual(body["api_version"], "1.0")
        self.assertEqual(body["auth_status"], "anonymous")
        self.assertFalse(body["authenticated"])
        self.assertIsNone(body["user"])
        self.assertIsNone(body["access_scope"])
        self.assertTrue(body["instance_id"].startswith("inst_"))
        self.assertEqual(body["instance_id"], r2.json()["instance_id"])
        # 匿名仅占位，不泄露用户/节点在线信息
        self.assertEqual(set(body["features"].values()), {"unavailable"})
        self.assertNotIn("worker_info", r1.text)
        self.assertEqual(self._relay_dbs(), [])
        self.assertFalse((self.env.tmp_dir / "users").exists())

        # 业务接口仍强制鉴权
        self.assertEqual(self.client.get("/api/courses").status_code, 401)

    def test_invalid_and_valid_credentials(self) -> None:
        bad = self.client.get("/api/capabilities", headers={"x-server-token": "invalid-key"})
        self.assertEqual(bad.status_code, 200, bad.text)
        bad_body = bad.json()
        self.assertEqual(bad_body["auth_status"], "expired")
        self.assertFalse(bad_body["authenticated"])
        self.assertIsNone(bad_body["user"])
        self.assertIsNone(bad_body["access_scope"])

        user, key = self.env.create_user(name="云端能力用户")
        good = self.client.get("/api/capabilities", headers={"x-server-token": key})
        self.assertEqual(good.status_code, 200, good.text)
        body = good.json()
        self.assertEqual(body["deployment"], "cloud")
        self.assertEqual(body["auth_status"], "authenticated")
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["access_scope"], "cloud_user")
        self.assertEqual(body["user"]["id"], str(user["id"]))
        self.assertEqual(body["user"]["name"], "云端能力用户")
        self.assertIsInstance(body["user"]["session_gen"], int)
        # 批次 1 云端导入/建课已落地；生成尚未接入，网页代码执行禁用
        self.assertEqual(body["features"]["course_import"], "ready")
        self.assertEqual(body["features"]["course_generate"], "needs_model")
        self.assertEqual(body["features"]["code_execution"], "disabled")
        self.assertIn(body["features"]["local_worker"], ("connected", "disconnected"))
        self.assertEqual(self._relay_dbs(), [])
        self.assertFalse((self.env.tmp_dir / "users").exists())

        # 禁用账号后同一凭据视为失效
        from server.admin_db import admin_db

        admin_db.update_api_user(user["id"], enabled=False)
        disabled = self.client.get("/api/capabilities", headers={"x-server-token": key})
        self.assertEqual(disabled.json()["auth_status"], "expired")
        self.assertIsNone(disabled.json()["user"])

    def test_server_workspace_adapter_is_lazy_and_never_touches_relay_db(self) -> None:
        with self.assertRaises(WorkspaceError):
            ServerLearningWorkspace("user-/abc")
        ws = ServerLearningWorkspace("user-abc", session_gen=2)
        self.assertEqual(ws.workspace_id, "user-abc")
        self.assertEqual(ws.session_gen, 2)
        self.assertEqual(ws.files_root.name, "files")
        self.assertIn("user-abc", ws.files_root.parts)
        self.assertFalse(ws.files_root.exists())
        self.assertFalse((self.env.tmp_dir / "users").exists())
        # 批次 0.3：session() 惰性返回租户库会话上下文，仅构造对象不建目录不建库
        session_cm = ws.session()
        self.assertTrue(hasattr(session_cm, "__aenter__"))
        self.assertFalse(ws.files_root.exists())
        self.assertFalse((self.env.tmp_dir / "users").exists())
        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
