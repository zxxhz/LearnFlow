"""系统版本检查与发布清单说明 API（只读检查，不提供在线一键更新）。

端点：
- GET /api/relay/system/version: 读取 server-updates/version.json 与
  web-updates/version.json 组件清单，返回当前版本、最新版本、兼容 API、更新顺序、
  发布说明与部署侧更新命令。不访问 GitHub Releases API，不依赖桌面 Release 翻页。
- POST /api/relay/system/update: 已停用旧全局在线更新入口，仅返回部署侧按清单更新指引。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from learnflow_core.capabilities import API_VERSION
from server.admin_auth import require_admin
from server.config import settings

logger = logging.getLogger("server.system")

router = APIRouter(prefix="/api/relay/system", tags=["system"])

_CACHE_TTL_SECONDS = 600  # 10 分钟缓存，避免高频读取远程清单
_manifest_cache: dict[str, dict[str, Any]] = {}
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def clear_version_cache() -> None:
    _manifest_cache.clear()


def _semver_key(version: str) -> tuple[int, int, int]:
    value = str(version or "").strip()
    if value.startswith("v"):
        value = value[1:]
    if not _VERSION_RE.fullmatch(value):
        return (0, 0, 0)
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


def _is_newer(candidate: str, current: str) -> bool:
    return _semver_key(candidate) > _semver_key(current)


def _is_running_in_container() -> bool:
    """判断当前服务是否运行在 Docker 容器内部。"""
    if Path("/.dockerenv").exists():
        return True
    try:
        with open("/proc/1/cgroup", "rt", encoding="utf-8") as f:
            content = f.read()
            if "docker" in content or "containerd" in content or "kubepods" in content:
                return True
    except Exception:
        pass
    return False


def read_api_compat() -> dict[str, Any]:
    path = Path(__file__).with_name("api-compat.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            supported = data.get("supported_api")
            if isinstance(supported, dict):
                return {
                    "api_version": str(data.get("api_version") or API_VERSION),
                    "supported_api": {
                        "min": str(supported.get("min") or API_VERSION),
                        "max": str(supported.get("max") or API_VERSION),
                    },
                }
    except Exception:
        logger.warning("读取 server/api-compat.json 失败，使用内置 API 版本", exc_info=True)
    return {
        "api_version": API_VERSION,
        "supported_api": {"min": API_VERSION, "max": API_VERSION},
    }


def _manifest_url(component: str) -> str:
    base = str(getattr(settings, "update_manifest_base_url", "") or "").strip().rstrip("/")
    return f"{base}/{component}-updates/version.json"


def _fetch_json(url: str) -> dict[str, Any]:
    now = time.time()
    cached = _manifest_cache.get(url)
    if cached and now - float(cached.get("timestamp") or 0.0) < _CACHE_TTL_SECONDS:
        return dict(cached.get("data") or {})

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "LearnFlow-Server-Update-Check",
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
    )

    def _sync_fetch() -> dict[str, Any]:
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                status_code = getattr(resp, "status", 200)
                if status_code != 200:
                    return {"error": f"HTTP {status_code}"}
                data = json.loads(resp.read().decode("utf-8"))
                if not isinstance(data, dict):
                    return {"error": "清单不是 JSON 对象"}
                return data
        except Exception as exc:  # 网络、超时、JSON 解析等均转为可展示错误
            logger.warning("读取发布清单失败 %s: %s", url, exc)
            return {"error": str(exc)}

    result = _sync_fetch()
    if not result.get("error"):
        _manifest_cache[url] = {"timestamp": now, "data": result}
    return result


def _normalize_component_manifest(component: str, data: dict[str, Any]) -> dict[str, Any]:
    if data.get("error"):
        return {"error": str(data["error"])}
    if data.get("component") != component:
        return {"error": f"清单组件不匹配：期望 {component}，实际 {data.get('component')!r}"}
    if data.get("published") is False:
        return {"error": "组件尚未发布"}
    version = str(data.get("version") or "").strip()
    if not _VERSION_RE.fullmatch(version):
        return {"error": f"清单版本号不合法：{version!r}"}
    notes = str(data.get("notes") or data.get("release_notes") or "")
    digest = str(data.get("digest") or "").strip()
    return {
        "component": component,
        "version": version,
        "tag": str(data.get("tag") or ""),
        "image": str(data.get("image") or ""),
        "digest": digest,
        "image_ref": str(data.get("image_ref") or (f"{data.get('image')}@{digest}" if data.get("image") and digest else "")),
        "api_version": str(data.get("api_version") or ""),
        "supported_api": data.get("supported_api"),
        "requires_server_api": data.get("requires_server_api"),
        "order": list(data.get("order") or [component]),
        "notes": notes,
        "release_notes": notes,
        "release_title": str(data.get("release_title") or f"LearnFlow {component.capitalize()} v{version}"),
        "published_at": str(data.get("published_at") or ""),
        "published": bool(data.get("published", True)),
        "html_url": str(
            data.get("html_url")
            or (
                f"https://github.com/{settings.github_repo}/releases/tag/{data.get('tag')}"
                if data.get("tag")
                else f"https://github.com/{settings.github_repo}"
            )
        ),
        "error": None,
    }


def _component_update_info(
    component: str,
    manifest: dict[str, Any],
    current_version: str,
) -> dict[str, Any]:
    if manifest.get("error"):
        return {
            "component": component,
            "current_version": current_version,
            "latest_version": current_version,
            "has_update": False,
            "release_title": "",
            "release_notes": "",
            "published_at": "",
            "html_url": f"https://github.com/{settings.github_repo}",
            "image": "",
            "digest": "",
            "image_ref": "",
            "api_version": "",
            "order": [component],
            "published": False,
            "check_error": manifest["error"],
        }
    latest = str(manifest.get("version") or current_version)
    has_update = bool(current_version) and _is_newer(latest, current_version)
    return {
        "component": component,
        "current_version": current_version,
        "latest_version": latest,
        "has_update": has_update,
        "release_title": manifest.get("release_title") or "",
        "release_notes": manifest.get("release_notes") or "",
        "published_at": manifest.get("published_at") or "",
        "html_url": manifest.get("html_url") or "",
        "image": manifest.get("image") or "",
        "digest": manifest.get("digest") or "",
        "image_ref": manifest.get("image_ref") or "",
        "api_version": manifest.get("api_version") or "",
        "supported_api": manifest.get("supported_api"),
        "requires_server_api": manifest.get("requires_server_api"),
        "order": manifest.get("order") or [component],
        "published": bool(manifest.get("published", True)),
        "check_error": None,
    }


async def _fetch_component(component: str) -> tuple[str, dict[str, Any]]:
    url = _manifest_url(component)
    raw = await asyncio.to_thread(_fetch_json, url)
    return component, _normalize_component_manifest(component, raw)


@router.get("/version")
async def version_endpoint(request: Request):
    return await get_version_info(request)


async def get_version_info(request: Optional[Request] = None):
    """获取 Server/Web 组件版本、发布说明与部署侧更新指引（只读，不触发更新）。"""
    current_ver = settings.server_version
    repo = settings.github_repo
    in_container = _is_running_in_container()
    compat = read_api_compat()

    results = await asyncio.gather(
        _fetch_component("server"),
        _fetch_component("web"),
    )
    manifests = dict(results)

    web_current = ""
    if request is not None:
        raw_web_ver = str(request.headers.get("x-learnflow-web-version") or "").strip()
        if raw_web_ver.startswith("v"):
            raw_web_ver = raw_web_ver[1:]
        web_current = raw_web_ver if _VERSION_RE.fullmatch(raw_web_ver) else ""

    components = {
        "server": _component_update_info("server", manifests["server"], current_ver),
        "web": _component_update_info("web", manifests["web"], web_current),
    }
    server_info = components["server"]
    web_info = components["web"]

    order = list(server_info.get("order") or [])
    for name in web_info.get("order") or []:
        if name not in order:
            order.append(name)
    if not order:
        order = ["server", "web"]

    update_instructions = (
        "在线一键更新已停用。请由部署侧按发布清单更新："
        "python scripts/deploy_components.py update --manifest updates/version.json "
        "（或 server-updates/version.json / web-updates/version.json 单组件清单）。"
    )

    return {
        "component": "server",
        "current_version": current_ver,
        "latest_version": server_info["latest_version"],
        "has_update": server_info["has_update"],
        "release_title": server_info["release_title"] or f"LearnFlow Server v{server_info['latest_version']}",
        "release_notes": server_info["release_notes"],
        "published_at": server_info["published_at"],
        "html_url": server_info["html_url"],
        "in_container": in_container,
        # 旧全局在线更新入口已禁用
        "can_auto_update": False,
        "update_driver": "disabled",
        "update_mode": "manifest",
        "manifest_url": _manifest_url("server"),
        "web_manifest_url": _manifest_url("web"),
        "update_order": order,
        "update_instructions": update_instructions,
        "deploy_command": "python scripts/deploy_components.py update --manifest updates/version.json",
        "current_api_version": compat["api_version"],
        "supported_api": compat["supported_api"],
        "components": components,
        "web": web_info,
        "check_error": server_info.get("check_error"),
    }


class UpdateTriggerResponse(BaseModel):
    status: str
    message: str
    driver: str
    estimated_seconds: int


@router.post("/update", response_model=UpdateTriggerResponse)
async def trigger_system_update(_: dict = Depends(require_admin)):
    """旧全局在线更新入口已禁用（仅管理员可调用，且只返回部署侧指引）。"""
    return await perform_system_update()


async def perform_system_update() -> UpdateTriggerResponse:
    """不再执行任何全局容器更新，只返回部署侧按清单更新指引。"""
    logger.info("收到旧在线更新触发请求，已拒绝：请使用部署侧发布清单脚本")
    return UpdateTriggerResponse(
        status="disabled",
        message=(
            "旧全局在线更新入口已禁用。"
            "请由部署侧执行 python scripts/deploy_components.py update --manifest <清单路径>，"
            "仅更新目标组件并按清单顺序校验健康与版本。"
        ),
        driver="disabled",
        estimated_seconds=0,
    )
