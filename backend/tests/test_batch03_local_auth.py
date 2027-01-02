"""批次 0.3b-1 定向验收：桌面管理授权 local_admin、probe、路由级拦截、设置白名单。"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_CREATED_TMP = Path(tempfile.mkdtemp(prefix="lf-local-auth-"))
os.environ.setdefault("APP_DATA_DIR", str(_CREATED_TMP))
os.environ["APP_OPEN_BROWSER"] = "false"
atexit.register(lambda: shutil.rmtree(_CREATED_TMP, ignore_errors=True))

from starlette.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services import desktop_auth, system as system_service  # noqa: E402
from app.services.desktop_auth import (  # noqa: E402
    DESKTOP_ADMIN_COOKIE,
    DESKTOP_ADMIN_HEADER,
    DESKTOP_ADMIN_TOKEN_ENV,
)

ADMIN_TOKEN = "desk-admin-token-1234567890"
LAN_TOKEN = "lan-token-1234567890"
ADMIN_DENIED = {"code": "ADMIN_SCOPE_REQUIRED", "detail": "仅桌面管理端允许此操作"}
SETTINGS_DENIED = {"code": "ADMIN_SCOPE_REQUIRED", "detail": "仅桌面管理端允许修改此设置"}


def _reset_system_caches() -> None:
    system_service._TOKEN_CACHE = None  # noqa: SLF001
    system_service._LAN_CACHE = None  # noqa: SLF001


def _clear_data_flags() -> None:
    data_dir = settings.data_dir
    for name in ("access_token.txt", "lan_access_enabled.txt", "instance_id.txt"):
        p = data_dir / name
        if p.exists():
            p.unlink()


def _enable_lan(token: str) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "access_token.txt").write_text(token, encoding="utf-8")
    (settings.data_dir / "lan_access_enabled.txt").write_text("1", encoding="utf-8")
    _reset_system_caches()


def _client(host: str, *, context: bool = False):
    kwargs = dict(base_url="http://127.0.0.1:8420", client=(host, 50000))
    if context:
        return TestClient(app, **kwargs)
    return TestClient(app, **kwargs)


def _read_db_llm() -> str:
    with sqlite3.connect(str(settings.db_path)) as conn:
        row = conn.execute("SELECT llm FROM app_settings WHERE id = 'local'").fetchone()
    assert row is not None
    return row[0]


class ProbeAndDesktopAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_data_flags()
        _reset_system_caches()
        desktop_auth.reset_desktop_sessions()
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN

    def tearDown(self) -> None:
        desktop_auth.reset_desktop_sessions()

    def test_probe_minimal_and_loopback_only(self) -> None:
        loopback = _client("127.0.0.1")
        r = loopback.get("/api/system/probe")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(set(body.keys()), {"app", "ready", "port"})
        self.assertEqual(body["app"], "learnflow")
        self.assertIs(body["ready"], True)
        self.assertEqual(body["port"], settings.port)
        self.assertEqual(loopback.head("/api/system/probe").status_code, 200)

        remote = _client("192.168.1.50")
        self.assertEqual(remote.get("/api/system/probe").status_code, 403)
        self.assertEqual(remote.head("/api/system/probe").status_code, 403)
        self.assertEqual(
            remote.get("/api/system/probe", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}).status_code,
            403,
        )
        self.assertEqual(
            remote.post(
                "/api/system/desktop-auth", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
            ).status_code,
            403,
        )

    def test_desktop_auth_header_cookie_and_fail_closed(self) -> None:
        loopback = _client("127.0.0.1")
        self.assertEqual(loopback.post("/api/system/desktop-auth").status_code, 403)
        self.assertEqual(
            loopback.post(
                "/api/system/desktop-auth", headers={DESKTOP_ADMIN_HEADER: "wrong-token"}
            ).status_code,
            403,
        )
        ok = loopback.post(
            "/api/system/desktop-auth", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json(), {"ok": True, "access_scope": "local_admin"})
        set_cookie = ok.headers.get("set-cookie", "")
        low = set_cookie.lower()
        self.assertIn(f"{DESKTOP_ADMIN_COOKIE}=lfd_", set_cookie)
        self.assertIn("httponly", low)
        self.assertIn("samesite=strict", low)
        self.assertIn("path=/", low)

        # Cookie 生效：capabilities 升为 local_admin 且代码执行能力开启
        cap = loopback.get("/api/capabilities")
        self.assertEqual(cap.status_code, 200, cap.text)
        self.assertEqual(cap.headers.get("cache-control"), "no-store, must-revalidate")
        self.assertEqual(cap.json()["access_scope"], "local_admin")
        self.assertEqual(cap.json()["auth_status"], "authenticated")
        self.assertEqual(cap.json()["features"]["code_execution"], "ready")

        # 会话重置后旧 Cookie 立即失效 -> capabilities expired、业务 API 401；
        # 但非 /api/ 的 GET / 放行以允许桌面壳重载页面并重新交换新会话 Cookie
        desktop_auth.reset_desktop_sessions()
        expired = loopback.get("/api/capabilities")
        self.assertEqual(expired.status_code, 200, expired.text)
        self.assertEqual(expired.json()["auth_status"], "expired")
        self.assertIsNone(expired.json()["access_scope"])
        self.assertEqual(loopback.get("/api/system/access-info").status_code, 401)
        self.assertEqual(loopback.get("/api/settings").status_code, 401)
        self.assertNotEqual(loopback.get("/").status_code, 401)
        reauth = loopback.post(
            "/api/system/desktop-auth", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        )
        self.assertEqual(reauth.status_code, 200, reauth.text)
        self.assertEqual(loopback.get("/api/capabilities").json()["access_scope"], "local_admin")

        # 环境变量为空时 fail-closed：即使带匹配字面量也不得成为 local_admin
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ""
        fresh = _client("127.0.0.1")
        self.assertEqual(
            fresh.post(
                "/api/system/desktop-auth", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
            ).status_code,
            403,
        )
        cap2 = fresh.get("/api/capabilities", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN})
        self.assertEqual(cap2.status_code, 200, cap2.text)
        self.assertNotEqual(cap2.json()["access_scope"], "local_admin")
        self.assertEqual(cap2.json()["auth_status"], "expired")

    def test_forged_headers_do_not_grant_admin(self) -> None:
        loopback = _client("127.0.0.1")
        spoof = {
            "x-learnflow-runtime": "tauri",
            "x-learnflow-access-scope": "local_admin",
            "x-desktop-admin": "1",
        }
        cap = loopback.get("/api/capabilities", headers=spoof)
        self.assertEqual(cap.status_code, 200, cap.text)
        self.assertEqual(cap.json()["access_scope"], "local_browser")
        self.assertEqual(cap.json()["auth_status"], "authenticated")
        denied = loopback.get("/api/system/access-info", headers=spoof)
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json(), ADMIN_DENIED)


class AccessScopeAndRouteGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_data_flags()
        _reset_system_caches()
        desktop_auth.reset_desktop_sessions()
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN

    def tearDown(self) -> None:
        desktop_auth.reset_desktop_sessions()

    def test_three_scopes_and_remote_never_elevates(self) -> None:
        loopback = _client("127.0.0.1")
        cap = loopback.get("/api/capabilities")
        self.assertEqual(cap.json()["access_scope"], "local_browser")
        self.assertEqual(cap.json()["auth_status"], "authenticated")
        self.assertEqual(cap.json()["features"]["code_execution"], "disabled")

        admin_cap = loopback.get(
            "/api/capabilities", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        )
        self.assertEqual(admin_cap.json()["access_scope"], "local_admin")
        self.assertEqual(admin_cap.json()["auth_status"], "authenticated")
        self.assertEqual(admin_cap.json()["features"]["code_execution"], "ready")

        remote = _client("192.168.1.50")
        # 局域网关闭：无凭据 anonymous
        anon = remote.get("/api/capabilities")
        self.assertEqual(anon.status_code, 200, anon.text)
        self.assertEqual(anon.json()["auth_status"], "anonymous")
        self.assertIsNone(anon.json()["access_scope"])
        # 非回环带正确桌面令牌仍不得提权，desktop-auth 403
        r_desktop = remote.post(
            "/api/system/desktop-auth", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        )
        self.assertEqual(r_desktop.status_code, 403)
        r_cap = remote.get(
            "/api/capabilities", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        )
        self.assertEqual(r_cap.status_code, 200, r_cap.text)
        self.assertNotEqual(r_cap.json()["access_scope"], "local_admin")
        self.assertEqual(r_cap.json()["auth_status"], "expired")
        self.assertEqual(
            remote.get("/api/system/access-info", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}).status_code,
            403,
        )

        # 开启局域网并携带有效令牌 -> lan_client；叠加桌面令牌也不得提权
        _enable_lan(LAN_TOKEN)
        lan = remote.get("/api/capabilities", headers={"x-access-token": LAN_TOKEN})
        self.assertEqual(lan.status_code, 200, lan.text)
        self.assertEqual(lan.json()["access_scope"], "lan_client")
        self.assertEqual(lan.json()["auth_status"], "authenticated")
        both = remote.get(
            "/api/capabilities",
            headers={
                "x-access-token": LAN_TOKEN,
                DESKTOP_ADMIN_HEADER: ADMIN_TOKEN,
            },
        )
        self.assertEqual(both.json()["access_scope"], "lan_client")
        self.assertNotEqual(both.json()["access_scope"], "local_admin")
        denied = remote.get(
            "/api/system/access-info", headers={"x-access-token": LAN_TOKEN}
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.json(), ADMIN_DENIED)

    def test_invalid_credentials_loopback_and_remote(self) -> None:
        loopback = _client("127.0.0.1")
        cases = [
            {"headers": {DESKTOP_ADMIN_HEADER: "bad-admin"}},
            {"headers": {"cookie": f"{DESKTOP_ADMIN_COOKIE}=lfd_bogus"}},
            {"headers": {"cookie": "lf_token=bad-lan"}},
            {"headers": {"x-access-token": "bad-lan"}},
        ]
        for kwargs in cases:
            cap = loopback.get("/api/capabilities", **kwargs)
            self.assertEqual(cap.status_code, 200, cap.text)
            self.assertEqual(cap.json()["auth_status"], "expired", kwargs)
            self.assertIsNone(cap.json()["access_scope"])
            self.assertEqual(loopback.get("/api/version", **kwargs).status_code, 401)
        q = loopback.get("/api/capabilities?token=bad-lan")
        self.assertEqual(q.json()["auth_status"], "expired")
        self.assertEqual(loopback.get("/api/version?token=bad-lan").status_code, 401)

        remote = _client("192.168.1.50")
        self.assertEqual(remote.get("/api/capabilities").json()["auth_status"], "anonymous")
        self.assertEqual(
            remote.get("/api/capabilities", headers={"x-access-token": "wrong"}).json()["auth_status"],
            "expired",
        )
        self.assertEqual(
            remote.get(
                "/api/capabilities", headers={DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
            ).json()["auth_status"],
            "expired",
        )
        self.assertEqual(remote.get("/api/version").status_code, 403)

    def test_admin_route_interception_matrix(self) -> None:
        admin_paths = [
            ("POST", "/api/executions"),
            ("GET", "/api/runtime"),
            ("GET", "/api/runtime/status"),
            ("POST", "/api/runtime/install"),
            ("GET", "/api/system"),
            ("GET", "/api/system/access-info"),
            ("GET", "/api/system/backups"),
            ("POST", "/api/system/open-url"),
            ("GET", "/api/relay"),
            ("GET", "/api/relay/status"),
            ("POST", "/api/relay/sync/push"),
            ("GET", "/api/update"),
            ("GET", "/api/update/check"),
            ("GET", "/api/update/fast-latest.json"),
            ("POST", "/api/settings/open-data-dir"),
            ("POST", "/api/settings/open-downloads-dir"),
            ("GET", "/api/settings/mirrors"),
            ("POST", "/api/settings/mirrors/test"),
            ("POST", "/api/settings/mirrors/select"),
            ("PUT", "/api/settings/mirrors/custom/x"),
            ("POST", "/api/settings/llm/test"),
            ("GET", "/api/llm/ollama/models"),
        ]
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            for method, path in admin_paths:
                kwargs = {"json": {}} if method in ("POST", "PUT") else {}
                r = client.request(method, path, **kwargs)
                self.assertEqual(r.status_code, 403, f"{method} {path}: {r.text}")
                self.assertEqual(r.json(), ADMIN_DENIED, f"{method} {path}")

            # 保留 GET /api/documents/{id}/executions（非管理路由）
            keep = client.get("/api/documents/does-not-exist/executions")
            self.assertEqual(keep.status_code, 200, keep.text)
            self.assertEqual(keep.json(), [])

            # probe 豁免；desktop-auth 非管理路由拦截而是路由自身校验 403
            self.assertEqual(client.get("/api/system/probe").status_code, 200)
            self.assertEqual(client.head("/api/system/probe").status_code, 200)
            da = client.post("/api/system/desktop-auth", headers={DESKTOP_ADMIN_HEADER: "bad"})
            self.assertEqual(da.status_code, 403)
            self.assertNotEqual(da.json().get("code"), "ADMIN_SCOPE_REQUIRED")

            # local_admin 放行：安全端点真实成功，危险/不存在端点不被管理拦截（405/404/400）
            admin_h = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
            self.assertEqual(client.get("/api/system/access-info", headers=admin_h).status_code, 200)
            self.assertEqual(client.get("/api/settings/mirrors", headers=admin_h).status_code, 200)
            self.assertEqual(
                client.get("/api/runtime/install/status", headers=admin_h).status_code, 200
            )
            self.assertEqual(client.get("/api/relay/status", headers=admin_h).status_code, 200)
            self.assertEqual(client.get("/api/system/probe", headers=admin_h).status_code, 200)
            self.assertEqual(
                client.get("/api/documents/does-not-exist/executions", headers=admin_h).status_code,
                200,
            )
            exec_r = client.post("/api/executions", headers=admin_h, json={})
            self.assertIn(exec_r.status_code, (400, 422), exec_r.text)

            safe_admin_probes = [
                ("GET", "/api/settings/open-data-dir"),
                ("GET", "/api/settings/open-downloads-dir"),
                ("GET", "/api/settings/llm/test"),
                ("GET", "/api/settings/mirrors/test"),
                ("POST", "/api/llm/ollama/models"),
                ("GET", "/api/update/does-not-exist"),
                ("DELETE", "/api/runtime"),
                ("GET", "/api/system"),
                ("GET", "/api/relay"),
                ("GET", "/api/update"),
            ]
            for method, path in safe_admin_probes:
                r = client.request(method, path, headers=admin_h)
                self.assertNotEqual(r.status_code, 403, f"{method} {path}: {r.text}")
                if r.status_code == 403:
                    self.assertNotEqual(r.json().get("code"), "ADMIN_SCOPE_REQUIRED")


class SettingsScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_data_flags()
        _reset_system_caches()
        desktop_auth.reset_desktop_sessions()
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN

    def tearDown(self) -> None:
        desktop_auth.reset_desktop_sessions()

    def _seed_admin_settings(self, client) -> dict:
        admin_h = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        payload = {
            "llm": {
                "base_url": "https://api.example.com/v1",
                "api_key": "sk-test-1234567890",
                "model": "demo-model",
            },
            "scenes": {
                "generation": {
                    "base_url": "https://scene.example.com/v1",
                    "api_key": "sk-scene-12345678",
                    "model": "scene-model",
                },
                "chat": {"base_url": "", "api_key": "", "model": ""},
                "task": {"base_url": "", "api_key": "", "model": ""},
            },
            "preferences": {"chapter_length": 3500, "exercises_per_kp": 2},
        }
        r = client.put("/api/settings", headers=admin_h, json=payload)
        self.assertEqual(r.status_code, 200, r.text)
        return admin_h

    def test_settings_redaction_and_atomic_whitelist(self) -> None:
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as client:
            admin_h = self._seed_admin_settings(client)

            admin_view = client.get("/api/settings", headers=admin_h).json()
            self.assertEqual(admin_view["llm"]["base_url"], "https://api.example.com/v1")
            self.assertEqual(admin_view["llm"]["model"], "demo-model")
            self.assertIn("****", admin_view["llm"]["api_key"])
            self.assertEqual(admin_view["scenes"]["generation"]["base_url"], "https://scene.example.com/v1")
            self.assertEqual(admin_view["preferences"]["chapter_length"], 3500)

            pub = client.get("/api/settings")
            self.assertEqual(pub.status_code, 200, pub.text)
            pub_body = pub.json()
            self.assertEqual(
                pub_body["llm"],
                {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
            )
            self.assertEqual(
                pub_body["scenes"],
                {
                    "generation": {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
                    "chat": {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
                    "task": {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
                    "vision": {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
                },
            )
            self.assertEqual(pub_body["preferences"]["chapter_length"], 3500)
            self.assertNotIn("sk-test", json.dumps(pub_body))
            self.assertNotIn("api.example.com", json.dumps(pub_body))

            before_llm = _read_db_llm()
            bad_bodies = [
                {
                    "preferences": {"chapter_length": 4000},
                    "llm": {
                        "base_url": "https://evil.example/v1",
                        "api_key": "sk-evil-12345678",
                        "model": "evil",
                    },
                },
                {"preferences": {"chapter_length": 4000}, "llm": None},
                {"preferences": {"chapter_length": 4000}, "scenes": None},
                {"preferences": {"chapter_length": 4000}, "scenes": {}},
                {"llm": {}},
                {"scenes": {}},
                {"extra": 1},
                {"preferences": None},
                {"preferences": []},
                {"preferences": {"evil_field": 1}},
                {"preferences": {"chapter_length": 4000}, "extra": 1},
            ]
            for bad in bad_bodies:
                r = client.put("/api/settings", json=bad)
                self.assertEqual(r.status_code, 403, f"{bad}: {r.text}")
                self.assertEqual(r.json(), SETTINGS_DENIED, f"{bad}")

            # 原子拒绝：preferences 与 llm 均未改变，row.llm 字符串逐字节不变
            still = client.get("/api/settings", headers=admin_h).json()
            self.assertEqual(still["preferences"]["chapter_length"], 3500)
            self.assertEqual(still["llm"], admin_view["llm"])
            self.assertEqual(still["scenes"], admin_view["scenes"])
            self.assertEqual(_read_db_llm(), before_llm)

            # 非 dict / 非 JSON -> 400
            self.assertEqual(client.put("/api/settings", json=[1, 2]).status_code, 400)
            self.assertEqual(
                client.put(
                    "/api/settings",
                    content=b"not-json",
                    headers={"content-type": "application/json"},
                ).status_code,
                400,
            )

            # 合法 preferences-only：仅更新 preferences，响应仍脱敏，row.llm 不变
            ok = client.put("/api/settings", json={"preferences": {"chapter_length": 4000}})
            self.assertEqual(ok.status_code, 200, ok.text)
            ok_body = ok.json()
            self.assertEqual(ok_body["preferences"]["chapter_length"], 4000)
            self.assertEqual(
                ok_body["llm"],
                {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
            )
            self.assertEqual(ok_body["scenes"]["generation"]["base_url"], "")
            self.assertEqual(_read_db_llm(), before_llm)

            after = client.get("/api/settings", headers=admin_h).json()
            self.assertEqual(after["preferences"]["chapter_length"], 4000)
            self.assertEqual(after["llm"], admin_view["llm"])
            self.assertEqual(after["scenes"], admin_view["scenes"])

            # local_admin 仍可走完整更新逻辑（api_key 掩码继承）
            full = client.put(
                "/api/settings",
                headers=admin_h,
                json={
                    "llm": {
                        "base_url": "https://api.example.com/v1",
                        "api_key": "****",
                        "model": "demo-model-2",
                    }
                },
            )
            self.assertEqual(full.status_code, 200, full.text)
            full_body = full.json()
            self.assertEqual(full_body["llm"]["model"], "demo-model-2")
            self.assertIn("****", full_body["llm"]["api_key"])
            self.assertNotEqual(full_body["llm"]["api_key"], "****")

    def test_settings_lan_client_scope(self) -> None:
        _enable_lan(LAN_TOKEN)
        with TestClient(
            app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)
        ) as admin_client:
            admin_h = self._seed_admin_settings(admin_client)
            before_llm = _read_db_llm()
            admin_view = admin_client.get("/api/settings", headers=admin_h).json()

            with TestClient(
                app, base_url="http://127.0.0.1:8420", client=("192.168.1.50", 50000)
            ) as remote:
                lan_h = {"x-access-token": LAN_TOKEN}
                pub = remote.get("/api/settings", headers=lan_h)
                self.assertEqual(pub.status_code, 200, pub.text)
                self.assertEqual(
                    pub.json()["llm"],
                    {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
                )
                self.assertEqual(pub.json()["scenes"]["generation"]["base_url"], "")
                self.assertEqual(pub.json()["preferences"]["chapter_length"], 3500)

                ok = remote.put(
                    "/api/settings", headers=lan_h, json={"preferences": {"chapter_length": 3600}}
                )
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(ok.json()["preferences"]["chapter_length"], 3600)
                self.assertEqual(
                    ok.json()["llm"],
                    {"base_url": "", "api_key": "", "model": "", "reasoning_effort": ""},
                )
                self.assertEqual(_read_db_llm(), before_llm)

                denied = remote.put(
                    "/api/settings",
                    headers=lan_h,
                    json={
                        "preferences": {"chapter_length": 3700},
                        "llm": {"base_url": "https://evil.example/v1"},
                    },
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json(), SETTINGS_DENIED)

                self.assertEqual(remote.get("/api/settings").status_code, 401)

            after = admin_client.get("/api/settings", headers=admin_h).json()
            self.assertEqual(after["preferences"]["chapter_length"], 3600)
            self.assertEqual(after["llm"], admin_view["llm"])
            self.assertEqual(_read_db_llm(), before_llm)


class LanLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_data_flags()
        _reset_system_caches()
        desktop_auth.reset_desktop_sessions()
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN

    def test_lan_rotation_disable_anonymous_expired(self) -> None:
        _enable_lan(LAN_TOKEN)
        remote = _client("192.168.1.50")
        lan_h = {"x-access-token": LAN_TOKEN}

        ok = remote.get("/api/capabilities", headers=lan_h)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["access_scope"], "lan_client")
        self.assertEqual(ok.json()["auth_status"], "authenticated")
        self.assertEqual(remote.get("/api/version", headers=lan_h).status_code, 200)

        # 无凭据 anonymous；错误凭据 expired
        self.assertEqual(remote.get("/api/capabilities").json()["auth_status"], "anonymous")
        wrong = remote.get("/api/capabilities", headers={"x-access-token": "wrong-token"})
        self.assertEqual(wrong.json()["auth_status"], "expired")
        self.assertIsNone(wrong.json()["access_scope"])
        self.assertEqual(remote.get("/api/version", headers={"x-access-token": "wrong-token"}).status_code, 401)

        # 令牌轮换：旧令牌即时失效（expired + API 401），新令牌生效
        new_token = system_service.rotate_access_token()
        self.assertNotEqual(new_token, LAN_TOKEN)
        old_cap = remote.get("/api/capabilities", headers=lan_h)
        self.assertEqual(old_cap.json()["auth_status"], "expired")
        self.assertEqual(remote.get("/api/version", headers=lan_h).status_code, 401)
        new_h = {"x-access-token": new_token}
        new_cap = remote.get("/api/capabilities", headers=new_h)
        self.assertEqual(new_cap.json()["access_scope"], "lan_client")
        self.assertEqual(new_cap.json()["auth_status"], "authenticated")
        self.assertEqual(remote.get("/api/version", headers=new_h).status_code, 200)

        # 关闭局域网：携带旧令牌 -> expired 且其余接口 403；无凭据 -> anonymous
        system_service.set_lan_access_enabled(False)
        off_with_token = remote.get("/api/capabilities", headers=new_h)
        self.assertEqual(off_with_token.status_code, 200, off_with_token.text)
        self.assertEqual(off_with_token.json()["auth_status"], "expired")
        self.assertIsNone(off_with_token.json()["access_scope"])
        off_anon = remote.get("/api/capabilities")
        self.assertEqual(off_anon.json()["auth_status"], "anonymous")
        self.assertEqual(remote.get("/api/version", headers=new_h).status_code, 403)
        self.assertEqual(remote.get("/api/version").status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
