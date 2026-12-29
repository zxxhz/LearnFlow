"""管理后台、多租户隔离与公开首页核心回归测试（精简版）。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from starlette.testclient import TestClient


def _bootstrap_admin(client: TestClient, username="admin", password="AdminPass123!"):
    from server.admin_auth import ensure_setup_token, totp_code

    r = client.post(
        "/api/admin/setup",
        json={"setup_token": ensure_setup_token(), "username": username, "password": password},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    secret = data["secret"]
    r2 = client.post(
        "/api/admin/setup/verify",
        json={"pending_token": data["pending_token"], "code": totp_code(secret)},
    )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["authenticated"] is True
    assert "lf_admin_session" in client.cookies
    return {
        "username": username,
        "password": password,
        "secret": secret,
        "csrf": body["csrf_token"],
        "recovery_codes": body["recovery_codes"],
    }


def test_admin_auth_csrf_and_password():
    from server.admin_auth import totp_code
    from server.config import settings
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        assert client.get("/api/admin/session").json()["needs_setup"] is True
        assert client.post(
            "/api/admin/setup",
            json={"setup_token": "wrong", "username": "admin", "password": "AdminPass123!"},
        ).status_code == 400

        ctx = _bootstrap_admin(client)
        assert not (settings.data_dir / "admin_setup_token.txt").exists()
        assert client.post(
            "/api/admin/setup",
            json={"setup_token": "any", "username": "admin2", "password": "AdminPass123!"},
        ).status_code == 409

        # 管理会话不可调用用户 API
        assert client.get("/api/relay/status").status_code == 401

        # 密码 + TOTP 登录 + CSRF 校验
        c2 = TestClient(app)
        assert c2.post("/api/admin/login", json={"username": "admin", "password": "bad"}).status_code == 401
        pending = c2.post("/api/admin/login", json={"username": "admin", "password": ctx["password"]}).json()["pending_token"]
        assert c2.post("/api/admin/login/verify", json={"pending_token": pending, "code": "000000"}).status_code == 401
        r_ok = c2.post("/api/admin/login/verify", json={"pending_token": pending, "code": totp_code(ctx["secret"])})
        assert r_ok.status_code == 200
        csrf2 = r_ok.json()["csrf_token"]
        assert c2.post("/api/admin/users", json={"name": "nocsrf"}).status_code == 403
        assert c2.post("/api/admin/users", json={"name": "csrf-ok"}, headers={"x-csrf-token": csrf2}).status_code == 200

        # 恢复码一次性使用
        rc = ctx["recovery_codes"][0]
        c3 = TestClient(app)
        p3 = c3.post("/api/admin/login", json={"username": "admin", "password": ctx["password"]}).json()["pending_token"]
        assert c3.post("/api/admin/login/verify", json={"pending_token": p3, "code": rc}).status_code == 200
        p4 = c3.post("/api/admin/login", json={"username": "admin", "password": ctx["password"]}).json()["pending_token"]
        assert c3.post("/api/admin/login/verify", json={"pending_token": p4, "code": rc}).status_code == 401

        # 修改密码后旧密码失效
        r_pw = c2.post(
            "/api/admin/password",
            headers={"x-csrf-token": csrf2},
            json={"current_password": ctx["password"], "new_password": "NewAdminPass456!"},
        )
        assert r_pw.status_code == 200
        assert TestClient(app).post("/api/admin/login", json={"username": "admin", "password": ctx["password"]}).status_code == 401
        assert TestClient(app).post("/api/admin/login", json={"username": "admin", "password": "NewAdminPass456!"}).status_code == 200
    finally:
        env.stop()
    print("✅ test_admin_auth_csrf_and_password passed")


def test_users_isolation_and_privacy():
    from server.main import app
    from server.tenancy import record_current_ai_usage, reset_current_auth, set_current_auth
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        ac = TestClient(app)
        csrf = _bootstrap_admin(ac)["csrf"]
        r1 = ac.post("/api/admin/users", headers={"x-csrf-token": csrf}, json={"name": "用户A"})
        r2 = ac.post("/api/admin/users", headers={"x-csrf-token": csrf}, json={"name": "用户B", "key": "custom-key-user-b-1234567890"})
        assert r1.status_code == 200 and r2.status_code == 200
        u1, key_a = r1.json()["user"], r1.json()["key"]
        key_b = r2.json()["key"]
        assert key_a.startswith("lfk_") and key_a not in json.dumps(u1, ensure_ascii=False)
        assert ac.post("/api/admin/users", headers={"x-csrf-token": csrf}, json={"name": "dup", "key": key_b}).status_code == 409

        ha, hb = {"x-server-token": key_a}, {"x-server-token": key_b}
        c = TestClient(app)

        # A 的私有 LLM 配置与用量对 B 及管理端不可见
        assert c.post("/api/relay/ai-mode", headers=ha, json={
            "ai_mode": "cloud",
            "server_llm_base_url": "https://api.a.example/v1",
            "server_llm_api_key": "sk-aaa-secret",
            "server_llm_model": "model-a",
        }).status_code == 200
        assert c.get("/api/relay/ai-mode", headers=hb).json()["server_llm_configured"] is False

        tok = set_current_auth({"user_id": u1["id"], "user_name": "用户A", "ip": "test"})
        try:
            record_current_ai_usage("scene", "model-a", 100, 50)
        finally:
            reset_current_auth(tok)
        assert c.get("/api/relay/ai-usage?days=7", headers=ha).json()["today"]["calls"] == 1
        assert c.get("/api/relay/ai-usage?days=7", headers=hb).json()["today"]["calls"] == 0

        admin_users_dump = json.dumps(ac.get("/api/admin/users").json(), ensure_ascii=False)
        for forbidden in ("sk-aaa-secret", "model-a", "api.a.example", "ai_usage", "server_llm"):
            assert forbidden not in admin_users_dump

        # 数据隔离
        assert c.post("/api/relay/sync/push", headers=ha, json={"courses": [{"id": "shared", "title": "A"}]}).status_code == 200
        assert c.post("/api/relay/sync/push", headers=hb, json={"courses": [{"id": "shared", "title": "B"}]}).status_code == 200
        assert c.get("/api/courses", headers=ha).json()[0]["title"] == "A"
        assert c.get("/api/courses", headers=hb).json()[0]["title"] == "B"

        # 禁用 / 启用 / 轮换
        assert ac.patch(f"/api/admin/users/{u1['id']}", headers={"x-csrf-token": csrf}, json={"enabled": False}).status_code == 200
        assert c.get("/api/relay/status", headers=ha).status_code == 401
        assert c.get("/api/relay/status", headers=hb).status_code == 200
        assert ac.patch(f"/api/admin/users/{u1['id']}", headers={"x-csrf-token": csrf}, json={"enabled": True}).status_code == 200
        new_key = ac.post(f"/api/admin/users/{u1['id']}/rotate", headers={"x-csrf-token": csrf}, json={}).json()["key"]
        assert c.get("/api/relay/status", headers=ha).status_code == 401
        assert c.get("/api/relay/status", headers={"x-server-token": new_key}).status_code == 200
    finally:
        env.stop()
    print("✅ test_users_isolation_and_privacy passed")


def test_homepage_filing_and_routes():
    from server.config import settings
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        static_dir = env.tmp_dir / "static"
        (static_dir / "assets").mkdir(parents=True, exist_ok=True)
        (static_dir / "index.html").write_text("<html><body>APP_SHELL</body></html>", encoding="utf-8")
        (static_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
        settings.static_dir = static_dir

        ac = TestClient(app)
        csrf = _bootstrap_admin(ac)["csrf"]
        _, key = env.create_user("页面测试用户")

        r0 = ac.get("/")
        assert r0.status_code == 200 and "LearnFlow" in r0.text and '<footer class="filing">' not in r0.text

        assert ac.put("/api/admin/site-settings", headers={"x-csrf-token": csrf}, json={
            "icp_number": "京ICP备1号", "icp_url": "javascript:alert(1)",
        }).status_code == 400
        assert ac.put("/api/admin/site-settings", headers={"x-csrf-token": csrf}, json={
            "icp_number": "<script>x</script>", "icp_url": "https://beian.miit.gov.cn/",
        }).status_code == 200
        r1 = ac.get("/")
        assert "<script>x</script>" not in r1.text and "&lt;script&gt;x&lt;/script&gt;" in r1.text

        assert ac.get("/admin").status_code == 200
        assert ac.get("/app/", headers={"accept": "text/html"}).status_code == 401
        assert ac.get("/app", headers={"accept": "text/html"}, follow_redirects=False).status_code in (307, 308)
        assert ac.get("/app/assets/app.js").status_code == 200
        assert ac.get("/app/assets/missing.js").status_code == 404

        cv = TestClient(app)
        assert cv.post("/auth/verify", headers={"x-server-token": "bad"}).status_code == 401
        assert cv.post("/auth/verify", headers={"x-server-token": key}).status_code == 200
        assert "APP_SHELL" in cv.get("/app/", headers={"accept": "text/html"}).text
        assert cv.post("/auth/logout").status_code == 200
    finally:
        env.stop()
    print("✅ test_homepage_filing_and_routes passed")


def test_tunnel_workers_scoped_per_user():
    from server.tunnel import tunnel_manager

    class MockWS:
        def __init__(self):
            self.sent = []
            self.closed = False

        async def send_text(self, text: str):
            self.sent.append(text)

        async def close(self, code: int = 1000, reason: str = ""):
            self.closed = True

    async def run():
        ws_a, ws_b = MockWS(), MockWS()
        wa = await tunnel_manager.register(ws_a, {"client_name": "A"}, user_id="user-a")
        wb = await tunnel_manager.register(ws_b, {"client_name": "B"}, user_id="user-b")
        try:
            chunks = []

            async def dispatch():
                async for ch in tunnel_manager.dispatch_request("POST", "/api/tutor/chat", body={"m": "hi"}, timeout=5.0, user_id="user-a"):
                    chunks.append(ch)

            t = asyncio.create_task(dispatch())
            await asyncio.sleep(0.02)
            assert ws_a.sent and not ws_b.sent
            rid = json.loads(ws_a.sent[-1])["request_id"]
            await tunnel_manager.handle_message(wa, json.dumps({"type": "chunk", "request_id": rid, "data": "A-ok"}))
            await tunnel_manager.handle_message(wa, json.dumps({"type": "end", "request_id": rid, "status_code": 200}))
            await t
            assert b"".join(chunks) == b"A-ok"

            assert await tunnel_manager.disconnect_user("user-a") == 1
            assert ws_a.closed and not ws_b.closed
        finally:
            await tunnel_manager.unregister(wa.worker_id)
            await tunnel_manager.unregister(wb.worker_id)

    asyncio.run(run())
    print("✅ test_tunnel_workers_scoped_per_user passed")


if __name__ == "__main__":
    test_admin_auth_csrf_and_password()
    test_users_isolation_and_privacy()
    test_homepage_filing_and_routes()
    test_tunnel_workers_scoped_per_user()
    print("\n🎉 管理后台核心测试全部通过！")
