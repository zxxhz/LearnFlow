"""管理后台、多租户隔离、每用户私有 LLM 配置/AI 用量与公开首页（LearnFlow 悬浮卡片）回归测试。"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from starlette.testclient import TestClient


def _bootstrap_admin(client, username="admin", password="AdminPass123!"):
    from server.admin_auth import ensure_setup_token, totp_code

    token = ensure_setup_token()
    r = client.post(
        "/api/admin/setup",
        json={"setup_token": token, "username": username, "password": password},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["step"] == "enroll"
    assert data["secret"]
    assert data["qr_data_uri"].startswith("data:image/svg+xml")
    secret = data["secret"]
    r2 = client.post(
        "/api/admin/setup/verify",
        json={"pending_token": data["pending_token"], "code": totp_code(secret)},
    )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["authenticated"] is True
    assert len(body["recovery_codes"]) == 8
    assert "lf_admin_session" in client.cookies
    return {
        "username": username,
        "password": password,
        "secret": secret,
        "csrf": body["csrf_token"],
        "recovery_codes": body["recovery_codes"],
    }


def _collect_main_logs():
    """挂接临时 logging handler，收集 server.main 启动日志（测试结束后需移除）。"""
    import logging

    class _ListHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.messages = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    logger = logging.getLogger("server.main")
    handler = _ListHandler()
    logger.addHandler(handler)
    return logger, handler


def test_setup_token_memory_only_and_isolated():
    print(">>> 正在测试首次初始化码仅存内存、不落盘、环境变量覆盖与测试间隔离...")
    import os
    from server.admin_auth import clear_setup_token_cache, ensure_setup_token
    from server.config import settings
    from server._test_support import IsolatedEnv

    old_env_token = os.environ.pop("ADMIN_SETUP_TOKEN", None)
    try:
        env1 = IsolatedEnv().start()
        try:
            t1 = ensure_setup_token()
            t2 = ensure_setup_token()
            assert t1 and t1 == t2
            assert not (settings.data_dir / "admin_setup_token.txt").exists()

            # 即使目录里残留旧的初始化码文件，也绝不读取
            stale_file = settings.data_dir / "admin_setup_token.txt"
            stale_file.write_text("stale-token-from-disk\n", encoding="utf-8")
            clear_setup_token_cache()
            t3 = ensure_setup_token()
            assert t3 != "stale-token-from-disk"
            assert not (settings.data_dir / "admin_setup_token.txt").exists() or stale_file.read_text(encoding="utf-8") == "stale-token-from-disk\n"
            t4 = ensure_setup_token()
            assert t3 and t3 == t4
            stale_file.unlink()
        finally:
            env1.stop()
        assert not (settings.data_dir / "admin_setup_token.txt").exists()

        # 新隔离环境（新 data_dir）不会串用上一个测试的 token
        env2 = IsolatedEnv().start()
        try:
            t5 = ensure_setup_token()
            assert t5 and t5 != t3
            assert not (settings.data_dir / "admin_setup_token.txt").exists()

            # ADMIN_SETUP_TOKEN 环境变量优先
            os.environ["ADMIN_SETUP_TOKEN"] = " fixed-token-from-env "
            assert ensure_setup_token() == "fixed-token-from-env"
            assert not (settings.data_dir / "admin_setup_token.txt").exists()
        finally:
            os.environ.pop("ADMIN_SETUP_TOKEN", None)
            env2.stop()
    finally:
        if old_env_token is not None:
            os.environ["ADMIN_SETUP_TOKEN"] = old_env_token
        clear_setup_token_cache()
    print("✅ 首次初始化码仅存内存、不落盘与隔离测试通过！")


def test_admin_bootstrap_login_2fa_and_csrf():
    print(">>> 正在测试管理员初始化、登录、2FA、恢复码、CSRF 与启动日志初始化码...")
    from server.admin_auth import ensure_setup_token, totp_code
    from server.admin_db import admin_db
    from server.config import settings
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    logger, handler = _collect_main_logs()
    try:
        # 启动前先取一次初始化码：应与 lifespan 启动日志中的初始化码一致
        pre_token = ensure_setup_token()
        assert ensure_setup_token() == pre_token
        assert not (settings.data_dir / "admin_setup_token.txt").exists()

        with TestClient(app) as client:
            # lifespan 启动日志包含初始化码，且不再声称写入文件
            setup_logs = [m for m in handler.messages if "初始化码" in m]
            assert setup_logs, f"启动日志未输出初始化码: {handler.messages}"
            assert pre_token in setup_logs[0]
            assert "保存在" not in setup_logs[0]
            assert "admin_setup_token.txt" not in setup_logs[0]
            assert "启动日志" in setup_logs[0]
            assert not (settings.data_dir / "admin_setup_token.txt").exists()

            r = client.get("/api/admin/session")
            assert r.status_code == 200
            assert r.json()["needs_setup"] is True
            assert r.json()["authenticated"] is False

            # 错误初始化码
            r_bad = client.post(
                "/api/admin/setup",
                json={"setup_token": "wrong-setup-token", "username": "admin", "password": "AdminPass123!"},
            )
            assert r_bad.status_code == 400

            ctx = _bootstrap_admin(client)
            assert admin_db.has_admin() is True
            assert not (settings.data_dir / "admin_setup_token.txt").exists()
            # 初始化完成后内存缓存被清理，admin_setup_token.txt 依旧不存在
            assert not (settings.data_dir / "admin_setup_token.txt").exists()

            # 已初始化后不可再次 setup
            r_again = client.post(
                "/api/admin/setup",
                json={"setup_token": "anything", "username": "admin2", "password": "AdminPass123!"},
            )
            assert r_again.status_code == 409

            # 会话状态与概览
            r_sess = client.get("/api/admin/session")
            assert r_sess.json()["authenticated"] is True
            assert r_sess.json()["csrf_token"] == ctx["csrf"]
            r_over = client.get("/api/admin/overview")
            assert r_over.status_code == 200
            assert r_over.json()["admin_username"] == "admin"

            # 管理后台静态页与资源（浅色主题，无暗色覆盖）
            r_admin = client.get("/admin")
            assert r_admin.status_code == 200
            assert "/admin/assets/app.js" in r_admin.text
            assert "<script>" not in r_admin.text.lower()
            assert client.get("/admin/assets/app.js").status_code == 200
            r_css = client.get("/admin/assets/style.css")
            assert r_css.status_code == 200
            assert "color-scheme: light" in r_css.text
            assert "color-scheme: dark" not in r_css.text
            assert "prefers-color-scheme" not in r_css.text

            # 仅持管理会话不能调用用户 API（必须 API key）
            assert client.get("/api/relay/status").status_code == 401

            # 新客户端：密码错误 / 正确密码进入 TOTP 步骤
            client2 = TestClient(app)
            r_login_bad = client2.post("/api/admin/login", json={"username": "admin", "password": "wrong-password"})
            assert r_login_bad.status_code == 401
            r_login = client2.post("/api/admin/login", json={"username": "admin", "password": ctx["password"]})
            assert r_login.status_code == 200
            assert r_login.json()["step"] == "totp"
            pending = r_login.json()["pending_token"]

            # 错误验证码
            r_wrong = client2.post("/api/admin/login/verify", json={"pending_token": pending, "code": "000000"})
            assert r_wrong.status_code == 401

            # 正确 TOTP
            r_totp = client2.post(
                "/api/admin/login/verify",
                json={"pending_token": pending, "code": totp_code(ctx["secret"])},
            )
            assert r_totp.status_code == 200, r_totp.text
            assert r_totp.json()["authenticated"] is True
            csrf2 = r_totp.json()["csrf_token"]
            assert "lf_admin_session" in client2.cookies

            # 恢复码登录且只能使用一次
            recovery = ctx["recovery_codes"][0]
            client3 = TestClient(app)
            r_l = client3.post("/api/admin/login", json={"username": "admin", "password": ctx["password"]})
            p3 = r_l.json()["pending_token"]
            r_rc = client3.post("/api/admin/login/verify", json={"pending_token": p3, "code": recovery})
            assert r_rc.status_code == 200, r_rc.text
            assert r_rc.json()["recovery_codes_remaining"] == 7
            # 同一恢复码再次登录失败
            r_l2 = client3.post("/api/admin/login", json={"username": "admin", "password": ctx["password"]})
            p4 = r_l2.json()["pending_token"]
            r_reuse = client3.post("/api/admin/login/verify", json={"pending_token": p4, "code": recovery})
            assert r_reuse.status_code == 401

            # CSRF：缺失/错误被拒，正确通过
            r_no_csrf = client2.post("/api/admin/users", json={"name": "csrf测试"})
            assert r_no_csrf.status_code == 403
            r_bad_csrf = client2.post(
                "/api/admin/users", json={"name": "csrf测试"}, headers={"x-csrf-token": "wrong"}
            )
            assert r_bad_csrf.status_code == 403
            r_ok = client2.post(
                "/api/admin/users", json={"name": "csrf测试"}, headers={"x-csrf-token": csrf2}
            )
            assert r_ok.status_code == 200, r_ok.text

            # 跨源 Origin 拒绝（写操作）
            r_origin = client2.post(
                "/api/admin/users",
                json={"name": "跨源"},
                headers={"x-csrf-token": csrf2, "origin": "https://evil.example"},
            )
            assert r_origin.status_code == 403
        assert not (settings.data_dir / "admin_setup_token.txt").exists()
    finally:
        logger.removeHandler(handler)
        env.stop()
    print("✅ 管理员初始化/登录/2FA/恢复码/CSRF 与启动日志初始化码测试通过！")


def test_admin_users_keys_llm_privacy_usage_and_tenant_isolation():
    print(">>> 正在测试用户/Key 生命周期、LLM 配置与 AI 用量隐私、租户隔离...")
    from server.admin_db import admin_db
    from server.main import app
    from server.tenancy import record_current_ai_usage, reset_current_auth, set_current_auth
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        admin_client = TestClient(app)
        ctx = _bootstrap_admin(admin_client)
        csrf = ctx["csrf"]

        # 创建随机 key 用户
        r_u1 = admin_client.post(
            "/api/admin/users",
            headers={"x-csrf-token": csrf},
            json={"name": "用户A", "note": "主力设备"},
        )
        assert r_u1.status_code == 200, r_u1.text
        u1 = r_u1.json()["user"]
        key_a = r_u1.json()["key"]
        assert key_a.startswith("lfk_")
        assert key_a not in json.dumps(u1, ensure_ascii=False)
        assert "key_hash" not in u1
        assert u1["last_used_at"] is None
        assert u1["key_prefix"] != key_a

        # 自定义 key + 校验
        custom_key_b = "custom-key-user-b-1234567890"
        r_u2 = admin_client.post(
            "/api/admin/users",
            headers={"x-csrf-token": csrf},
            json={"name": "用户B", "note": "", "key": custom_key_b},
        )
        assert r_u2.status_code == 200, r_u2.text
        u2 = r_u2.json()["user"]
        key_b = r_u2.json()["key"]
        assert key_b == custom_key_b
        listed0 = {u["id"]: u for u in admin_client.get("/api/admin/users").json()["users"]}
        assert listed0[u1["id"]]["last_used_at"] is None
        assert listed0[u2["id"]]["last_used_at"] is None

        r_short = admin_client.post(
            "/api/admin/users", headers={"x-csrf-token": csrf}, json={"name": "短key", "key": "short"}
        )
        assert r_short.status_code == 400
        r_dup = admin_client.post(
            "/api/admin/users",
            headers={"x-csrf-token": csrf},
            json={"name": "重复key", "key": custom_key_b},
        )
        assert r_dup.status_code == 409

        ha = {"x-server-token": key_a}
        hb = {"x-server-token": key_b}
        client = TestClient(app)

        # 用户 A 私有 LLM 配置
        r_cfg = client.post(
            "/api/relay/ai-mode",
            headers=ha,
            json={
                "ai_mode": "cloud",
                "server_llm_base_url": "https://api.a.example/v1",
                "server_llm_api_key": "sk-aaa-secret",
                "server_llm_model": "model-a",
            },
        )
        assert r_cfg.status_code == 200, r_cfg.text
        cfg_a = r_cfg.json()
        assert cfg_a["server_llm_configured"] is True
        assert cfg_a["server_llm_model"] == "model-a"
        assert "sk-aaa-secret" not in r_cfg.text
        assert cfg_a["server_llm_api_key_masked"] != "sk-aaa-secret"

        # 用户 B 看不到 A 的 LLM 配置
        r_cfg_b = client.get("/api/relay/ai-mode", headers=hb)
        assert r_cfg_b.status_code == 200
        assert r_cfg_b.json()["server_llm_configured"] is False
        assert r_cfg_b.json()["server_llm_api_key_masked"] == ""
        assert "api.a.example" not in r_cfg_b.text

        # 记录 A 的云端 AI 用量（仅 A 自己可见）
        tok = set_current_auth({"user_id": u1["id"], "user_name": "用户A", "ip": "test"})
        try:
            record_current_ai_usage("test-scene", "model-a", 100, 50)
            record_current_ai_usage("test-scene", "model-a", 20, 30)
        finally:
            reset_current_auth(tok)

        r_usage_a = client.get("/api/relay/ai-usage?days=7", headers=ha)
        assert r_usage_a.status_code == 200
        usage_a = r_usage_a.json()
        assert usage_a["today"]["calls"] == 2
        assert usage_a["today"]["prompt_tokens"] == 120
        assert usage_a["today"]["completion_tokens"] == 80
        assert usage_a["totals"]["tokens"] == 200
        assert len(usage_a["days"]) == 7
        assert usage_a["by_model"][0]["model"] == "model-a"

        r_ai_a = client.get("/api/relay/ai-mode", headers=ha)
        assert r_ai_a.json()["ai_usage"]["today"]["calls"] == 2
        assert "sk-aaa-secret" not in r_ai_a.text

        # B 的用量为 0，且看不到 A
        r_usage_b = client.get("/api/relay/ai-usage?days=7", headers=hb)
        assert r_usage_b.json()["today"]["calls"] == 0

        # 管理后台不暴露任何用户的 LLM 配置、密钥或 AI 用量
        r_users = admin_client.get("/api/admin/users")
        assert r_users.status_code == 200
        users_text = json.dumps(r_users.json(), ensure_ascii=False)
        for forbidden in ("sk-aaa-secret", "model-a", "api.a.example", "ai_usage", "prompt_tokens", "server_llm"):
            assert forbidden not in users_text, f"管理端泄露字段: {forbidden}"
        # 列表中 u1/u2 均已有最后使用时间（刚才分别发过请求）
        listed = {u["id"]: u for u in r_users.json()["users"]}
        assert listed[u1["id"]]["last_used_at"] is not None
        assert listed[u2["id"]]["last_used_at"] is not None

        # 数据隔离：同名 id 在 A/B 各自保存自己的内容
        payload_a = {"courses": [{"id": "shared-course", "title": "A 的课程"}]}
        payload_b = {"courses": [{"id": "shared-course", "title": "B 的课程"}]}
        assert client.post("/api/relay/sync/push", headers=ha, json=payload_a).status_code == 200
        assert client.post("/api/relay/sync/push", headers=hb, json=payload_b).status_code == 200
        assert client.get("/api/relay/sync/pull", headers=ha).json()["courses"][0]["title"] == "A 的课程"
        assert client.get("/api/relay/sync/pull", headers=hb).json()["courses"][0]["title"] == "B 的课程"
        assert client.get("/api/courses", headers=ha).json()[0]["title"] == "A 的课程"
        assert client.get("/api/courses", headers=hb).json()[0]["title"] == "B 的课程"

        # 禁用 A -> 立即 401；B 不受影响
        r_disable = admin_client.patch(
            f"/api/admin/users/{u1['id']}",
            headers={"x-csrf-token": csrf},
            json={"enabled": False},
        )
        assert r_disable.status_code == 200
        assert r_disable.json()["user"]["enabled"] is False
        assert client.get("/api/relay/status", headers=ha).status_code == 401
        assert client.get("/api/relay/status", headers=hb).status_code == 200

        # 重新启用 -> 恢复
        r_enable = admin_client.patch(
            f"/api/admin/users/{u1['id']}",
            headers={"x-csrf-token": csrf},
            json={"enabled": True},
        )
        assert r_enable.status_code == 200
        assert client.get("/api/relay/status", headers=ha).status_code == 200

        # 轮换 key：旧 key 立即失效、新 key 可用、租户数据与私有 LLM 配置保留
        r_rot = admin_client.post(
            f"/api/admin/users/{u1['id']}/rotate",
            headers={"x-csrf-token": csrf},
            json={},
        )
        assert r_rot.status_code == 200, r_rot.text
        new_key_a = r_rot.json()["key"]
        assert new_key_a != key_a and new_key_a.startswith("lfk_")
        assert client.get("/api/relay/status", headers=ha).status_code == 401
        ha2 = {"x-server-token": new_key_a}
        assert client.get("/api/relay/status", headers=ha2).status_code == 200
        assert client.get("/api/relay/sync/pull", headers=ha2).json()["courses"][0]["title"] == "A 的课程"
        cfg_a_after = client.get("/api/relay/ai-mode", headers=ha2).json()
        assert cfg_a_after["server_llm_configured"] is True
        assert cfg_a_after["ai_usage"]["today"]["calls"] == 2

        # 用户数据目录独立
        from server.tenancy import get_tenant_db_path
        assert get_tenant_db_path(u1["id"]) != get_tenant_db_path(u2["id"])
        assert get_tenant_db_path(u1["id"]).exists()
        assert get_tenant_db_path(u2["id"]).exists()
    finally:
        env.stop()
    print("✅ 用户/Key 生命周期、LLM/AI 用量隐私与租户隔离测试通过！")


def test_homepage_filing_settings_and_app_routes():
    print(">>> 正在测试公开首页（LearnFlow 悬浮卡片、白色主题）、备案设置、/app 与 /admin 路由...")
    from server.config import settings
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        # 构造临时前端静态产物
        static_dir = env.tmp_dir / "static"
        (static_dir / "assets").mkdir(parents=True, exist_ok=True)
        (static_dir / "index.html").write_text("<html><body>APP_SHELL</body></html>", encoding="utf-8")
        (static_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
        settings.static_dir = static_dir

        admin_client = TestClient(app)
        ctx = _bootstrap_admin(admin_client)
        csrf = ctx["csrf"]
        user, key = env.create_user("页面测试用户")
        h = {"x-server-token": key}

        # 未配置备案号时首页为白色 LearnFlow 悬浮卡片页：无近黑背景、无 footer
        r_home = admin_client.get("/")
        assert r_home.status_code == 200
        home = r_home.text
        assert "onmouseover" not in home.lower() and "onclick" not in home.lower()
        assert "LearnFlow" in home
        assert "<title>LearnFlow</title>" in home
        # 白色主题（不含旧近黑背景）
        assert "#15171c" not in home.lower()
        assert "#fff" in home.lower()
        assert "color-scheme: light" in home
        # 首页为白色 LearnFlow 立体悬浮卡片：始终悬浮静止，鼠标靠近时按连续指针位置朝反方向轻微倾斜躲开
        assert 'class="lf-card"' in home
        assert "<script" in home.lower()
        assert "nonce-" in r_home.headers.get("content-security-policy", "")
        assert "rotate3d(" in home and "Math.exp(" in home and "requestAnimationFrame" in home
        assert "buffer = 84" in home and "limit = 8" in home
        assert "event.pointerType && event.pointerType !== 'mouse'" in home
        assert "firesTouchEvents" in home
        assert "'PointerEvent' in window" in home and "mousemove" in home
        assert "blur(14px)" in home and "13cqw" in home
        assert "prefers-reduced-motion" not in home
        assert '<footer class="filing">' not in home  # 未配置备案号时不渲染 footer
        assert not (settings.data_dir / "admin_setup_token.txt").exists()

        # 备案设置非法链接拒绝
        r_bad = admin_client.put(
            "/api/admin/site-settings",
            headers={"x-csrf-token": csrf},
            json={"icp_number": "京ICP备1号", "icp_url": "javascript:alert(1)"},
        )
        assert r_bad.status_code == 400

        r_no_csrf = admin_client.put(
            "/api/admin/site-settings",
            headers={},
            json={"icp_number": "京ICP备1号"},
        )
        assert r_no_csrf.status_code == 403

        r_save = admin_client.put(
            "/api/admin/site-settings",
            headers={"x-csrf-token": csrf},
            json={
                "icp_number": "京ICP备12345678号-1",
                "icp_url": "https://beian.miit.gov.cn/",
                "police_number": "京公网安备11010502000000号",
                "police_url": "https://beian.mps.gov.cn/#/query/webSearch",
            },
        )
        assert r_save.status_code == 200, r_save.text

        r_home2 = admin_client.get("/")
        assert "LearnFlow" in r_home2.text
        assert '<footer class="filing">' in r_home2.text
        assert "京ICP备12345678号-1" in r_home2.text
        assert "京公网安备11010502000000号" in r_home2.text
        assert 'href="https://beian.miit.gov.cn/"' in r_home2.text
        assert 'href="https://beian.mps.gov.cn/#/query/webSearch"' in r_home2.text

        # 备案号中特殊字符会被 HTML 转义，不产生注入
        r_xss = admin_client.put(
            "/api/admin/site-settings",
            headers={"x-csrf-token": csrf},
            json={
                "icp_number": '<script>alert(1)</script>',
                "icp_url": "https://beian.miit.gov.cn/",
                "police_number": "",
                "police_url": "",
            },
        )
        assert r_xss.status_code == 200
        r_home3 = admin_client.get("/")
        assert "<script>alert(1)</script>" not in r_home3.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r_home3.text

        # /app 未带 key 401 录入页（浅色主题，暗色模式不覆盖）；带 key 返回 SPA 且不显示备案号
        r_app_unauth = admin_client.get("/app/", headers={"accept": "text/html"})
        assert r_app_unauth.status_code == 401
        assert "token-input" in r_app_unauth.text
        assert "color-scheme: light" in r_app_unauth.text
        assert "prefers-color-scheme" not in r_app_unauth.text
        assert "#0b1120" not in r_app_unauth.text
        assert "#1e293b" not in r_app_unauth.text
        r_app = admin_client.get(
            "/app/", headers={**h, "accept": "text/html"}
        )
        assert r_app.status_code == 200, r_app.text
        assert "APP_SHELL" in r_app.text
        assert "京ICP备" not in r_app.text
        # SPA 子路由回退与静态资源
        r_app_route = admin_client.get(
            "/app/bank/demo", headers={**h, "accept": "text/html"}
        )
        assert r_app_route.status_code == 200
        assert "APP_SHELL" in r_app_route.text
        assert admin_client.get("/app/assets/app.js").status_code == 200
        assert admin_client.get("/app/assets/missing.js").status_code == 404

        # 管理后台页面同样不显示备案号，且静态资源为浅色主题
        r_admin = admin_client.get("/admin")
        assert r_admin.status_code == 200
        assert "京ICP备" not in r_admin.text
        r_admin_css = admin_client.get("/admin/assets/style.css")
        assert r_admin_css.status_code == 200
        css = r_admin_css.text
        assert "color-scheme: light" in css
        assert "color-scheme: dark" not in css
        assert "--bg: #ffffff" in css
        assert "rgba(255, 255, 255, 0.94)" in css  # topbar 半透明浅色背景
        assert "rgba(14, 17, 22" not in css
        assert "#0e1116" not in css and "#161b22" not in css
        r_admin_js = admin_client.get("/admin/assets/app.js")
        assert r_admin_js.status_code == 200
        js_text = r_admin_js.text
        for dark_hex in ("#0e1116", "#161b22", "#15171c", "#0b1120"):
            assert dark_hex not in js_text.lower()

        # SPA 密钥录入接口：错误 key 401，正确 key 下发 Cookie
        c_verify = TestClient(app)
        r_v_bad = c_verify.post("/auth/verify", headers={"x-server-token": "bad-key"})
        assert r_v_bad.status_code == 401
        r_v_ok = c_verify.post("/auth/verify", headers={"x-server-token": key})
        assert r_v_ok.status_code == 200
        assert "lf_server_token" in c_verify.cookies
        r_app_cookie = c_verify.get("/app/", headers={"accept": "text/html"})
        assert r_app_cookie.status_code == 200
    finally:
        env.stop()
    print("✅ 公开首页（LearnFlow 悬浮卡片、白色主题）、备案设置与 /app /admin 路由测试通过！")


def test_tunnel_workers_scoped_per_user():
    print(">>> 正在测试反向隧道 Worker 按用户隔离与断开...")
    from server.tunnel import tunnel_manager

    class MockWebSocket:
        def __init__(self):
            self.sent_messages = []
            self.closed = False
            self.close_code = None

        async def send_text(self, text: str):
            self.sent_messages.append(text)

        async def close(self, code: int = 1000, reason: str = ""):
            self.closed = True
            self.close_code = code

    async def run():
        ws_a = MockWebSocket()
        ws_b = MockWebSocket()
        worker_a = await tunnel_manager.register(ws_a, {"client_name": "A"}, user_id="user-a")
        worker_b = await tunnel_manager.register(ws_b, {"client_name": "B"}, user_id="user-b")
        try:
            assert tunnel_manager.get_active_worker("user-a").worker_id == worker_a.worker_id
            assert tunnel_manager.get_active_worker("user-b").worker_id == worker_b.worker_id
            assert tunnel_manager.get_active_worker("user-c") is None
            assert tunnel_manager.is_worker_online("user-a") is True
            assert tunnel_manager.is_worker_online("user-c") is False

            # 派发给 user-a 的请求只会发给 A 的 Worker
            chunks = []

            async def do_dispatch():
                async for chunk in tunnel_manager.dispatch_request(
                    method="POST", path="/api/tutor/chat", body={"message": "hi"}, timeout=5.0, user_id="user-a"
                ):
                    chunks.append(chunk)

            task = asyncio.create_task(do_dispatch())
            await asyncio.sleep(0.02)
            assert ws_a.sent_messages and not ws_b.sent_messages
            frame = json.loads(ws_a.sent_messages[-1])
            assert frame["type"] == "request"
            await tunnel_manager.handle_message(
                worker_a, json.dumps({"type": "chunk", "request_id": frame["request_id"], "data": "A-ok"})
            )
            await tunnel_manager.handle_message(
                worker_a, json.dumps({"type": "end", "request_id": frame["request_id"], "status_code": 200})
            )
            await task
            assert b"".join(chunks) == b"A-ok"

            # 断开 A 不影响 B
            count = await tunnel_manager.disconnect_user("user-a")
            assert count == 1
            assert ws_a.closed is True and ws_a.close_code == 4401
            assert ws_b.closed is False
            assert tunnel_manager.get_active_worker("user-a") is None
            assert tunnel_manager.get_active_worker("user-b") is not None
        finally:
            await tunnel_manager.unregister(worker_a.worker_id)
            await tunnel_manager.unregister(worker_b.worker_id)

    asyncio.run(run())
    assert tunnel_manager.count_active_workers() == 0
    print("✅ 反向隧道 Worker 按用户隔离与断开测试通过！")


def test_admin_password_change():
    print(">>> 正在测试管理员修改密码...")
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        ctx = _bootstrap_admin(client)
        r_wrong = client.post(
            "/api/admin/password",
            headers={"x-csrf-token": ctx["csrf"]},
            json={"current_password": "bad", "new_password": "NewAdminPass456!"},
        )
        assert r_wrong.status_code == 400
        r_ok = client.post(
            "/api/admin/password",
            headers={"x-csrf-token": ctx["csrf"]},
            json={"current_password": ctx["password"], "new_password": "NewAdminPass456!"},
        )
        assert r_ok.status_code == 200, r_ok.text
        new_csrf = r_ok.json()["csrf_token"]
        assert new_csrf != ctx["csrf"]

        # 旧密码失效，新密码可登录
        c2 = TestClient(app)
        assert c2.post(
            "/api/admin/login", json={"username": "admin", "password": ctx["password"]}
        ).status_code == 401
        r_login = c2.post(
            "/api/admin/login", json={"username": "admin", "password": "NewAdminPass456!"}
        )
        assert r_login.status_code == 200
        assert r_login.json()["step"] == "totp"
    finally:
        env.stop()
    print("✅ 管理员修改密码测试通过！")


if __name__ == "__main__":
    test_setup_token_memory_only_and_isolated()
    test_admin_bootstrap_login_2fa_and_csrf()
    test_admin_users_keys_llm_privacy_usage_and_tenant_isolation()
    test_homepage_filing_settings_and_app_routes()
    test_tunnel_workers_scoped_per_user()
    test_admin_password_change()
    print("\n🎉🎉🎉 管理后台与多租户隔离测试全部通过！")
