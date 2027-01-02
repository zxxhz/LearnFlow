"""独立 Web 验收基线：空库、零隧道与旧同步拦截契约。"""
import unittest

from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.main import app
from server.tunnel import tunnel_manager


class IndependentWebTests(unittest.TestCase):
    def setUp(self):
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self.assertEqual(tunnel_manager.count_active_workers(), 0)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        _, key = self.env.create_user()
        self.client.headers["x-server-token"] = key

    def _relay_dbs(self):
        return list(self.env.tmp_dir.rglob("relay.db"))

    def test_empty_tenant_settings_and_sync_interception_without_worker(self):
        # 新租户空 learnflow.db：设置返回默认空配置，旧 HTTP 隧道已移除，不创建 relay.db
        self.assertFalse(hasattr(tunnel_manager, "dispatch_full"))
        self.assertFalse(hasattr(tunnel_manager, "dispatch_request"))
        with TestClient(app) as client:
            client.headers["x-server-token"] = self.client.headers["x-server-token"]
            settings = client.get("/api/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            body = settings.json()
            self.assertEqual(body["preferences"]["adhd_mode"], "off")
            self.assertEqual(body["llm"]["base_url"], "")
            self.assertEqual(body["llm"]["api_key"], "")

            # 旧同步协议默认关闭：push / pull 鉴权后直接 503 FEATURE_UNAVAILABLE
            pushed = client.post(
                "/api/relay/sync/push",
                json={"courses": [{"id": "sample", "title": "两章讲义"}]},
            )
            self.assertEqual(pushed.status_code, 503, pushed.text)
            self.assertEqual(pushed.json(), {
                "code": "FEATURE_UNAVAILABLE",
                "feature": "sync",
                "detail": "云端同步尚未完成新协议适配，当前默认关闭",
            })
            pulled = client.get("/api/relay/sync/pull")
            self.assertEqual(pulled.status_code, 503, pulled.text)
            self.assertEqual(pulled.json(), {
                "code": "FEATURE_UNAVAILABLE",
                "feature": "sync",
                "detail": "云端同步尚未完成新协议适配，当前默认关闭",
            })
        self.assertEqual(self._relay_dbs(), [])

    def test_legacy_http_tunnel_removed(self):
        self.assertFalse(hasattr(tunnel_manager, "dispatch_full"))
        self.assertFalse(hasattr(tunnel_manager, "dispatch_request"))
