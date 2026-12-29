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


def test_admin_sessions_audit_delete_and_storage():
    import io
    import zipfile
    from server.admin_auth import totp_code
    from server.main import app
    from server.tenancy import get_llm_config_for_user, get_tenant_db_path, resolve_scene_llm_config
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        ac = TestClient(app)
        ctx = _bootstrap_admin(ac)
        csrf = ctx["csrf"]

        # 会话返回剩余恢复码数
        sess_info = ac.get("/api/admin/session").json()
        assert sess_info["recovery_codes_remaining"] == 8

        # 多设备登录生成多条会话，支持单项下线与 revoke-others
        ac2 = TestClient(app)
        p2 = ac2.post("/api/admin/login", json={"username": ctx["username"], "password": ctx["password"]}).json()["pending_token"]
        r2 = ac2.post("/api/admin/login/verify", json={"pending_token": p2, "code": totp_code(ctx["secret"])})
        assert r2.status_code == 200
        sessions = ac.get("/api/admin/sessions").json()["sessions"]
        assert len(sessions) == 2
        other = next(s for s in sessions if not s["is_current"])
        assert "session_hash" not in json.dumps(sessions)
        assert ac.delete(f"/api/admin/sessions/{other['id']}", headers={"x-csrf-token": csrf}).status_code == 200
        assert ac2.get("/api/admin/overview").status_code == 401

        ac3 = TestClient(app)
        p3 = ac3.post("/api/admin/login", json={"username": ctx["username"], "password": ctx["password"]}).json()["pending_token"]
        assert ac3.post("/api/admin/login/verify", json={"pending_token": p3, "code": totp_code(ctx["secret"])}).status_code == 200
        assert ac.post("/api/admin/sessions/revoke-others", headers={"x-csrf-token": csrf}).status_code == 200
        assert ac3.get("/api/admin/overview").status_code == 401
        assert ac.get("/api/admin/overview").status_code == 200

        # 审计日志与筛选
        ac.post("/api/admin/login", json={"username": ctx["username"], "password": "wrong-password"})
        logs_fail = ac.get("/api/admin/audit-logs?action=admin.login.failed").json()["logs"]
        assert len(logs_fail) >= 1 and logs_fail[0]["action"] == "admin.login.failed"

        # 公开首页入口开关 + Favicon
        assert 'class="app-entry"' not in ac.get("/").text
        assert ac.put("/api/admin/site-settings", headers={"x-csrf-token": csrf}, json={"show_app_entry": True}).status_code == 200
        home_html = ac.get("/").text
        assert 'href="/app/"' in home_html and "/admin" not in home_html
        assert ac.get("/favicon.svg").status_code == 200
        assert ac.get("/favicon.ico").status_code == 200

        # 用户存储占用、/api/relay/me、场景模型覆盖、导出 ZIP 与永久删除
        u_resp = ac.post("/api/admin/users", headers={"x-csrf-token": csrf}, json={"name": "导出测试用户"}).json()
        user_id, key = u_resp["user"]["id"], u_resp["key"]
        h = {"x-server-token": key}
        c = TestClient(app)

        me = c.get("/api/relay/me", headers=h).json()
        assert me["ok"] is True and me["user"]["name"] == "导出测试用户"

        assert c.post("/api/relay/sync/push", headers=h, json={
            "courses": [{"id": "c1", "title": "线性代数"}],
            "documents": [{"id": "d1", "course_id": "c1", "title": "第一章 矩阵", "chapter_index": 1, "content_md": "# 矩阵\nhello"}],
        }).status_code == 200

        # 场景模型覆盖（vision / light）
        assert c.post("/api/relay/server-llm", headers=h, json={
            "server_llm_base_url": "https://api.main.example/v1",
            "server_llm_api_key": "sk-main-secret",
            "server_llm_model": "deepseek-chat",
            "scenes": {
                "vision": {"model": "qwen-vl-plus", "base_url": "https://api.vision.example/v1"},
                "light": {"model": "glm-4-flash"},
            },
        }).status_code == 200
        user_llm = get_llm_config_for_user(user_id)
        vis_cfg = resolve_scene_llm_config(user_llm, "vision")
        assert vis_cfg["base_url"] == "https://api.vision.example/v1"
        assert vis_cfg["api_key"] == "sk-main-secret"
        assert vis_cfg["model"] == "qwen-vl-plus"
        light_cfg = resolve_scene_llm_config(user_llm, "light")
        assert light_cfg["base_url"] == "https://api.main.example/v1"
        assert light_cfg["model"] == "glm-4-flash"

        # 管理员列表含 storage_bytes 但绝不含任何私有 LLM 信息
        listed = ac.get("/api/admin/users").json()["users"]
        u_row = next(u for u in listed if u["id"] == user_id)
        assert u_row["storage_bytes"] > 0
        row_dump = json.dumps(u_row, ensure_ascii=False)
        for forbidden in ("sk-main-secret", "deepseek-chat", "qwen-vl-plus", "api.vision.example", "server_llm", "ai_usage"):
            assert forbidden not in row_dump

        # 导出 ZIP
        exp = c.get("/api/relay/export?format=zip", headers=h)
        assert exp.status_code == 200 and exp.headers["content-type"].startswith("application/zip")
        with zipfile.ZipFile(io.BytesIO(exp.content), "r") as zf:
            names = zf.namelist()
            assert "backup.json" in names
            assert any(n.endswith(".md") and "矩阵" in n for n in names)

        # 未禁用不允许删除；禁用后删除并清理租户目录
        assert ac.delete(f"/api/admin/users/{user_id}", headers={"x-csrf-token": csrf}).status_code == 400
        assert ac.patch(f"/api/admin/users/{user_id}", headers={"x-csrf-token": csrf}, json={"enabled": False}).status_code == 200
        tenant_dir = get_tenant_db_path(user_id).parent
        assert tenant_dir.exists()
        assert ac.delete(f"/api/admin/users/{user_id}", headers={"x-csrf-token": csrf}).status_code == 200
        assert not tenant_dir.exists()
        assert c.get("/api/relay/me", headers=h).status_code == 401
    finally:
        env.stop()
    print("✅ test_admin_sessions_audit_delete_and_storage passed")


def test_admin_brute_force_guard_and_recovery_codes():
    import hashlib
    import re
    from server.admin_auth import (
        RECOVERY_ALPHABET,
        admin_login_guard,
        totp_code,
        verify_recovery_code,
    )
    from server.admin_cli import main as cli_main
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        ac = TestClient(app)
        ctx = _bootstrap_admin(ac)
        csrf = ctx["csrf"]

        # 1. 新恢复码为 8 条 12 位无歧义字符（XXXX-XXXX-XXXX），且兼容旧 10 位 XXXXX-XXXXX 哈希
        codes = ctx["recovery_codes"]
        assert len(codes) == 8
        pat = re.compile(rf"^[{RECOVERY_ALPHABET}]{{4}}-[{RECOVERY_ALPHABET}]{{4}}-[{RECOVERY_ALPHABET}]{{4}}$")
        assert all(pat.match(c) for c in codes), codes
        legacy_plain = "ABCDE-12345"
        legacy_hash = hashlib.sha256("ABCDE12345".encode("utf-8")).hexdigest()
        matched, rem_json = verify_recovery_code("abcde12345", json.dumps([legacy_hash]))
        assert matched is True and json.loads(rem_json) == []
        matched2, _ = verify_recovery_code(legacy_plain, rem_json)
        assert matched2 is False

        # 2. 密码连续失败 5 次触发持久化锁定 + Retry-After + 审计日志
        c_bf = TestClient(app)
        for i in range(4):
            r = c_bf.post("/api/admin/login", json={"username": ctx["username"], "password": f"wrong-{i}"})
            assert r.status_code == 401, r.text
        r_lock = c_bf.post("/api/admin/login", json={"username": ctx["username"], "password": "wrong-final"})
        assert r_lock.status_code == 429, r_lock.text
        assert int(r_lock.headers.get("retry-after", "0")) >= 1
        # 锁定期间即使输入正确密码也返回 429
        r_blocked = c_bf.post("/api/admin/login", json={"username": ctx["username"], "password": ctx["password"]})
        assert r_blocked.status_code == 429
        # 审计日志含 admin.login.locked
        lock_logs = ac.get("/api/admin/audit-logs?action=admin.login.locked").json()["logs"]
        assert len(lock_logs) >= 1 and lock_logs[0]["action"] == "admin.login.locked"
        # CLI unlock-login 可解锁（模拟重启场景：直接基于 SQLite 状态）
        assert cli_main(["unlock-login", "--username", ctx["username"]]) == 0
        r_ok = c_bf.post("/api/admin/login", json={"username": ctx["username"], "password": ctx["password"]})
        assert r_ok.status_code == 200, r_ok.text

        # 3. 跨多 IP 失败触发账号级锁定
        for i in range(10):
            admin_login_guard.record_failure([(f"login:acct:{ctx['username'].lower()}", "login_account")])
        r_acct = c_bf.post("/api/admin/login", json={"username": ctx["username"], "password": ctx["password"]})
        assert r_acct.status_code == 429 and int(r_acct.headers.get("retry-after", "0")) >= 1
        admin_login_guard.clear_for_admin(username=ctx["username"])

        # 4. 2FA 连续失败 5 次触发锁定，旧 pending_token 失效，重新登录也无法刷新 pending_token
        p_totp = c_bf.post("/api/admin/login", json={"username": ctx["username"], "password": ctx["password"]}).json()["pending_token"]
        for i in range(4):
            rv = c_bf.post("/api/admin/login/verify", json={"pending_token": p_totp, "code": f"00000{i}"})
            assert rv.status_code == 401 and "还可尝试" in rv.json()["detail"], rv.text
        rv_lock = c_bf.post("/api/admin/login/verify", json={"pending_token": p_totp, "code": "999999"})
        assert rv_lock.status_code == 429 and int(rv_lock.headers.get("retry-after", "0")) >= 1
        # 锁定期间即便密码正确也不再签发 pending_token
        r_no_refresh = c_bf.post("/api/admin/login", json={"username": ctx["username"], "password": ctx["password"]})
        assert r_no_refresh.status_code == 429
        # 即使解锁，旧 pending_token 也因达到上限而被删除
        admin_login_guard.clear_for_admin(username=ctx["username"], admin_id=1)
        rv_stale = c_bf.post("/api/admin/login/verify", json={"pending_token": p_totp, "code": totp_code(ctx["secret"])})
        assert rv_stale.status_code == 400

        # 5. 敏感操作 /api/admin/recovery-codes 连续 5 次输错 TOTP 触发 429
        for i in range(4):
            rs = ac.post("/api/admin/recovery-codes", headers={"x-csrf-token": csrf}, json={"code": f"11111{i}"})
            assert rs.status_code == 400, rs.text
        rs_lock = ac.post("/api/admin/recovery-codes", headers={"x-csrf-token": csrf}, json={"code": "222222"})
        assert rs_lock.status_code == 429 and int(rs_lock.headers.get("retry-after", "0")) >= 1
    finally:
        env.stop()
    print("✅ test_admin_brute_force_guard_and_recovery_codes passed")


if __name__ == "__main__":
    test_admin_auth_csrf_and_password()
    test_users_isolation_and_privacy()
    test_homepage_filing_and_routes()
    test_tunnel_workers_scoped_per_user()
    test_admin_sessions_audit_delete_and_storage()
    test_admin_brute_force_guard_and_recovery_codes()
    print("\n🎉 管理后台核心测试全部通过！")
