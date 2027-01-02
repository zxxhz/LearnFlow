"""批次 0.3a-2 定向验收：不透明会话 Cookie、session_gen 撤销、CSRF、删除排空与租户设置。"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text
from starlette.testclient import TestClient

from learnflow_core.secretbox import EnvSecretBox

from server._test_support import IsolatedEnv
from server.admin_db import admin_db, hash_api_key, make_key_prefix
from server.auth import USER_SESSION_COOKIE
from server.main import app
from server.tenancy import get_tenant_storage_bytes
from server.tenant_db import rotate_tenant_secrets, tenant_engine_pool


class DataAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_secret_env = os.environ.get("SERVER_SECRET_KEYS")
        self.client = TestClient(app)
        self.client.__enter__()
        self.addCleanup(self._exit_client)

    def tearDown(self) -> None:
        if self._old_secret_env is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = self._old_secret_env

    def _exit_client(self) -> None:
        self.client.__exit__(None, None, None)

    def _relay_dbs(self) -> list[Path]:
        return list(self.env.tmp_dir.rglob("relay.db"))

    def _set_keys(self, value: str | None) -> None:
        if value is None:
            os.environ.pop("SERVER_SECRET_KEYS", None)
        else:
            os.environ["SERVER_SECRET_KEYS"] = value

    def _scan_plaintext(self, needle: str) -> list[Path]:
        hits: list[Path] = []
        for path in self.env.tmp_dir.rglob("*"):
            if not path.is_file():
                continue
            try:
                if needle.encode("utf-8") in path.read_bytes():
                    hits.append(path)
            except OSError:
                continue
        return hits

    def _verify(self, key: str, client: TestClient | None = None) -> tuple[str, str]:
        target = client or self.client
        resp = target.post("/auth/verify", headers={"x-server-token": key})
        self.assertEqual(resp.status_code, 200, resp.text)
        raw = resp.cookies.get(USER_SESSION_COOKIE)
        self.assertTrue(raw and raw.startswith("lfs_"))
        return raw, resp.headers.get("set-cookie", "")

    # 1) 两账号隔离 + 引擎池重开数据保留 + 零 relay.db
    def test_two_accounts_isolated_settings_and_engine_pool_reopen(self) -> None:
        self._set_keys("k1")
        user_a, key_a = self.env.create_user(name="账号A")
        user_b, key_b = self.env.create_user(name="账号B")
        uid_a, uid_b = str(user_a["id"]), str(user_b["id"])
        ha = {"x-server-token": key_a}
        hb = {"x-server-token": key_b}

        ra = self.client.put(
            "/api/settings",
            headers=ha,
            json={
                "preferences": {"adhd_mode": "a", "course_font_size": 18},
                "llm": {
                    "base_url": "https://api.a.example/v1",
                    "model": "model-a",
                    "api_key": "sk-alpha-12345678",
                },
            },
        )
        self.assertEqual(ra.status_code, 200, ra.text)
        body_a = ra.json()
        self.assertEqual(body_a["preferences"]["adhd_mode"], "a")
        self.assertEqual(body_a["llm"]["base_url"], "https://api.a.example/v1")
        self.assertEqual(body_a["llm"]["model"], "model-a")
        self.assertEqual(body_a["llm"]["api_key"], "sk-****5678")
        self.assertNotIn("sk-alpha-12345678", ra.text)

        rb = self.client.put(
            "/api/settings",
            headers=hb,
            json={"preferences": {"adhd_mode": "b"}},
        )
        self.assertEqual(rb.status_code, 200, rb.text)
        body_b = rb.json()
        self.assertEqual(body_b["preferences"]["adhd_mode"], "b")
        self.assertEqual(body_b["llm"]["base_url"], "")
        self.assertEqual(body_b["llm"]["api_key"], "")

        ga = self.client.get("/api/settings", headers=ha).json()
        gb = self.client.get("/api/settings", headers=hb).json()
        self.assertEqual(ga["preferences"]["adhd_mode"], "a")
        self.assertEqual(ga["preferences"]["course_font_size"], 18)
        self.assertEqual(ga["llm"]["api_key"], "sk-****5678")
        self.assertEqual(gb["preferences"]["adhd_mode"], "b")
        self.assertEqual(gb["llm"]["base_url"], "")

        dir_a = tenant_engine_pool.tenant_dir(uid_a)
        dir_b = tenant_engine_pool.tenant_dir(uid_b)
        self.assertTrue((dir_a / "learnflow.db").is_file())
        self.assertTrue((dir_b / "learnflow.db").is_file())
        self.assertNotEqual(dir_a, dir_b)
        self.assertEqual(self._relay_dbs(), [])

        # 统计 learnflow.db + files/，不依赖 relay.db
        before = get_tenant_storage_bytes(uid_a)
        (dir_a / "files").mkdir(parents=True, exist_ok=True)
        (dir_a / "files" / "note.txt").write_bytes(b"hello-files")
        after = get_tenant_storage_bytes(uid_a)
        self.assertEqual(after - before, len(b"hello-files"))
        self.assertEqual(self._relay_dbs(), [])

        # 关闭并重建引擎池后数据仍在
        self.client.portal.call(tenant_engine_pool.close_all)
        self.assertTrue((dir_a / "learnflow.db").is_file())
        ga2 = self.client.get("/api/settings", headers=ha).json()
        gb2 = self.client.get("/api/settings", headers=hb).json()
        self.assertEqual(ga2["preferences"]["adhd_mode"], "a")
        self.assertEqual(ga2["llm"]["api_key"], "sk-****5678")
        self.assertEqual(gb2["preferences"]["adhd_mode"], "b")
        self.assertEqual(self._relay_dbs(), [])

        # A 库内 tenant_secrets 为密文，B 库不存在 A 的密钥
        async def read_secrets(uid: str):
            async with tenant_engine_pool.session(uid) as db_session:
                return (
                    await db_session.execute(
                        text("SELECT key, ciphertext FROM tenant_secrets")
                    )
                ).all()

        secrets_a = self.client.portal.call(read_secrets, uid_a)
        secrets_b = self.client.portal.call(read_secrets, uid_b)
        self.assertEqual([row[0] for row in secrets_a], ["llm.api_key"])
        self.assertTrue(secrets_a[0][1].startswith("v1:"))
        self.assertNotIn("sk-alpha-12345678", secrets_a[0][1])
        self.assertEqual(secrets_b, [])
        self.assertEqual(self._scan_plaintext("sk-alpha-12345678"), [])

    # 2) 主密钥缺失：拒存密钥 503，偏好可存，无明文、不部分落盘
    def test_missing_secret_key_rejects_api_key_but_saves_preferences(self) -> None:
        self._set_keys(None)
        user, key = self.env.create_user(name="缺主密钥用户")
        uid = str(user["id"])
        headers = {"x-server-token": key}

        rejected = self.client.put(
            "/api/settings",
            headers=headers,
            json={
                "preferences": {"adhd_mode": "b"},
                "llm": {"base_url": "https://api.x.example/v1", "api_key": "UMBRELLA-SECRET-1234"},
            },
        )
        self.assertEqual(rejected.status_code, 503, rejected.text)
        self.assertEqual(rejected.json(), {
            "code": "SECRET_KEY_UNAVAILABLE",
            "detail": "服务端未配置有效主密钥 SERVER_SECRET_KEYS，暂不允许保存模型密钥；非 AI 学习功能仍可正常使用",
        })
        # 整请求被拒：偏好也未部分落盘
        current = self.client.get("/api/settings", headers=headers).json()
        self.assertEqual(current["preferences"]["adhd_mode"], "off")
        self.assertEqual(current["llm"]["base_url"], "")

        # 场景密钥同样被拒
        rejected_scene = self.client.put(
            "/api/settings",
            headers=headers,
            json={"scenes": {"chat": {"api_key": "SCENE-SECRET-5678"}}},
        )
        self.assertEqual(rejected_scene.status_code, 503, rejected_scene.text)
        self.assertEqual(rejected_scene.json()["code"], "SECRET_KEY_UNAVAILABLE")

        # 仅保存偏好不依赖主密钥
        ok = self.client.put(
            "/api/settings",
            headers=headers,
            json={"preferences": {"adhd_mode": "b", "highlight_colors": {"yellow": "#ffcc00"}}},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["preferences"]["adhd_mode"], "b")
        self.assertEqual(ok.json()["preferences"]["highlight_colors"]["yellow"], "#ffcc00")
        self.assertEqual(self.client.get("/api/settings", headers=headers).json()["preferences"]["adhd_mode"], "b")

        # 非敏感模型字段在无主密钥时也可保存
        meta_ok = self.client.put(
            "/api/settings",
            headers=headers,
            json={"llm": {"base_url": "https://api.no-key.example/v1", "model": "m"}},
        )
        self.assertEqual(meta_ok.status_code, 200, meta_ok.text)
        self.assertEqual(meta_ok.json()["llm"]["base_url"], "https://api.no-key.example/v1")
        self.assertEqual(meta_ok.json()["llm"]["api_key"], "")

        self.assertEqual(self._scan_plaintext("UMBRELLA-SECRET-1234"), [])
        self.assertEqual(self._scan_plaintext("SCENE-SECRET-5678"), [])
        self.assertTrue(tenant_engine_pool.db_path_for(uid).is_file())
        self.assertEqual(self._relay_dbs(), [])

    # 3) 主密钥轮换 k1 -> k2,k1 -> k2
    def test_secret_key_rotation_roundtrip_via_settings(self) -> None:
        self._set_keys("k1")
        user, key = self.env.create_user(name="轮换用户")
        uid = str(user["id"])
        headers = {"x-server-token": key}

        saved = self.client.put(
            "/api/settings",
            headers=headers,
            json={
                "llm": {"api_key": "sk-rot-12345678"},
                "scenes": {"chat": {"api_key": "sk-chat-87654321"}},
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["llm"]["api_key"], "sk-****5678")
        self.assertEqual(saved.json()["scenes"]["chat"]["api_key"], "sk-****4321")
        self.assertNotIn("sk-rot-12345678", saved.text)

        box21 = EnvSecretBox("k2,k1")
        result = self.client.portal.call(rotate_tenant_secrets, tenant_engine_pool, uid, box21, 1)
        self.assertEqual(result["remaining_old"], 0)
        self.assertEqual(result["reencrypted"], 2)

        # 仅留 k2 仍可解密并脱敏展示
        self._set_keys("k2")
        got = self.client.get("/api/settings", headers=headers).json()
        self.assertEqual(got["llm"]["api_key"], "sk-****5678")
        self.assertEqual(got["scenes"]["chat"]["api_key"], "sk-****4321")
        self.assertEqual(self._scan_plaintext("sk-rot-12345678"), [])
        self.assertEqual(self._scan_plaintext("sk-chat-87654321"), [])
        self.assertEqual(self._relay_dbs(), [])

    # 4) HttpOnly 不透明会话 Cookie、HTTPS Secure、旧 Cookie / ?token= 失效
    def test_verify_sets_httponly_opaque_cookie_and_never_raw_key(self) -> None:
        self._set_keys("k1")
        user, key = self.env.create_user(name="会话用户")
        raw, set_cookie = self._verify(key)
        lowered = set_cookie.lower()
        self.assertIn(f"{USER_SESSION_COOKIE}=", set_cookie)
        self.assertIn("httponly", lowered)
        self.assertIn("samesite=lax", lowered)
        self.assertIn("path=/", lowered)
        self.assertIn("max-age=2592000", lowered)
        self.assertNotIn("secure", lowered)
        self.assertNotIn(key, set_cookie)
        self.assertNotIn(key, raw)
        # 清除旧版原始 key Cookie
        self.assertIn("lf_server_token=", set_cookie)
        self.assertIn("lf_token=", set_cookie)

        # 会话 Cookie 可访问业务接口
        ok = self.client.get("/api/settings")
        self.assertEqual(ok.status_code, 200, ok.text)

        # 清掉浏览器 Cookie 罐，单独验证旧通道
        self.client.cookies.clear()

        # 旧版 Cookie 不再被接受（API 401，capabilities expired）
        legacy = self.client.get(
            "/api/settings", headers={"cookie": f"lf_server_token={key}"}
        )
        self.assertEqual(legacy.status_code, 401)
        cap_legacy = self.client.get(
            "/api/capabilities", headers={"cookie": f"lf_server_token={key}"}
        ).json()
        self.assertEqual(cap_legacy["auth_status"], "expired")

        # ?token= 不再被接受且不回写 Cookie
        q = self.client.get(f"/api/settings?token={key}")
        self.assertEqual(q.status_code, 401)
        self.assertNotIn("set-cookie", {k.lower() for k in q.headers.keys()})
        cap_q = self.client.get(f"/api/capabilities?token={key}").json()
        self.assertEqual(cap_q["auth_status"], "expired")

        # 无效/撤销会话 Cookie 判定为已提交失效凭据
        cap_bad = self.client.get(
            "/api/capabilities", headers={"cookie": f"{USER_SESSION_COOKIE}=lfs_invalid"}
        ).json()
        self.assertEqual(cap_bad["auth_status"], "expired")

        # HTTPS 下 Cookie 带 Secure
        https_client = TestClient(app, base_url="https://testserver")
        try:
            _, https_cookie = self._verify(key, client=https_client)
            self.assertIn("secure", https_cookie.lower())
            self.assertIn("httponly", https_cookie.lower())
        finally:
            https_client.close()

        # 默认不信任转发头：未声明可信代理时伪造 x-forwarded-proto=https 无效
        spoofed = self.client.post(
            "/auth/verify",
            headers={"x-server-token": key, "x-forwarded-proto": "https"},
        )
        self.assertNotIn("secure", spoofed.headers.get("set-cookie", "").lower())

        # 显式声明可信代理后，HTTPS 终结代理场景 Cookie 为 Secure
        with patch.dict(os.environ, {"TRUSTED_PROXIES": "127.0.0.1/32"}, clear=False):
            proxied_client = TestClient(app, client=("127.0.0.1", 50000))
            try:
                _, proxied_cookie = self._verify(key, client=proxied_client)
                self.assertNotIn("secure", proxied_cookie.lower())
                proxied = proxied_client.post(
                    "/auth/verify",
                    headers={"x-server-token": key, "x-forwarded-proto": "https"},
                )
                self.assertIn("secure", proxied.headers.get("set-cookie", "").lower())
            finally:
                proxied_client.close()
        self.assertEqual(self._relay_dbs(), [])

    # 5) logout 撤销会话并 expired；跨站 logout 403
    def test_logout_revokes_and_expired(self) -> None:
        self._set_keys("k1")
        _, key = self.env.create_user(name="登出用户")
        raw, _ = self._verify(key)
        cookie_header = {"cookie": f"{USER_SESSION_COOKIE}={raw}"}
        self.assertEqual(self.client.get("/api/settings", headers=cookie_header).status_code, 200)

        # 跨站 logout 被拒且会话仍有效
        cross = self.client.post(
            "/auth/logout",
            headers={
                **cookie_header,
                "origin": "https://evil.example",
                "sec-fetch-site": "cross-site",
            },
        )
        self.assertEqual(cross.status_code, 403, cross.text)
        self.assertEqual(cross.json(), {"code": "CSRF_REJECTED", "detail": "跨站请求已被拒绝"})
        self.assertEqual(self.client.get("/api/settings", headers=cookie_header).status_code, 200)

        # 同源 logout：撤销会话并清除三类 Cookie
        out = self.client.post(
            "/auth/logout",
            headers={**cookie_header, "origin": "http://testserver"},
        )
        self.assertEqual(out.status_code, 200, out.text)
        out_cookies = out.headers.get_list("set-cookie")
        joined = " ".join(out_cookies)
        self.assertIn(USER_SESSION_COOKIE, joined)
        self.assertIn("lf_server_token", joined)
        self.assertIn("lf_token", joined)

        # 旧会话 Cookie 重用立即失效
        self.assertEqual(self.client.get("/api/settings", headers=cookie_header).status_code, 401)
        cap = self.client.get("/api/capabilities", headers=cookie_header).json()
        self.assertEqual(cap["auth_status"], "expired")
        self.assertFalse(cap["authenticated"])
        self.assertIsNone(cap["user"])

        # 无会话 Cookie 的 logout 不要求 CSRF
        self.assertEqual(self.client.post("/auth/logout").status_code, 200)
        self.assertEqual(self._relay_dbs(), [])

    # 6) key 轮换 / 禁用 / 删除中：旧会话失效且 session_gen 递增
    def test_key_rotation_and_disable_invalidate_sessions_and_bump_gen(self) -> None:
        self._set_keys("k1")
        user, old_key = self.env.create_user(name="撤销用户")
        uid = str(user["id"])
        self.assertEqual(int(user["session_gen"]), 1)
        raw, _ = self._verify(old_key)
        cookie_header = {"cookie": f"{USER_SESSION_COOKIE}={raw}"}
        cap = self.client.get("/api/capabilities", headers=cookie_header).json()
        self.assertEqual(cap["user"]["session_gen"], 1)

        # 轮换 API key：代次 +1、旧会话与旧 key 均失效、新 key 可用
        new_key = "lfk_rotated_new_key_1234567890"
        rotated = admin_db.rotate_api_key(
            uid,
            hash_api_key(new_key),
            make_key_prefix(new_key),
        )
        self.assertEqual(int(rotated["session_gen"]), 2)
        self.assertEqual(self.client.get("/api/settings", headers=cookie_header).status_code, 401)
        self.assertEqual(
            self.client.get("/api/capabilities", headers=cookie_header).json()["auth_status"], "expired"
        )
        self.assertEqual(
            self.client.get("/api/settings", headers={"x-server-token": old_key}).status_code, 401
        )
        new_headers = {"x-server-token": new_key}
        self.assertEqual(self.client.get("/api/settings", headers=new_headers).status_code, 200)
        cap_new = self.client.get("/api/capabilities", headers=new_headers).json()
        self.assertEqual(cap_new["user"]["session_gen"], 2)

        raw2, _ = self._verify(new_key)
        cookie2 = {"cookie": f"{USER_SESSION_COOKIE}={raw2}"}
        self.assertEqual(self.client.get("/api/settings", headers=cookie2).status_code, 200)

        # 禁用：代次 +1、会话撤销、key 失效
        disabled = admin_db.update_api_user(uid, enabled=False)
        self.assertEqual(int(disabled["session_gen"]), 3)
        self.assertFalse(disabled["enabled"])
        self.assertEqual(self.client.get("/api/settings", headers=cookie2).status_code, 401)
        self.assertEqual(
            self.client.get("/api/capabilities", headers=cookie2).json()["auth_status"], "expired"
        )
        self.assertEqual(self.client.get("/api/settings", headers=new_headers).status_code, 401)

        # 重新启用不会恢复旧会话（代次不回退）
        reenabled = admin_db.update_api_user(uid, enabled=True)
        self.assertEqual(int(reenabled["session_gen"]), 3)
        self.assertEqual(self.client.get("/api/settings", headers=cookie2).status_code, 401)

        # 删除中（mark_api_user_deleting）：deleting=1、enabled=0、代次 +1 并撤销全部会话
        admin_db.mark_api_user_deleting(uid)
        marked = admin_db.get_api_user_by_id(uid)
        self.assertTrue(marked["deleting"])
        self.assertFalse(marked["enabled"])
        self.assertEqual(int(marked["session_gen"]), 4)
        self.assertEqual(self.client.get("/api/settings", headers=new_headers).status_code, 401)
        self.assertEqual(self._relay_dbs(), [])

    # 7) CSRF 防护规则
    def test_csrf_rules_for_session_cookie_writes(self) -> None:
        self._set_keys("k1")
        _, key = self.env.create_user(name="CSRF用户")
        raw, _ = self._verify(key)
        cookie_header = {"cookie": f"{USER_SESSION_COOKIE}={raw}"}

        def put(extra_headers: dict[str, str]):
            return self.client.put(
                "/api/settings",
                headers={**cookie_header, **extra_headers},
                json={"preferences": {"adhd_mode": "a"}},
            )

        # 缺 Origin & Referer -> 403
        missing = put({})
        self.assertEqual(missing.status_code, 403, missing.text)
        self.assertEqual(missing.json(), {"code": "CSRF_REJECTED", "detail": "跨站请求已被拒绝"})
        only_sec_fetch_none = put({"sec-fetch-site": "none"})
        self.assertEqual(only_sec_fetch_none.status_code, 403)

        # 跨站 Origin / Referer / Sec-Fetch-Site -> 403
        self.assertEqual(put({"origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(put({"referer": "https://evil.example/page"}).status_code, 403)
        self.assertEqual(
            put({"origin": "http://testserver", "sec-fetch-site": "cross-site"}).status_code, 403
        )
        self.assertEqual(
            put({"origin": "http://testserver", "sec-fetch-site": "same-site"}).status_code, 403
        )
        self.assertEqual(put({"origin": "null"}).status_code, 403)

        # 同源 Origin / Referer / Sec-Fetch-Site same-origin / none -> 通过
        self.assertEqual(put({"origin": "http://testserver"}).status_code, 200)
        self.assertEqual(put({"origin": "http://testserver:80"}).status_code, 200)
        self.assertEqual(put({"referer": "http://testserver/app/settings"}).status_code, 200)
        self.assertEqual(
            put({"origin": "http://testserver", "sec-fetch-site": "same-origin"}).status_code, 200
        )
        self.assertEqual(
            put({"origin": "http://testserver", "sec-fetch-site": "none"}).status_code, 200
        )

        # API key 通道不受 Cookie CSRF 限制（无 Origin 也可写）
        key_put = self.client.put(
            "/api/settings",
            headers={"x-server-token": key},
            json={"preferences": {"adhd_mode": "b"}},
        )
        self.assertEqual(key_put.status_code, 200, key_put.text)
        self.assertEqual(key_put.json()["preferences"]["adhd_mode"], "b")

        # 会话 Cookie 的 GET 不受 CSRF 限制
        get_cross = self.client.get(
            "/api/settings",
            headers={**cookie_header, "origin": "https://evil.example", "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(get_cross.status_code, 200)
        self.assertEqual(self._relay_dbs(), [])

    # 8) 同步 push / pull 鉴权后 503 FEATURE_UNAVAILABLE，零 relay.db、不建租户目录
    def test_sync_push_pull_503_and_zero_relay_db(self) -> None:
        self._set_keys("k1")
        user, key = self.env.create_user(name="同步用户")
        uid = str(user["id"])
        headers = {"x-server-token": key}
        expected = {
            "code": "FEATURE_UNAVAILABLE",
            "feature": "sync",
            "detail": "云端同步尚未完成新协议适配，当前默认关闭",
        }

        pushed = self.client.post(
            "/api/relay/sync/push",
            headers=headers,
            json={"courses": [{"id": "c1", "title": "课程1"}]},
        )
        self.assertEqual(pushed.status_code, 503, pushed.text)
        self.assertEqual(pushed.json(), expected)
        pulled = self.client.get("/api/relay/sync/pull", headers=headers)
        self.assertEqual(pulled.status_code, 503, pulled.text)
        self.assertEqual(pulled.json(), expected)

        # 未认证仍要求先鉴权
        self.assertEqual(
            self.client.post("/api/relay/sync/push", json={"courses": []}).status_code, 401
        )
        self.assertEqual(self.client.get("/api/relay/sync/pull").status_code, 401)

        # 会话 Cookie 同源 POST 也被 503 拦截
        raw, _ = self._verify(key)
        cookie_push = self.client.post(
            "/api/relay/sync/push",
            headers={
                "cookie": f"{USER_SESSION_COOKIE}={raw}",
                "origin": "http://testserver",
            },
            json={"courses": []},
        )
        self.assertEqual(cookie_push.status_code, 503, cookie_push.text)
        self.assertEqual(cookie_push.json(), expected)

        self.assertEqual(self._relay_dbs(), [])
        self.assertFalse(tenant_engine_pool.tenant_dir(uid).exists())
        self.assertFalse((self.env.tmp_dir / "users").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
