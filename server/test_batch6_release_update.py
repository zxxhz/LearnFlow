# -*- coding: utf-8 -*-
"""批次 6 定向验收：独立版本源/清单/工作流、只读检查更新、禁用 Watchtower、模拟部署执行器。

不实际运行 Docker、不访问网络、不提交或打 tag；部署执行器通过本地模拟 HTTP 与模拟 runner 验证。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import learnflow_release as lr  # noqa: E402
from deploy_components import DeployError, build_plan, deploy_plan, probe_current_state  # noqa: E402

from starlette.testclient import TestClient

from learnflow_core.capabilities import API_VERSION
from server import api_system
from server._test_support import IsolatedEnv
from server.main import app


class StaticReleaseArtifactTests(unittest.TestCase):
    def _read(self, rel: str) -> str:
        return (REPO_ROOT / rel).read_text(encoding="utf-8")

    def test_independent_version_sources_and_desktop_sync_decoupled(self) -> None:
        server_version = lr.read_version("server")
        self.assertTrue(lr.read_version("web"))
        self.assertEqual(lr.read_api_compat("server")["api_version"], API_VERSION)
        self.assertEqual(lr.read_api_compat("web")["api_version"], API_VERSION)
        config = self._read("server/config.py")
        self.assertIn(f'SERVER_VERSION: str = "{server_version}"', config)

        import importlib.util

        spec = importlib.util.spec_from_file_location("sync_versions_b6", REPO_ROOT / "backend/scripts/sync_versions.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        paths = [str(path).replace("\\", "/") for path, *_ in mod.targets("9.9.9")]
        self.assertFalse(any(p.endswith("server/config.py") for p in paths))
        self.assertFalse(any("/server/" in p or "/web/" in p for p in paths))
        self.assertTrue(any(p.endswith("backend/app/core/config.py") for p in paths))
        # 组件版本同步脚本覆盖 server/web 独立版本源
        cspec = importlib.util.spec_from_file_location(
            "sync_component_versions_b6", REPO_ROOT / "scripts/sync_component_versions.py"
        )
        cmod = importlib.util.module_from_spec(cspec)
        assert cspec and cspec.loader
        cspec.loader.exec_module(cmod)
        self.assertEqual({p.name for p, *_ in cmod.targets("server", "9.9.9")}, {"VERSION", "config.py"})
        self.assertEqual([p.name for p, *_ in cmod.targets("web", "9.9.9")], ["VERSION"])

    def test_component_manifests_structure_and_placeholder_state(self) -> None:
        for rel, comp in (
            ("server-updates/version.json", "server"),
            ("web-updates/version.json", "web"),
            ("updates/version.json", None),
        ):
            data = json.loads(self._read(rel))
            lr.validate_manifest(data, require_published=False)
            if comp:
                self.assertEqual(data["component"], comp)
                self.assertEqual(data["tag"], f"{comp}-v{data['version']}")
                self.assertEqual(data["image"], lr.IMAGES[comp])
                self.assertRegex(data["digest"], r"^sha256:[0-9a-f]{64}$")
                self.assertEqual(data["image_ref"], f"{data['image']}@{data['digest']}")
                self.assertIn("order", data)
                self.assertTrue(data["notes"])
            else:
                self.assertEqual(data["format"], lr.RELEASE_FORMAT)
                self.assertEqual(set(data["order"]), set(data["components"]))
            if data["published"]:
                build_plan([REPO_ROOT / rel])
            else:
                with self.assertRaises(DeployError):
                    build_plan([REPO_ROOT / rel])

    def test_workflow_independent_tags_joint_dispatch_and_digest_manifest_publish(self) -> None:
        wf = self._read(".github/workflows/docker-build.yml")
        for needle in (
            "server-v*",
            "web-v*",
            "workflow_dispatch",
            "components:",
            "both",
            "docker/build-push-action@v5",
            "file: ./Dockerfile",
            "file: ./frontend/Dockerfile",
            "SERVER_IMAGE",
            "WEB_IMAGE",
            "steps.build.outputs.digest",
            "server-updates/version.json",
            "web-updates/version.json",
            "updates/version.json",
            "release_manifest.py publish",
            "--existing-root ..",
            "--order server,web",
            "ref: main",
            "cd built-source",
            "release_manifest.py guard --current ..",
            "--latest=false",
        ):
            self.assertIn(needle, wf)
        # 桌面 v* 不再触发 Server/Web 镜像工作流
        self.assertNotIn("      - 'v*'", wf)
        self.assertNotIn('      - "v*"', wf)
        # 清单必须在镜像构建成功之后发布（publish job 依赖 build jobs 且失败不执行）
        self.assertIn("needs: [prepare, build-server, build-web]", wf)
        self.assertIn("needs.build-server.result == 'success'", wf)

    def test_old_watchtower_entry_disabled_and_frontend_readonly(self) -> None:
        compose = self._read("server/docker-compose.yml")
        for forbidden in (
            "WATCHTOWER_URL",
            "WATCHTOWER_TOKEN",
            "com.centurylinklabs.watchtower.enable",
            "WATCHTOWER_HTTP_API_UPDATE",
            "WATCHTOWER_HTTP_API_TOKEN",
            "watchtower:",
            "/var/run/docker.sock",
        ):
            self.assertNotIn(forbidden, compose)
        for required in (
            "LEARNFLOW_WEB_IMAGE",
            "LEARNFLOW_SERVER_IMAGE",
        ):
            self.assertIn(required, compose)
        server_block = compose.split("learnflow-server:", 1)[1].split("networks:", 1)[0]
        self.assertNotIn("ports:", server_block)

        api_system_src = self._read("server/api_system.py")
        self.assertNotIn("releases/latest", api_system_src)
        self.assertNotIn("_fetch_github_latest_release", api_system_src)
        self.assertIn("update_driver", api_system_src)

        card = self._read("frontend/src/features/settings/ServerUpdateCard.tsx")
        api_ts = self._read("frontend/src/lib/api.ts")
        admin_js = self._read("server/admin_ui/assets/app.js")
        self.assertNotIn("triggerServerUpdate", card)
        self.assertNotIn("triggerServerUpdate", api_ts)
        self.assertNotIn("立即在线更新服务端", card)
        self.assertNotIn('api("/system/update"', admin_js)
        self.assertNotIn("触发在线更新", admin_js)

    def test_web_build_version_artifact_and_deploy_script_contract(self) -> None:
        vite = self._read("frontend/vite.config.ts")
        self.assertIn("../web/VERSION", vite)
        self.assertIn("version.json", vite)
        self.assertIn("requires_server_api", vite)
        dockerfile = self._read("frontend/Dockerfile")
        self.assertIn("COPY web /app/web", dockerfile)
        script = self._read("scripts/deploy_components.py")
        for needle in (
            "--no-deps",
            "--force-recreate",
            "--wait",
            "check_compat",
            "verify_component",
            "LEARNFLOW_WEB_IMAGE",
            "LEARNFLOW_SERVER_IMAGE",
        ):
            self.assertIn(needle, script)


class _StateServer:
    """本地模拟 Web/Server 健康与版本端点。"""

    def __init__(self, state: dict):
        self.state = state
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: A003
                pass

            def _send(self, status_code: int, payload):
                body = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                st = outer.state
                path = self.path.split("?", 1)[0]
                server = st.get("server") or {}
                web = st.get("web") or {}
                if path == "/health":
                    self._send(200, {"status": "ok", "component": "server", **server})
                elif path == "/api/relay/system/version":
                    self._send(
                        200,
                        {
                            "current_version": server.get("version", ""),
                            "current_api_version": server.get("api_version", ""),
                            "supported_api": server.get("supported_api"),
                            "components": {
                                "server": {
                                    "current_version": server.get("version", ""),
                                    "api_version": server.get("api_version", ""),
                                    "supported_api": server.get("supported_api"),
                                }
                            },
                        },
                    )
                elif path == "/":
                    self._send(200, "ok")
                elif path == "/app/version.json":
                    self._send(
                        200,
                        {
                            "component": "web",
                            "version": web.get("version", ""),
                            "api_version": web.get("api_version", ""),
                            "requires_server_api": web.get("requires_server_api"),
                        },
                    )
                else:
                    self._send(404, {"detail": "not found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeRunner:
    """模拟 docker compose：记录命令；up 成功时更新模拟运行状态。"""

    def __init__(self, state: dict, targets: dict[str, str], fail_up: set[str] | None = None):
        self.state = state
        self.targets = targets  # image_ref -> version
        self.fail_up = fail_up or set()
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv: list[str], env: dict) -> SimpleNamespace:
        self.calls.append((list(argv), dict(env)))
        if "exec" in argv:
            assert "learnflow-server" in argv and argv[-1].endswith("/health")
            assert not self.up_commands()[-1][-1].endswith("web")
            return SimpleNamespace(returncode=0, stdout=json.dumps({"status": "ok", **self.state["server"]}))
        if "up" in argv:
            service = argv[-1]
            if service in self.fail_up:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            comp = "server" if service == "learnflow-server" else "web"
            image = env.get("LEARNFLOW_SERVER_IMAGE" if comp == "server" else "LEARNFLOW_WEB_IMAGE", "")
            version = self.targets.get(image)
            if version and comp in self.state:
                self.state[comp]["version"] = version
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def services(self, verb: str | None = None) -> list[str]:
        result = []
        for argv, _ in self.calls:
            if verb and verb not in argv:
                continue
            if "pull" in argv or "up" in argv:
                result.append(argv[-1])
        return result

    def up_commands(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls if "up" in argv]


class DeployExecutorSimulationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.digest_server = "sha256:" + "a" * 64
        self.digest_server2 = "sha256:" + "b" * 64
        self.digest_web = "sha256:" + "c" * 64
        self.digest_web2 = "sha256:" + "d" * 64
        self.state = {
            "server": {
                "version": "1.0.0",
                "api_version": "1.0",
                "supported_api": {"min": "1.0", "max": "1.0"},
            },
            "web": {
                "version": "1.0.0",
                "api_version": "1.0",
                "requires_server_api": {"min": "1.0", "max": "1.0"},
            },
        }
        self.http = _StateServer(self.state)
        self.addCleanup(self.http.close)

    def _manifest(self, component: str, version: str, digest: str, *, api_version: str = "1.0", range_obj=None):
        root = REPO_ROOT
        if component == "server":
            payload = lr.make_component_manifest(
                "server", version, digest, notes="test notes", order=["server"], root=root, published=True
            )
            payload["api_version"] = api_version
            payload["supported_api"] = range_obj or {"min": api_version, "max": api_version}
            payload["compatibility"] = {"web_api": payload["supported_api"]}
        else:
            payload = lr.make_component_manifest(
                "web", version, digest, notes="test notes", order=["web"], root=root, published=True
            )
            payload["api_version"] = api_version
            payload["requires_server_api"] = range_obj or {"min": api_version, "max": api_version}
            payload["compatibility"] = {"server_api": payload["requires_server_api"]}
        lr.validate_component_manifest(payload, require_published=True)
        return payload

    def test_probe_current_state(self) -> None:
        state = probe_current_state(self.http.base_url)
        self.assertEqual(state["server"]["version"], "1.0.0")
        self.assertEqual(state["server"]["api_version"], "1.0")
        self.assertEqual(state["web"]["version"], "1.0.0")
        self.assertEqual(state["web"]["requires_server_api"]["min"], "1.0")

    def test_single_web_update_uses_no_deps_and_never_restarts_server(self) -> None:
        web = self._manifest("web", "1.0.1", self.digest_web2)
        plan = lr.normalize_manifest(web, require_published=True)
        runner = FakeRunner(self.state, {f"{lr.IMAGES['web']}@{self.digest_web2}": "1.0.1"})
        report = deploy_plan(
            plan,
            mode="update",
            runner=runner,
            base_url=self.http.base_url,
            timeout=0.5,
            interval=0.01,
            sleep=lambda _: None,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["order"], ["web"])
        self.assertEqual(self.state["server"]["version"], "1.0.0")
        self.assertEqual(self.state["web"]["version"], "1.0.1")
        self.assertEqual(runner.services(), ["learnflow-web", "learnflow-web"])
        for argv in runner.up_commands():
            self.assertIn("--no-deps", argv)
            self.assertEqual(argv[-1], "learnflow-web")
            self.assertNotIn("learnflow-server", argv)
        for _, env in runner.calls:
            self.assertEqual(env["LEARNFLOW_WEB_IMAGE"], f"{lr.IMAGES['web']}@{self.digest_web2}")
            self.assertNotIn("LEARNFLOW_SERVER_IMAGE", env)

    def test_joint_ordered_update_server_then_web(self) -> None:
        server = self._manifest("server", "1.0.1", self.digest_server2)
        web = self._manifest("web", "1.0.1", self.digest_web2)
        server["order"] = ["server", "web"]
        web["order"] = ["server", "web"]
        release = lr.make_release_manifest(
            {"server": server, "web": web}, order=["server", "web"], notes="joint", published=True
        )
        plan = lr.normalize_manifest(release, require_published=True)
        runner = FakeRunner(
            self.state,
            {
                f"{lr.IMAGES['server']}@{self.digest_server2}": "1.0.1",
                f"{lr.IMAGES['web']}@{self.digest_web2}": "1.0.1",
            },
        )
        report = deploy_plan(
            plan,
            mode="update",
            runner=runner,
            base_url=self.http.base_url,
            timeout=0.5,
            interval=0.01,
            sleep=lambda _: None,
        )
        self.assertTrue(report["ok"])
        up_services = [argv[-1] for argv in runner.up_commands()]
        self.assertEqual(up_services, ["learnflow-server", "learnflow-web"])
        for argv in runner.up_commands():
            self.assertIn("--no-deps", argv)
        self.assertEqual(self.state["server"]["version"], "1.0.1")
        self.assertEqual(self.state["web"]["version"], "1.0.1")
        self.assertEqual([s["component"] for s in report["steps"]], ["server", "web"])

    def test_step_failure_stops_before_next_component(self) -> None:
        server = self._manifest("server", "1.0.1", self.digest_server2)
        web = self._manifest("web", "1.0.1", self.digest_web2)
        release = lr.make_release_manifest(
            {"server": server, "web": web}, order=["server", "web"], notes="fail-fast", published=True
        )
        plan = lr.normalize_manifest(release, require_published=True)
        # server 启动后版本未达到目标 -> 第一步校验失败，不应执行 web 步骤
        runner = FakeRunner(
            self.state,
            {f"{lr.IMAGES['web']}@{self.digest_web2}": "1.0.1"},
        )
        with self.assertRaises(DeployError) as ctx:
            deploy_plan(
                plan,
                mode="update",
                runner=runner,
                base_url=self.http.base_url,
                timeout=0.15,
                interval=0.01,
                sleep=lambda _: None,
            )
        self.assertIn("server", str(ctx.exception))
        self.assertEqual(runner.services(), ["learnflow-server", "learnflow-server"])
        self.assertNotIn("learnflow-web", runner.services())

    def test_compatibility_check_blocks_incompatible_single_and_wrong_order_before_docker(self) -> None:
        # 新 Web 需要 Server API 1.1，但当前 Server 仅支持 1.0
        web_bad = self._manifest("web", "1.1.0", self.digest_web2, api_version="1.1", range_obj={"min": "1.1", "max": "1.1"})
        plan = lr.normalize_manifest(web_bad, require_published=True)
        runner = FakeRunner(self.state, {})
        with self.assertRaises(DeployError) as ctx:
            deploy_plan(
                plan,
                mode="update",
                runner=runner,
                base_url=self.http.base_url,
                timeout=0.2,
                interval=0.01,
                sleep=lambda _: None,
            )
        self.assertIn("兼容", str(ctx.exception))
        self.assertEqual(runner.calls, [])

        # 联动发布先 Server 后 Web，但新 Server 只支持 1.1、旧 Web 仍需要 1.0 -> 中间态不兼容
        server_new = self._manifest("server", "1.1.0", self.digest_server2, api_version="1.1", range_obj={"min": "1.1", "max": "1.1"})
        web_new = self._manifest("web", "1.1.0", self.digest_web2, api_version="1.1", range_obj={"min": "1.1", "max": "1.1"})
        release = lr.make_release_manifest(
            {"server": server_new, "web": web_new}, order=["server", "web"], notes="bad order", published=True
        )
        plan2 = lr.normalize_manifest(release, require_published=True)
        runner2 = FakeRunner(self.state, {})
        with self.assertRaises(DeployError) as ctx2:
            deploy_plan(
                plan2,
                mode="update",
                runner=runner2,
                base_url=self.http.base_url,
                timeout=0.2,
                interval=0.01,
                sleep=lambda _: None,
            )
        self.assertIn("中间态", str(ctx2.exception))
        self.assertEqual(runner2.calls, [])

    def test_fresh_install_runs_server_then_web_without_current_state(self) -> None:
        server = self._manifest("server", "1.0.0", self.digest_server)
        web = self._manifest("web", "1.0.0", self.digest_web)
        release = lr.make_release_manifest(
            {"server": server, "web": web}, order=["server", "web"], notes="install", published=True
        )
        plan = lr.normalize_manifest(release, require_published=True)
        empty_state = {
            "server": {"version": "0.0.0", "api_version": "1.0", "supported_api": {"min": "1.0", "max": "1.0"}},
            "web": {"version": "0.0.0", "api_version": "1.0", "requires_server_api": {"min": "1.0", "max": "1.0"}},
        }
        # 安装前探测端点应为空状态版本；通过 current_state={} 跳过探测
        runner = FakeRunner(
            empty_state,
            {
                f"{lr.IMAGES['server']}@{self.digest_server}": "1.0.0",
                f"{lr.IMAGES['web']}@{self.digest_web}": "1.0.0",
            },
        )
        self.state["server"] = empty_state["server"]
        self.state["web"] = empty_state["web"]
        report = deploy_plan(
            plan,
            mode="install",
            runner=runner,
            base_url=self.http.base_url,
            timeout=0.5,
            interval=0.01,
            sleep=lambda _: None,
        )
        self.assertTrue(report["ok"])
        self.assertEqual([argv[-1] for argv in runner.up_commands()], ["learnflow-server", "learnflow-web"])
        self.assertTrue(any("exec" in argv for argv, _ in runner.calls))
        # install 需要同时包含 server 与 web
        with self.assertRaises(DeployError):
            deploy_plan(
                lr.normalize_manifest(server, require_published=True),
                mode="install",
                runner=FakeRunner(self.state, {}),
                base_url=self.http.base_url,
                timeout=0.1,
                interval=0.01,
                sleep=lambda _: None,
            )

    def test_publish_manifests_writes_pinned_digest_and_preserves_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("server/VERSION", "web/VERSION", "server/api-compat.json", "web/api-compat.json"):
                src = REPO_ROOT / rel
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(src.read_bytes())
            result = lr.publish_manifests(
                server_digest=self.digest_server,
                web_digest=self.digest_web,
                notes="独立发布说明",
                order=["server", "web"],
                source_commit="abc123",
                workflow_run="https://example/run/1",
                root=root,
            )
            self.assertEqual(result["order"], ["server", "web"])
            server_manifest = json.loads((root / "server-updates/version.json").read_text(encoding="utf-8"))
            web_manifest = json.loads((root / "web-updates/version.json").read_text(encoding="utf-8"))
            release = json.loads((root / "updates/version.json").read_text(encoding="utf-8"))
            self.assertTrue(server_manifest["published"])
            self.assertEqual(server_manifest["image_ref"], f"ghcr.io/zxxhz/learnflow-server@{self.digest_server}")
            self.assertEqual(server_manifest["order"], ["server", "web"])
            self.assertEqual(web_manifest["order"], ["server", "web"])
            self.assertEqual(release["format"], lr.RELEASE_FORMAT)
            lr.validate_manifest(release, require_published=True)
            lr.guard_publish(server_manifest, server_manifest)
            for candidate in (
                self._manifest("server", "0.9.9", self.digest_server),
                self._manifest("server", server_manifest["version"], self.digest_server2),
            ):
                with self.assertRaises(lr.ManifestError):
                    lr.guard_publish(server_manifest, candidate)
            # 占位 digest 发布必须拒绝
            with self.assertRaises(lr.ManifestError):
                lr.publish_manifests(
                    server_digest=lr.PLACEHOLDER_DIGEST,
                    notes="bad",
                    root=root,
                )


class UpdateCheckApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        api_system.clear_version_cache()

    def tearDown(self) -> None:
        api_system.clear_version_cache()

    def test_version_endpoint_reads_component_manifests_and_is_readonly(self) -> None:
        server_manifest = {
            "schema": 1,
            "format": lr.COMPONENT_FORMAT,
            "component": "server",
            "version": "1.0.1",
            "tag": "server-v1.0.1",
            "image": lr.IMAGES["server"],
            "digest": "sha256:" + "a" * 64,
            "image_ref": f"{lr.IMAGES['server']}@sha256:{'a' * 64}",
            "api_version": "1.0",
            "supported_api": {"min": "1.0", "max": "1.0"},
            "order": ["server", "web"],
            "notes": "Server 1.0.1 修复说明",
            "published_at": "2027-01-01T00:00:00Z",
            "published": True,
        }
        web_manifest = {
            "schema": 1,
            "format": lr.COMPONENT_FORMAT,
            "component": "web",
            "version": "1.0.2",
            "tag": "web-v1.0.2",
            "image": lr.IMAGES["web"],
            "digest": "sha256:" + "b" * 64,
            "image_ref": f"{lr.IMAGES['web']}@sha256:{'b' * 64}",
            "api_version": "1.0",
            "requires_server_api": {"min": "1.0", "max": "1.0"},
            "order": ["server", "web"],
            "notes": "Web 1.0.2 更新说明",
            "published_at": "2027-01-01T00:00:00Z",
            "published": True,
        }

        def fake_fetch(url: str) -> dict:
            if url.endswith("/server-updates/version.json"):
                return server_manifest
            if url.endswith("/web-updates/version.json"):
                return web_manifest
            return {"error": "unexpected url"}

        with patch.object(api_system.settings, "server_version", "1.0.0"), patch.object(api_system, "_fetch_json", side_effect=fake_fetch):
            client = TestClient(app)
            try:
                r = client.get("/api/relay/system/version")
                self.assertEqual(r.status_code, 200, r.text)
                data = r.json()
                self.assertEqual(data["current_version"], api_system.settings.server_version)
                self.assertEqual(data["latest_version"], "1.0.1")
                self.assertTrue(data["has_update"])
                self.assertEqual(data["release_notes"], "Server 1.0.1 修复说明")
                self.assertEqual(data["update_driver"], "disabled")
                self.assertFalse(data["can_auto_update"])
                self.assertEqual(data["update_order"], ["server", "web"])
                self.assertIn("deploy_components.py", data["update_instructions"])
                self.assertEqual(data["components"]["web"]["latest_version"], "1.0.2")
                self.assertEqual(data["components"]["web"]["release_notes"], "Web 1.0.2 更新说明")
                self.assertRegex(data["components"]["server"]["digest"], r"^sha256:[0-9a-f]{64}$")

                health = client.get("/health").json()
                self.assertEqual(health["component"], "server")
                self.assertEqual(health["version"], "1.0.0")
                self.assertEqual(health["api_version"], API_VERSION)

                # 普通用户不能调用旧更新入口；即使管理员调用也只返回 disabled，不触发任何更新
                _, key = self.env.create_user(name="系统检查用户")
                headers = {"x-server-token": key}
                self.assertEqual(client.post("/api/relay/system/update", headers=headers).status_code in (401, 403), True)
                import asyncio

                result = asyncio.run(api_system.perform_system_update())
                self.assertEqual(result.status, "disabled")
                self.assertEqual(result.driver, "disabled")
            finally:
                client.close()

    def test_version_endpoint_handles_manifest_errors_without_github_release_api(self) -> None:
        with patch.object(api_system, "_fetch_json", return_value={"error": "offline"}):
            client = TestClient(app)
            try:
                r = client.get("/api/relay/system/version")
                self.assertEqual(r.status_code, 200, r.text)
                data = r.json()
                self.assertEqual(data["current_version"], api_system.settings.server_version)
                self.assertFalse(data["has_update"])
                self.assertEqual(data["check_error"], "offline")
                self.assertEqual(data["update_driver"], "disabled")
                self.assertFalse(data["can_auto_update"])
            finally:
                client.close()

    def test_single_component_publish_merges_other_from_existing_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            built_source = Path(tmp) / "built-source"
            main_root = Path(tmp) / "main"
            for comp, ver in (("server", "1.0.0"), ("web", "1.0.1")):
                (built_source / comp).mkdir(parents=True, exist_ok=True)
                (built_source / comp / "VERSION").write_text(ver, encoding="utf-8")
                compat = (
                    {"api_version": "1.0", "supported_api": {"min": "1.0", "max": "1.0"}}
                    if comp == "server"
                    else {"api_version": "1.0", "requires_server_api": {"min": "1.0", "max": "1.0"}}
                )
                (built_source / comp / "api-compat.json").write_text(
                    json.dumps(compat, ensure_ascii=False), encoding="utf-8"
                )
            # built_source 中的 server 清单仍是未发布占位
            (built_source / "server-updates").mkdir(parents=True, exist_ok=True)
            placeholder_server = lr.make_component_manifest(
                "server",
                "1.0.0",
                lr.PLACEHOLDER_DIGEST,
                notes="placeholder",
                order=["server"],
                root=built_source,
                published=False,
            )
            (built_source / "server-updates/version.json").write_text(
                json.dumps(placeholder_server, ensure_ascii=False), encoding="utf-8"
            )
            # main_root 中已发布 server-v1.0.0
            (main_root / "server-updates").mkdir(parents=True, exist_ok=True)
            published_server = lr.make_component_manifest(
                "server",
                "1.0.0",
                "sha256:" + "a" * 64,
                notes="Server 1.0.0 published",
                order=["server"],
                root=built_source,
                published=True,
            )
            (main_root / "server-updates/version.json").write_text(
                json.dumps(published_server, ensure_ascii=False), encoding="utf-8"
            )

            result = lr.publish_manifests(
                web_digest="sha256:" + "b" * 64,
                notes="Web 1.0.1 release",
                root=built_source,
                existing_root=main_root,
            )
            rel = result["release"]
            self.assertEqual(set(rel["components"]), {"server", "web"})
            self.assertEqual(rel["components"]["server"]["version"], "1.0.0")
            self.assertEqual(rel["components"]["server"]["digest"], "sha256:" + "a" * 64)
            self.assertTrue(rel["components"]["server"]["published"])
            self.assertEqual(rel["components"]["web"]["version"], "1.0.1")
            self.assertEqual(rel["components"]["web"]["digest"], "sha256:" + "b" * 64)
            self.assertTrue(rel["components"]["web"]["published"])
            self.assertEqual(rel["order"], ["web", "server"])


if __name__ == "__main__":
    unittest.main()
