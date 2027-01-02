# -*- coding: utf-8 -*-
"""LearnFlow Server / Web 按发布清单部署执行器（部署侧执行，不依赖应用内一键更新）。

特性：
- 全新安装：按清单部署 Server + Web（固定镜像 digest）。
- 单组件更新：只对目标组件执行 `docker compose ... --no-deps ... <service>`，
  例如仅更新 Web 不会重启 Server。
- 按序联动更新：按清单 order 逐个组件执行，每步校验健康与目标版本，失败即停。
- 兼容性预检：比较当前运行 Server API 与目标 Web 所需 API；不兼容时在执行任何
  容器操作前中止。
- 支持 --dry-run 仅打印计划与命令；测试可注入模拟 runner/http_get（不实际运行 Docker）。

用法：
  python scripts/deploy_components.py install --manifest updates/version.json
  python scripts/deploy_components.py update --manifest server-updates/version.json
  python scripts/deploy_components.py update --manifest updates/version.json --component web
  python scripts/deploy_components.py rollback --manifest <上一版本清单>
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from learnflow_release import (  # noqa: E402
    COMPONENTS,
    SERVICE_NAMES,
    ManifestError,
    check_compat,
    load_manifest,
    merge_manifests,
    validate_digest,
)

DEFAULT_COMPOSE_FILE = "server/docker-compose.yml"
DEFAULT_PROJECT_NAME = "learnflow"
DEFAULT_BASE_URL = "http://127.0.0.1:8421"


class DeployError(RuntimeError):
    """部署、兼容性检查或健康/版本校验失败。"""


Runner = Callable[[list[str], Dict[str, str]], Any]
HttpGet = Callable[[str, float], tuple[int, str]]


def default_runner(argv: list[str], env: Dict[str, str]) -> Any:
    return subprocess.run(
        argv,
        env=env,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )


def default_http_get(url: str, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "LearnFlow-Deploy", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            body = resp.read().decode("utf-8", errors="replace")
            return status_code, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(exc.code), body


def _get_json(http_get: HttpGet, url: str, timeout: float) -> tuple[int, Optional[dict]]:
    try:
        status_code, body = http_get(url, timeout)
    except Exception as exc:
        return 0, {"_error": str(exc)}
    try:
        data = json.loads(body)
    except Exception:
        return status_code, None
    return status_code, data if isinstance(data, dict) else None


def probe_current_state(
    base_url: str,
    http_get: HttpGet = default_http_get,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """读取当前运行中的 Server / Web 版本与 API 契约（只读探测）。"""
    base = base_url.rstrip("/")
    state: Dict[str, Any] = {}
    status_code, version_data = _get_json(http_get, f"{base}/health", timeout)
    if status_code == 200 and version_data and version_data.get("status") == "ok":
        server_comp = (version_data.get("components") or {}).get("server") or {}
        version = str(version_data.get("version") or server_comp.get("current_version") or "").strip()
        api_version = str(
            version_data.get("current_api_version")
            or version_data.get("api_version")
            or server_comp.get("api_version")
            or ""
        ).strip()
        supported = version_data.get("supported_api") or server_comp.get("supported_api")
        if version:
            server_state: Dict[str, Any] = {"version": version, "api_version": api_version}
            if isinstance(supported, dict):
                server_state["supported_api"] = supported
            elif api_version:
                server_state["supported_api"] = {"min": api_version, "max": api_version}
            state["server"] = server_state
    status_code, web_data = _get_json(http_get, f"{base}/app/version.json", timeout)
    if status_code == 200 and web_data and web_data.get("component", "web") == "web" and web_data.get("version"):
        requires = web_data.get("requires_server_api") or (web_data.get("compatibility") or {}).get("server_api")
        web_state: Dict[str, Any] = {
            "version": str(web_data.get("version")),
            "api_version": str(web_data.get("api_version") or ""),
        }
        if isinstance(requires, dict):
            web_state["requires_server_api"] = requires
        elif web_state["api_version"]:
            web_state["requires_server_api"] = {"min": web_state["api_version"], "max": web_state["api_version"]}
        state["web"] = web_state
    return state


def _parse_component_filter(raw: Optional[Iterable[str]]) -> list[str]:
    selected: list[str] = []
    for item in raw or []:
        for part in str(item).split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name == "both":
                for c in COMPONENTS:
                    if c not in selected:
                        selected.append(c)
                continue
            if name not in COMPONENTS:
                raise DeployError(f"未知组件：{name!r}（可选 server / web / both）")
            if name not in selected:
                selected.append(name)
    return selected


def build_plan(
    manifest_paths: Iterable[str | Path],
    *,
    components: Optional[Iterable[str]] = None,
    allow_unpublished: bool = False,
) -> Dict[str, Any]:
    paths = [Path(p) for p in manifest_paths]
    if not paths:
        raise DeployError("至少需要一个 --manifest 清单路径")
    loaded = []
    for path in paths:
        try:
            loaded.append(load_manifest(path, require_published=not allow_unpublished))
        except ManifestError as exc:
            raise DeployError(str(exc)) from exc
    try:
        plan = merge_manifests(loaded)
    except ManifestError as exc:
        raise DeployError(str(exc)) from exc
    for name, comp in plan["components"].items():
        digest = str(comp.get("digest") or "")
        try:
            validate_digest(digest, allow_placeholder=False)
        except ManifestError as exc:
            raise DeployError(f"{name} 清单不可部署：{exc}") from exc
        image_ref = str(comp.get("image_ref") or "")
        expected_ref = f"{comp.get('image')}@{digest}"
        if image_ref != expected_ref:
            raise DeployError(f"{name} 清单 image_ref 必须固定为 {expected_ref}")
    selected = _parse_component_filter(components)
    if selected:
        missing = [c for c in selected if c not in plan["components"]]
        if missing:
            raise DeployError(f"所选组件不在清单中：{', '.join(missing)}")
        plan = {
            "components": {c: plan["components"][c] for c in selected},
            "order": [c for c in plan["order"] if c in selected] or selected,
            "notes": plan.get("notes", ""),
        }
    order = [c for c in plan.get("order", []) if c in plan["components"]]
    for c in plan["components"]:
        if c not in order:
            order.append(c)
    plan["order"] = order
    return plan


def _compose_base(
    compose_file: str | Path,
    project_name: str,
    docker_bin: str,
    env_file: Optional[str | Path] = None,
) -> list[str]:
    cmd = [docker_bin, "compose"]
    if env_file:
        cmd += ["--env-file", str(env_file)]
    cmd += ["-f", str(compose_file), "-p", project_name]
    return cmd


def build_step_commands(
    component: str,
    manifest: Dict[str, Any],
    *,
    compose_file: str | Path = DEFAULT_COMPOSE_FILE,
    project_name: str = DEFAULT_PROJECT_NAME,
    docker_bin: str = "docker",
    env_file: Optional[str | Path] = None,
) -> tuple[list[list[str]], Dict[str, str]]:
    """返回该组件要执行的 compose 命令列表及注入的环境变量。"""
    service = SERVICE_NAMES[component]
    base = _compose_base(compose_file, project_name, docker_bin, env_file)
    env_key = "LEARNFLOW_SERVER_IMAGE" if component == "server" else "LEARNFLOW_WEB_IMAGE"
    pull_key = "LEARNFLOW_SERVER_PULL_POLICY" if component == "server" else "LEARNFLOW_WEB_PULL_POLICY"
    env = dict(os.environ)
    env[env_key] = str(manifest["image_ref"])
    env[pull_key] = "always"
    commands = [
        base + ["pull", service],
        # 关键：仅目标组件，--no-deps 不启动/重建依赖或其它组件；Web 更新不重启 Server
        base + ["up", "-d", "--no-deps", "--force-recreate", "--wait", service],
    ]
    return commands, env


def _check_runner_result(result: Any, argv: list[str]) -> None:
    code = getattr(result, "returncode", 0)
    if code not in (0, None):
        out = (getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")
        raise DeployError(f"命令失败（退出码 {code}）：{' '.join(argv)}\n{out.strip()}")


def verify_component(
    component: str,
    target_version: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    http_get: HttpGet = default_http_get,
    timeout: float = 90.0,
    interval: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """等待并校验目标组件健康与版本；超时抛出 DeployError。"""
    base = base_url.rstrip("/")
    deadline = time.monotonic() + max(float(timeout), 0.0)
    last = "尚未探测"
    while True:
        if component == "server":
            status_code, health = _get_json(http_get, f"{base}/health", min(3.0, max(timeout, 1.0)))
            if status_code == 200 and isinstance(health, dict) and health.get("status") == "ok":
                health_ver = str(health.get("version") or "").lstrip("v")
                if health_ver == target_version:
                    return
                last = f"/health 版本为 {health_ver}，目标 {target_version}"
            else:
                last = f"/health 未就绪（HTTP {status_code}）"
        else:
            status_code, _ = default_safe_get(http_get, f"{base}/", min(3.0, max(timeout, 1.0)))
            v_status, v_data = _get_json(http_get, f"{base}/app/version.json", min(3.0, max(timeout, 1.0)))
            current = str((v_data or {}).get("version") or "").lstrip("v") if isinstance(v_data, dict) else ""
            if status_code == 200 and v_status == 200 and current == target_version:
                return
            last = f"Web 版本接口返回 {current or '空'}（首页 HTTP {status_code}），目标 {target_version}"
        if time.monotonic() >= deadline:
            raise DeployError(f"{component} 健康/版本校验失败：{last}")
        sleep(max(float(interval), 0.0))


def default_safe_get(http_get: HttpGet, url: str, timeout: float) -> tuple[int, str]:
    try:
        return http_get(url, timeout)
    except Exception as exc:
        return 0, str(exc)


def deploy_plan(
    plan: Dict[str, Any],
    *,
    mode: str = "update",
    compose_file: str | Path = DEFAULT_COMPOSE_FILE,
    project_name: str = DEFAULT_PROJECT_NAME,
    env_file: Optional[str | Path] = None,
    docker_bin: str = "docker",
    base_url: str = DEFAULT_BASE_URL,
    runner: Runner = default_runner,
    http_get: HttpGet = default_http_get,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = 90.0,
    interval: float = 2.0,
    current_state: Optional[Dict[str, Any]] = None,
    probe: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """执行安装/更新计划；返回执行报告。失败抛出 DeployError（失败即停）。"""
    components = plan.get("components") or {}
    order = [c for c in (plan.get("order") or []) if c in components]
    for c in components:
        if c not in order:
            order.append(c)
    if not order:
        raise DeployError("部署计划为空")

    if mode == "install":
        missing = [c for c in ("server", "web") if c not in components]
        if missing:
            raise DeployError(f"全新安装需要同时包含 server 与 web 清单，缺少：{', '.join(missing)}")
        if current_state is None:
            current_state = {}
    else:
        if current_state is None:
            current_state = probe_current_state(base_url, http_get=http_get) if probe else {}
        # 更新前必须能够确认对端组件当前 API，避免在信息不全时盲更：
        # - 更新 Web 需要当前 Server API；仅更新 Web 时不需要先探测旧 Web 是否在线
        # - 更新 Server 需要当前 Web 所需 API；仅更新 Server 时不需要旧 Server 状态
        # - 联动更新需要两侧当前状态以检查中间态兼容性
        missing_server = "web" in components and "server" not in current_state
        missing_web = "server" in components and "web" not in current_state
        if not dry_run:
            if missing_server:
                raise DeployError("无法探测当前 Server 版本/API，已中止更新（可用 --current-state 指定当前状态）")
            if missing_web:
                raise DeployError("无法探测当前 Web 版本/API，已中止更新（可用 --current-state 指定当前状态）")
            if not current_state:
                raise DeployError("未探测到已部署组件；全新安装请使用 install 命令")

    compat_errors = check_compat(plan, current_state)
    if compat_errors:
        raise DeployError("兼容性检查未通过，未执行任何容器操作：\n- " + "\n- ".join(compat_errors))

    report: Dict[str, Any] = {
        "mode": mode,
        "order": order,
        "components": {c: {"version": components[c]["version"], "digest": components[c]["digest"]} for c in order},
        "steps": [],
        "dry_run": bool(dry_run),
        "current_state": current_state,
        "compatibility_checked": not (mode != "install" and not current_state),
    }
    if dry_run:
        for component in order:
            commands, _ = build_step_commands(
                component,
                components[component],
                compose_file=compose_file,
                project_name=project_name,
                docker_bin=docker_bin,
                env_file=env_file,
            )
            report["steps"].append({"component": component, "commands": [" ".join(c) for c in commands], "executed": False})
        return report

    for component in order:
        manifest = components[component]
        commands, env = build_step_commands(
            component,
            manifest,
            compose_file=compose_file,
            project_name=project_name,
            docker_bin=docker_bin,
            env_file=env_file,
        )
        step: Dict[str, Any] = {"component": component, "version": manifest["version"], "commands": [" ".join(c) for c in commands], "executed": False}
        try:
            for argv in commands:
                result = runner(argv, env)
                _check_runner_result(result, argv)
            if mode == "install" and component == "server":
                # Web 入口尚未启动。Compose --wait 之后在 Server 内核对真实版本。
                probe = _compose_base(compose_file, project_name, docker_bin, env_file) + [
                    "exec", "-T", SERVICE_NAMES["server"], "curl", "-fsS", "--max-time", "5",
                    "http://127.0.0.1:8421/health",
                ]
                result = runner(probe, env)
                _check_runner_result(result, probe)
                health = json.loads(result.stdout)
                if health.get("status") != "ok" or health.get("version") != manifest["version"]:
                    raise DeployError("新安装的 Server 健康或版本校验失败")
            else:
                verify_component(
                    component, str(manifest["version"]), base_url=base_url, http_get=http_get,
                    timeout=timeout, interval=interval, sleep=sleep,
                )
            step["executed"] = True
            step["verified"] = True
            report["steps"].append(step)
        except DeployError as exc:
            step["error"] = str(exc)
            report["steps"].append(step)
            report["failed_component"] = component
            raise DeployError(f"{component} 更新/校验失败，已停止后续步骤：{exc}") from exc
        except Exception as exc:  # runner 或网络异常同样失败即停
            step["error"] = str(exc)
            report["steps"].append(step)
            report["failed_component"] = component
            raise DeployError(f"{component} 更新/校验异常，已停止后续步骤：{exc}") from exc
    report["ok"] = True
    return report


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LearnFlow Server/Web 按发布清单部署与更新")
    parser.add_argument("command", choices=["install", "update", "rollback"], help="install=全新安装；update=按清单更新；rollback=按旧清单回滚")
    parser.add_argument("--manifest", action="append", required=True, help="发布清单路径，可重复（单组件或 updates/version.json）")
    parser.add_argument("--component", action="append", default=None, help="仅目标组件 server / web / both，可重复或逗号分隔")
    parser.add_argument("--compose-file", default=DEFAULT_COMPOSE_FILE)
    parser.add_argument("--project-name", default=DEFAULT_PROJECT_NAME)
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--docker-bin", default=os.getenv("LEARNFLOW_DOCKER_BIN", "docker"))
    parser.add_argument("--base-url", default=os.getenv("LEARNFLOW_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--current-state", default=None, help="离线/测试用当前状态 JSON（覆盖 HTTP 探测）")
    parser.add_argument("--allow-unpublished", action="store_true", help="仅本地测试/预演：允许未发布清单（仍拒绝占位 digest）")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        plan = build_plan(args.manifest, components=args.component, allow_unpublished=args.allow_unpublished)
        current_state = None
        if args.current_state:
            try:
                current_state = json.loads(Path(args.current_state).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise DeployError(f"无法读取 --current-state：{exc}") from exc
        report = deploy_plan(
            plan,
            mode="install" if args.command == "install" else "update",
            compose_file=args.compose_file,
            project_name=args.project_name,
            env_file=args.env_file,
            docker_bin=args.docker_bin,
            base_url=args.base_url,
            timeout=args.timeout,
            interval=args.interval,
            current_state=current_state,
            dry_run=args.dry_run,
        )
    except DeployError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    if args.dry_run:
        print("DRY-RUN 计划：")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
