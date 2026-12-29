"""本地客户端中转控制 API。

提供中转配置读取与更新、实时连接状态检测、连通性探测、AI模式切换以及双向数据同步接口。
"""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.relay.client import relay_client, test_relay_connection
from app.services.relay.config import (
    RelayClientConfig,
    get_relay_config,
    normalize_http_url,
    save_relay_config,
    update_relay_config,
)
from app.services.relay.sync import (
    execute_bi_directional_sync,
    pull_cloud_data_to_local,
    push_local_data_to_server,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/relay", tags=["relay"])


class UpdateRelayConfigRequest(BaseModel):
    """更新中转配置请求体。"""

    enabled: bool | None = Field(default=None, description="是否启用中转连接")
    server_url: str | None = Field(default=None, description="云端中转服务器地址")
    server_token: str | None = Field(default=None, description="云端鉴权 Token")
    token: str | None = Field(default=None, description="别名：云端鉴权 Token")
    auto_sync: bool | None = Field(default=None, description="是否开启自动同步")
    ai_mode: str | None = Field(default=None, description="AI模式: auto | local | cloud")


class AIModeRequest(BaseModel):
    """设置 AI 模式请求体。"""

    ai_mode: str = Field(description="AI执行偏好模式: auto (智能回退) | local (本地节点) | cloud (云端服务)")


class TestConnectionRequest(BaseModel):
    """测试服务器连通性请求体。"""

    server_url: str | None = Field(default=None, description="测试的目标服务器地址，为空则使用已保存配置")
    server_token: str | None = Field(default=None, description="鉴权 Token")
    token: str | None = Field(default=None, description="别名：鉴权 Token")


def _validate_relay_url(url: str) -> str:
    """校验中转服务器地址格式（仅允许 http/https/ws/wss 且必须含主机名）。"""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https", "ws", "wss") or not parsed.hostname:
        raise HTTPException(
            status_code=400,
            detail="服务器地址格式无效：仅支持 http/https/ws/wss 且必须包含有效主机名",
        )
    return normalize_http_url(raw)


@router.get("/config")
async def get_config() -> dict[str, Any]:
    """获取当前中转配置与连接状态。"""
    return relay_client.get_status_dict()


@router.put("/config")
@router.post("/config")
async def update_config(body: UpdateRelayConfigRequest) -> dict[str, Any]:
    """更新中转配置，若配置变更且开启则立即重启长连接守护进程。"""
    cfg = get_relay_config()
    saved_norm_url = normalize_http_url(cfg.server_url) if cfg.server_url else ""
    effective_token = body.server_token if body.server_token is not None else body.token
    updates: dict[str, Any] = {}
    url_changed = False

    if body.enabled is not None:
        updates["enabled"] = body.enabled
    if body.server_url is not None:
        if not body.server_url.strip():
            raise HTTPException(status_code=400, detail="服务器地址不能为空")
        norm_url = _validate_relay_url(body.server_url)
        updates["server_url"] = norm_url
        url_changed = bool(norm_url and norm_url != saved_norm_url)

    # 更换服务器地址时禁止静默复用旧令牌（防凭据外泄）；地址未变且留空时保留旧令牌
    if effective_token:
        updates["server_token"] = effective_token
    elif url_changed:
        updates["server_token"] = ""

    if body.auto_sync is not None:
        updates["auto_sync"] = body.auto_sync
    if body.ai_mode is not None:
        mode = body.ai_mode.strip().lower()
        if mode in ("auto", "local", "cloud"):
            updates["ai_mode"] = mode

    new_cfg = update_relay_config(**updates)
    logger.info("中转配置已更新: enabled=%s, server=%s, ai_mode=%s", new_cfg.enabled, new_cfg.server_url, new_cfg.ai_mode)

    # 触发连接状态调整
    if new_cfg.enabled:
        await relay_client.restart()
    else:
        await relay_client.stop()

    return relay_client.get_status_dict()


@router.get("/status")
async def get_status() -> dict[str, Any]:
    """获取当前与云端中转服务器的实时连接状态。"""
    return relay_client.get_status_dict()


@router.get("/ai-mode")
async def get_ai_mode() -> dict[str, Any]:
    """获取本地配置的 AI 执行偏好模式。"""
    cfg = get_relay_config()
    return {
        "ok": True,
        "ai_mode": cfg.ai_mode,
        "actual_ai_mode": cfg.ai_mode,
        "effective_ai_mode": cfg.ai_mode,
        "server_url": cfg.server_url,
    }


@router.put("/ai-mode")
@router.post("/ai-mode")
async def set_ai_mode(body: AIModeRequest) -> dict[str, Any]:
    """设置本地配置的 AI 执行偏好模式 (auto | local | cloud)。"""
    mode = body.ai_mode.strip().lower()
    if mode not in ("auto", "local", "cloud"):
        return {
            "ok": False,
            "success": False,
            "message": "AI 模式仅支持 auto (智能回退)、local (本地节点) 或 cloud (云端服务)",
        }
    new_cfg = update_relay_config(ai_mode=mode)
    logger.info("AI 执行模式已更新为: %s", mode)
    return {
        "ok": True,
        "success": True,
        "ai_mode": new_cfg.ai_mode,
        "actual_ai_mode": new_cfg.ai_mode,
        "effective_ai_mode": new_cfg.ai_mode,
        "message": f"AI 执行模式已切换为 {mode}",
    }


@router.post("/sync/pull")
async def sync_pull() -> dict[str, Any]:
    """从云端服务器单向拉取数据并合并到本地。"""
    cfg = get_relay_config()
    return await pull_cloud_data_to_local(
        server_url=cfg.server_url,
        server_token=cfg.server_token,
    )


@router.post("/sync/push")
async def sync_push() -> dict[str, Any]:
    """单向将本地数据推送至云端中转服务器。"""
    cfg = get_relay_config()
    return await push_local_data_to_server(
        server_url=cfg.server_url,
        server_token=cfg.server_token,
    )


@router.post("/sync/both")
@router.post("/sync/now")
async def sync_both() -> dict[str, Any]:
    """执行双向数据同步（先拉取云端合并，再将本地最新数据推向云端）。"""
    cfg = get_relay_config()
    return await execute_bi_directional_sync(
        server_url=cfg.server_url,
        server_token=cfg.server_token,
    )


@router.post("/test-connection")
@router.post("/test")
async def test_connection(body: TestConnectionRequest | None = None) -> dict[str, Any]:
    """测试与指定云端服务器的连通性。"""
    cfg = get_relay_config()
    saved_norm_url = normalize_http_url(cfg.server_url) if cfg.server_url else ""
    raw_body_url = body.server_url.strip() if body and body.server_url else ""

    if raw_body_url:
        target_url = _validate_relay_url(raw_body_url)
    elif cfg.server_url:
        target_url = _validate_relay_url(cfg.server_url)
    else:
        return {
            "ok": False,
            "success": False,
            "message": "请先输入云端服务器地址",
            "latency_ms": None,
        }

    body_token = (
        body.server_token
        if body and body.server_token is not None
        else (body.token if body else None)
    )
    if body_token:
        effective_token = body_token
    elif target_url != saved_norm_url:
        # 测试非已保存地址时严禁回落本地已存 server_token（防凭据外泄）
        effective_token = ""
    else:
        effective_token = cfg.server_token

    return await test_relay_connection(target_url, effective_token or "")


@router.get("/system/version")
async def proxy_relay_system_version() -> dict[str, Any]:
    """本地客户端透传获取云端服务端的版本信息。"""
    cfg = get_relay_config()
    if not cfg.enabled or not cfg.server_url:
        return {
            "current_version": "未连接",
            "latest_version": "",
            "has_update": False,
            "in_container": False,
            "can_auto_update": False,
            "update_driver": "manual",
            "check_error": "本地中转服务未启用或未配置服务器地址",
        }

    target = cfg.server_url.rstrip("/") + "/api/relay/system/version"
    headers = {}
    if cfg.server_token:
        headers["x-server-token"] = cfg.server_token

    import httpx
    try:
        async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
            resp = await client.get(target, headers=headers)
            if resp.status_code == 200:
                return resp.json()
            return {
                "current_version": "未知",
                "latest_version": "",
                "has_update": False,
                "in_container": False,
                "can_auto_update": False,
                "update_driver": "manual",
                "check_error": f"云端服务返回状态码 {resp.status_code}",
            }
    except Exception as e:
        return {
            "current_version": "无法连接",
            "latest_version": "",
            "has_update": False,
            "in_container": False,
            "can_auto_update": False,
            "update_driver": "manual",
            "check_error": f"连接云端服务端失败: {e}",
        }


@router.post("/system/update")
async def proxy_relay_system_update() -> dict[str, Any]:
    """本地客户端透传向云端服务端触发在线更新。"""
    cfg = get_relay_config()
    if not cfg.enabled or not cfg.server_url:
        return {
            "status": "error",
            "message": "请先在本地配置并启用云端中转服务器",
            "driver": "manual",
            "estimated_seconds": 0,
        }

    target = cfg.server_url.rstrip("/") + "/api/relay/system/update"
    headers = {}
    if cfg.server_token:
        headers["x-server-token"] = cfg.server_token

    import httpx
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.post(target, headers=headers)
            if resp.status_code == 200:
                return resp.json()
            return {
                "status": "error",
                "message": f"云端更新接口响应错误 ({resp.status_code})",
                "driver": "manual",
                "estimated_seconds": 0,
            }
    except Exception as e:
        return {
            "status": "error",
            "message": f"透传触发云端更新失败: {e}",
            "driver": "manual",
            "estimated_seconds": 0,
        }


def _extract_cloud_error(resp: Any) -> str:
    """从云端非 200 响应中提取可读错误信息。"""
    try:
        data = resp.json()
        if isinstance(data, dict):
            for key in ("detail", "message"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:200]
    except Exception:
        pass
    text = (getattr(resp, "text", "") or "").strip()
    return text[:160]


@router.get("/server-llm")
async def proxy_get_server_llm() -> dict[str, Any]:
    """本地客户端透传获取 VPS 云端服务端的大模型配置。"""
    cfg = get_relay_config()
    if not cfg.enabled or not cfg.server_url:
        return {
            "ok": False,
            "message": "中转服务未启用或未配置地址",
            "ai_mode": "auto",
            "server_llm_configured": False,
            "server_llm_model": "",
            "server_llm_base_url": "",
            "server_llm_api_key_masked": "",
        }

    target = cfg.server_url.rstrip("/") + "/api/relay/ai-mode"
    headers = {}
    if cfg.server_token:
        headers["x-server-token"] = cfg.server_token

    import httpx
    try:
        async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
            resp = await client.get(target, headers=headers)
            if resp.status_code == 200:
                return {"ok": True, **resp.json()}
            err = _extract_cloud_error(resp)
            suffix = f": {err}" if err else ""
            return {"ok": False, "message": f"云端服务返回 HTTP {resp.status_code}{suffix}"}
    except Exception as e:
        return {"ok": False, "message": f"获取云端大模型配置失败: {e}"}


@router.post("/server-llm")
async def proxy_update_server_llm(body: dict[str, Any]) -> dict[str, Any]:
    """本地客户端透传更新 VPS 云端服务端的大模型配置（并持久化）。"""
    cfg = get_relay_config()
    if not cfg.enabled or not cfg.server_url:
        return {"ok": False, "message": "中转服务未启用或未配置地址"}

    target = cfg.server_url.rstrip("/") + "/api/relay/ai-mode"
    headers = {}
    if cfg.server_token:
        headers["x-server-token"] = cfg.server_token

    import httpx
    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            resp = await client.post(target, headers=headers, json=body)
            if resp.status_code == 200:
                return resp.json()
            err = _extract_cloud_error(resp)
            suffix = f": {err}" if err else ""
            return {"ok": False, "message": f"云端更新失败 HTTP {resp.status_code}{suffix}"}
    except Exception as e:
        return {"ok": False, "message": f"连接云端服务端失败: {e}"}


@router.post("/server-llm/test")
async def proxy_test_server_llm(body: dict[str, Any]) -> dict[str, Any]:
    """本地客户端透传在线测试 VPS 云端服务端的大模型连通性。"""
    cfg = get_relay_config()
    if not cfg.enabled or not cfg.server_url:
        return {"ok": False, "message": "中转服务未启用或未配置地址"}

    target = cfg.server_url.rstrip("/") + "/api/relay/ai-mode/test"
    headers = {}
    if cfg.server_token:
        headers["x-server-token"] = cfg.server_token

    import httpx
    try:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            resp = await client.post(target, headers=headers, json=body)
            if resp.status_code == 200:
                return resp.json()
            err = _extract_cloud_error(resp)
            suffix = f": {err}" if err else ""
            return {"ok": False, "message": f"测试失败 HTTP {resp.status_code}{suffix}"}
    except Exception as e:
        return {"ok": False, "message": f"连接云端服务端失败: {e}"}


