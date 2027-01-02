"""批次 0.4 定向验收：可信代理来源/HTTPS、uvicorn 代理头、双镜像部署配置与静态首页生成。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from starlette.requests import Request
from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.admin_auth import client_ip_of, is_https_request, totp_code, ensure_setup_token
from server.auth import auth_rate_limiter
from server.main import app
from server.proxy_trust import client_ip_from_scope, is_https_from_scope

REPO_ROOT = Path(__file__).resolve().parent.parent


def _scope(client=("127.0.0.1", 40000), scheme="http", headers=None):
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "server": ("testserver", 80),
        "client": client,
        "headers": [
            (str(k).lower().encode("latin-1"), str(v).encode("latin-1"))
            for k, v in (headers or {}).items()
        ],
    }


class ProxyTrustUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_trusted = os.environ.get("TRUSTED_PROXIES")
        os.environ.pop("TRUSTED_PROXIES", None)

    def tearDown(self) -> None:
        if self._old_trusted is None:
            os.environ.pop("TRUSTED_PROXIES", None)
        else:
            os.environ["TRUSTED_PROXIES"] = self._old_trusted

    def test_default_ignores_forwarded_headers_even_from_loopback_private_peer(self) -> None:
        scope = _scope(
            client=("127.0.0.1", 40000),
            headers={
                "x-forwarded-for": "203.0.113.9",
                "x-real-ip": "203.0.113.9",
                "x-forwarded-proto": "https",
            },
        )
        self.assertEqual(client_ip_from_scope(scope), "127.0.0.1")
        self.assertFalse(is_https_from_scope(scope))
        req = Request(scope)
        self.assertEqual(client_ip_of(req), "127.0.0.1")
        self.assertFalse(is_https_request(req))

        private_scope = _scope(
            client=("10.0.0.5", 40000),
            headers={"x-forwarded-for": "198.51.100.7", "x-forwarded-proto": "https"},
        )
        self.assertEqual(client_ip_from_scope(private_scope), "10.0.0.5")
        self.assertFalse(is_https_from_scope(private_scope))

    def test_explicit_trusted_proxy_and_chain_resolution(self) -> None:
        with patch.dict(os.environ, {"TRUSTED_PROXIES": "127.0.0.1/32,10.0.0.0/8"}, clear=False):
            scope = _scope(
                client=("127.0.0.1", 40000),
                headers={
                    "x-forwarded-for": "198.51.100.9, 10.0.0.5, 127.0.0.1",
                    "x-forwarded-proto": "https",
                },
            )
            self.assertEqual(client_ip_from_scope(scope), "198.51.100.9")
            self.assertTrue(is_https_from_scope(scope))

            # 直接对端不在可信列表时，即使来源是私网也不采信
            untrusted_peer = _scope(
                client=("192.168.1.50", 40000),
                headers={"x-forwarded-for": "198.51.100.9", "x-forwarded-proto": "https"},
            )
            self.assertEqual(client_ip_from_scope(untrusted_peer), "192.168.1.50")
            self.assertFalse(is_https_from_scope(untrusted_peer))

            # 多个可信代理但全部命中时退回最左条目
            all_trusted = _scope(
                client=("127.0.0.1", 40000),
                headers={"x-forwarded-for": "10.0.0.2, 10.0.0.3", "x-forwarded-proto": "http"},
            )
            self.assertEqual(client_ip_from_scope(all_trusted), "10.0.0.2")
            self.assertFalse(is_https_from_scope(all_trusted))

    def test_uvicorn_proxy_headers_disabled_in_run(self) -> None:
        import uvicorn
        from server import main as server_main

        with patch.object(uvicorn, "run") as run:
            server_main.run()
        self.assertIs(run.call_args.kwargs.get("proxy_headers"), False)


class ProxyTrustIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self._old_trusted = os.environ.get("TRUSTED_PROXIES")
        os.environ.pop("TRUSTED_PROXIES", None)
        auth_rate_limiter.clear()
        self.user, self.key = self.env.create_user(name="代理测试用户")

    def tearDown(self) -> None:
        auth_rate_limiter.clear()
        if self._old_trusted is None:
            os.environ.pop("TRUSTED_PROXIES", None)
        else:
            os.environ["TRUSTED_PROXIES"] = self._old_trusted

    def test_online_node_does_not_receive_http_requests(self) -> None:
        headers = {"x-server-token": self.key}
        with TestClient(app, headers=headers) as client:
            with client.websocket_connect("/ws/relay", headers=headers) as ws:
                self.assertEqual(ws.receive_json()["type"], "registered")
                self.assertEqual(client.get("/api/unknown").status_code, 404)
                # 批次 1 新路由正常返回，不经过节点隧道；旧未迁移路由仍 503
                for path in ("/api/courses", "/api/relay/export", "/api/banks"):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                legacy = client.get("/api/relay/sync/pull")
                self.assertEqual(legacy.status_code, 503)
                self.assertEqual(legacy.json()["code"], "FEATURE_UNAVAILABLE")
                ws.send_json({"type": "ping"})
                self.assertEqual(ws.receive_json()["type"], "pong")
        self.assertFalse(list(self.env.tmp_dir.rglob("relay.db")))

    def test_untrusted_forwarded_proto_ignored_and_trusted_proxy_sets_secure(self) -> None:
        default_client = TestClient(app)
        try:
            r = default_client.post(
                "/auth/verify",
                headers={"x-server-token": self.key, "x-forwarded-proto": "https"},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn("secure", r.headers.get("set-cookie", "").lower())
        finally:
            default_client.close()

        with patch.dict(os.environ, {"TRUSTED_PROXIES": "127.0.0.1/32"}, clear=False):
            trusted = TestClient(app, client=("127.0.0.1", 50000))
            try:
                r = trusted.post(
                    "/auth/verify",
                    headers={"x-server-token": self.key, "x-forwarded-proto": "https"},
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertIn("secure", r.headers.get("set-cookie", "").lower())
            finally:
                trusted.close()

    def test_rate_limits_independent_by_trusted_client_source(self) -> None:
        with patch.dict(os.environ, {"TRUSTED_PROXIES": "127.0.0.1/32"}, clear=False):
            client = TestClient(app, client=("127.0.0.1", 50000))
            try:
                for _ in range(10):
                    r = client.post(
                        "/auth/verify",
                        headers={"x-server-token": "lfk_wrong_key", "x-forwarded-for": "203.0.113.10"},
                    )
                    self.assertEqual(r.status_code, 401, r.text)
                blocked = client.post(
                    "/auth/verify",
                    headers={"x-server-token": "lfk_wrong_key", "x-forwarded-for": "203.0.113.10"},
                )
                self.assertEqual(blocked.status_code, 429)
                other = client.post(
                    "/auth/verify",
                    headers={"x-server-token": "lfk_wrong_key", "x-forwarded-for": "203.0.113.11"},
                )
                self.assertEqual(other.status_code, 401, other.text)
            finally:
                client.close()

        # 未声明可信代理时伪造不同 XFF 仍落在同一来源桶
        auth_rate_limiter.clear()
        untrusted = TestClient(app, client=("198.51.100.50", 50000))
        try:
            for idx in range(10):
                r = untrusted.post(
                    "/auth/verify",
                    headers={"x-server-token": "lfk_wrong_key", "x-forwarded-for": f"203.0.113.{idx + 20}"},
                )
                self.assertEqual(r.status_code, 401, r.text)
            blocked = untrusted.post(
                "/auth/verify",
                headers={"x-server-token": "lfk_wrong_key", "x-forwarded-for": "203.0.113.99"},
            )
            self.assertEqual(blocked.status_code, 429)
        finally:
            untrusted.close()

    def test_admin_login_secure_cookie_with_trusted_https_proxy(self) -> None:
        with patch.dict(os.environ, {"TRUSTED_PROXIES": "127.0.0.1/32"}, clear=False):
            client = TestClient(app, client=("127.0.0.1", 50000))
            try:
                setup = client.post(
                    "/api/admin/setup",
                    json={
                        "setup_token": ensure_setup_token(),
                        "username": "proxyadmin",
                        "password": "AdminPass123!",
                    },
                )
                self.assertEqual(setup.status_code, 200, setup.text)
                data = setup.json()
                verify = client.post(
                    "/api/admin/setup/verify",
                    headers={"x-forwarded-proto": "https"},
                    json={"pending_token": data["pending_token"], "code": totp_code(data["secret"])},
                )
                self.assertEqual(verify.status_code, 200, verify.text)
                self.assertIn("secure", verify.headers.get("set-cookie", "").lower())
            finally:
                client.close()


class DeploymentArtifactTests(unittest.TestCase):
    def _read(self, rel: str) -> str:
        return (REPO_ROOT / rel).read_text(encoding="utf-8")

    def test_dual_image_artifacts_and_nginx_contract(self) -> None:
        server_dockerfile = self._read("Dockerfile")
        self.assertNotIn("frontend-builder", server_dockerfile)
        self.assertIn("python -m server.main", server_dockerfile)

        web_dockerfile = self._read("frontend/Dockerfile")
        self.assertIn("nginx", web_dockerfile.lower())
        self.assertIn("build:web", web_dockerfile)
        self.assertIn("40-render-homepage.sh", web_dockerfile)

        nginx = self._read("frontend/nginx.conf")
        proxy_headers = self._read("frontend/docker/proxy-headers.conf")
        self.assertIn("proxy_buffering off;", proxy_headers)
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", proxy_headers)
        for needle in (
            "resolver 127.0.0.11",
            "set $lf_backend",
            "proxy_pass http://$lf_backend$request_uri;",
            "include /etc/nginx/snippets/proxy-headers.conf;",
            "client_max_body_size 128m;",
            "Service-Worker-Allowed \"/app/\"",
            "no-cache, no-store, must-revalidate",
            "proxy_set_header Upgrade $http_upgrade;",
            "proxy_read_timeout 120s;",
            "error_page 502 504 = @backend_unavailable;",
            "return 308 /app/$is_args$args;",
        ):
            self.assertIn(needle, nginx)
        self.assertIn("location ^~ /app/assets/", nginx)
        self.assertIn("=404", nginx)
        self.assertIn("text/html", nginx)

        compose = self._read("server/docker-compose.yml")
        for needle in (
            "learnflow-web:",
            "learnflow-server:",
            "frontend/Dockerfile",
            "TRUSTED_PROXIES=${TRUSTED_PROXIES:-172.28.0.10/32}",
            "learnflow-data:/app/data",
            "SITE_ICP_NUMBER",
            "SITE_SHOW_APP_ENTRY",
        ):
            self.assertIn(needle, compose)
        self.assertNotIn("watchtower:", compose)
        self.assertNotIn("/var/run/docker.sock", compose)
        # Server 不再对外暴露端口，只有 Web 映射宿主端口
        server_block = compose.split("learnflow-server:", 1)[1].split("networks:", 1)[0]
        self.assertNotIn("ports:", server_block)

        sw = self._read("frontend/public/sw.js")
        self.assertIn('CACHE_PREFIX = "learnflow-web-"', sw)
        self.assertIn("name.startsWith(CACHE_PREFIX) && name !== CACHE_NAME", sw)
        self.assertIn("__LF_WEB_BUILD__", sw)
        for prefix in ('"/api/"', '"/auth/"', '"/admin/"', '"/ws/"'):
            self.assertIn(prefix, sw)

    @unittest.skipUnless(shutil.which("sh"), "需要 POSIX sh 运行启动脚本测试")
    def test_static_homepage_generator_escapes_validates_and_hides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            conf_dir = tmp_path / "conf.d"
            snippet_dir = tmp_path / "snippets"
            conf_dir.mkdir()
            snippet_dir.mkdir()
            output = tmp_path / "index.html"
            env = {
                **os.environ,
                "LF_HOME_TEMPLATE": str(REPO_ROOT / "frontend/docker/home.template.html"),
                "LF_HOME_OUTPUT": str(output),
                "LF_NGINX_CONF_DIR": str(conf_dir),
                "LF_NGINX_SNIPPET_DIR": str(snippet_dir),
                "SITE_ICP_NUMBER": "京ICP备12345678号-1",
                "SITE_ICP_URL": "https://beian.miit.gov.cn/",
                "SITE_POLICE_NUMBER": "<script>x</script>",
                "SITE_POLICE_URL": "javascript:alert(1)",
                "SITE_SHOW_APP_ENTRY": "1",
            }
            subprocess.run(["sh", str(REPO_ROOT / "frontend/docker/entrypoint.sh")], env=env, check=True)
            html = output.read_text(encoding="utf-8")
            self.assertIn("京ICP备12345678号-1", html)
            self.assertIn('href="https://beian.miit.gov.cn/"', html)
            self.assertIn("&lt;script&gt;x&lt;/script&gt;", html)
            self.assertNotIn("<script>x</script>", html)
            self.assertNotIn("javascript:alert", html)
            self.assertIn('class="app-entry" href="/app/"', html)
            self.assertIn('<span class="sep">·</span>', html)
            trust_conf = (conf_dir / "00-lf-proxy-trust.conf").read_text(encoding="utf-8")
            self.assertIn("default 0;", trust_conf)
            self.assertNotIn("set_real_ip_from", (snippet_dir / "lf-realip.conf").read_text(encoding="utf-8"))

            env.update({
                "SITE_ICP_NUMBER": "",
                "SITE_POLICE_NUMBER": "",
                "SITE_SHOW_APP_ENTRY": "0",
                "TRUSTED_HOST_PROXIES": "172.17.0.1/32,10.0.0.0/8",
            })
            subprocess.run(["sh", str(REPO_ROOT / "frontend/docker/entrypoint.sh")], env=env, check=True)
            html = output.read_text(encoding="utf-8")
            self.assertNotIn('<footer class="filing">', html)
            self.assertNotIn('class="app-entry"', html)
            realip = (snippet_dir / "lf-realip.conf").read_text(encoding="utf-8")
            self.assertIn("set_real_ip_from 172.17.0.1/32;", realip)
            self.assertIn("real_ip_header X-Forwarded-For;", realip)
            trust_conf = (conf_dir / "00-lf-proxy-trust.conf").read_text(encoding="utf-8")
            self.assertIn("172.17.0.1/32 1;", trust_conf)


if __name__ == "__main__":
    unittest.main()
