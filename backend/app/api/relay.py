"""本地客户端中转控制 API。

提供中转配置读取与更新、实时连接状态检测、连通性探测、AI模式切换以及双向数据同步接口。
"""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from learnflow_core.relay_protocol import NODE_PROTOCOLS, SYNC_PROTOCOLS

from app.services.relay.client import relay_client, test_relay_connection
from app.services.relay.config import (
    RelayClientConfig,
    get_relay_config,
    normalize_http_url,
    save_relay_config,
    update_relay_config,
)
from app.services.relay.device import device_identity_public
from app.services.relay.pairing import (
    PairingError,
    bind_device,
    refresh_pairing_state,
    unpair_local,
)
from app.services.relay.sync_engine import (
    SyncError,
    list_local_conflicts,
    resolve_local_conflict,
    sync_now,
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
    ai_mode: str | None = Field(default=None, description="AI模式: local | cloud")


class AIModeRequest(BaseModel):
    """设置 AI 模式请求体。"""

    ai_mode: str = Field(description="AI执行偏好模式: local (本机模型) | cloud (云端服务端代理)")


class TestConnectionRequest(BaseModel):
    """测试服务器连通性请求体。"""

    server_url: str | None = Field(default=None, description="测试的目标服务器地址，为空则使用已保存配置")
    server_token: str | None = Field(default=None, description="鉴权 Token")
    token: str | None = Field(default=None, description="别名：鉴权 Token")


class DeviceBindRequest(BaseModel):
    """本机管理员提交账号访问密钥一次性直绑本机设备。"""

    access_key: str = Field(min_length=1, max_length=512)
    server_url: str | None = Field(default=None, description="可选覆盖云端服务器地址")
    device_name: str | None = Field(default=None, max_length=120)


class SyncResolveRequest(BaseModel):
    choice: str = Field(pattern="^(local|remote|merged)$")
    payload: dict[str, Any] | None = None


async def _run_sync(
    mode: str,
    request: Request | None = None,
    *,
    confirm_account_change: bool = False,
) -> dict[str, Any]:
    op_id = None
    if request is not None:
        op_id = (
            request.headers.get("idempotency-key")
            or request.headers.get("x-request-id")
            or ""
        ).strip() or None
    try:
        return await sync_now(
            mode=mode,
            operation_id=op_id,
            confirm_account_change=bool(confirm_account_change),
        )
    except SyncError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": exc.code,
                "message": exc.message,
                "retryable": exc.retryable,
            },
        ) from exc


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
        if mode not in ("local", "cloud"):
            raise HTTPException(status_code=400, detail="ai_mode 仅支持 local 或 cloud")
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


@router.get("/pairing/status")
async def get_pairing_status() -> dict[str, Any]:
    """本机设备身份与配对/授权状态（仅本机管理员可读）。"""
    return {
        "ok": True,
        "device_identity": device_identity_public(),
        "supported_protocols": {"node": list(NODE_PROTOCOLS), "sync": list(SYNC_PROTOCOLS)},
        "status": relay_client.get_status_dict(),
    }


@router.post("/devices/bind")
async def bind_local_device(body: DeviceBindRequest) -> dict[str, Any]:
    """使用账号访问密钥一次性直绑本机设备；默认同步开启、推理关闭，绑定后丢弃访问密钥。"""
    try:
        result = await bind_device(
            body.access_key,
            server_url=body.server_url,
            device_name=body.device_name,
        )
    except PairingError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    await relay_client.restart()
    status = relay_client.get_status_dict()
    return {**status, "ok": True, "pairing": result}


@router.post("/pairing/refresh")
async def refresh_device_pairing() -> dict[str, Any]:
    """用固定设备凭据刷新云端当前代次与授权状态。"""
    result = await refresh_pairing_state()
    if result.get("ok"):
        await relay_client.restart()
    elif result.get("paired") is False:
        await relay_client.stop()
    return {**relay_client.get_status_dict(), "refresh": result}


@router.post("/pairing/unpair")
async def unpair_device() -> dict[str, Any]:
    """清除本机配对关系（固定设备身份保留，云端撤销需在账号侧执行）。"""
    result = unpair_local()
    await relay_client.restart()
    return {**relay_client.get_status_dict(), "unpair": result}


@router.post("/sync/pull")
@router.post("/sync/push")
async def unsupported_direction() -> None:
    """旧方向接口不能默默执行双向同步。"""
    raise HTTPException(status_code=400, detail={
        "code": "SYNC_DIRECTION_UNSUPPORTED", "message": "仅支持双向同步，未传输数据",
    })


@router.post("/sync/both")
@router.post("/sync/now")
async def sync_both(request: Request, confirm_account_change: bool = False) -> dict[str, Any]:
    """新双向同步协议：三方基准合并，冲突保留两份，重复幂等。"""
    return await _run_sync("both", request, confirm_account_change=confirm_account_change)


@router.get("/sync/conflicts")
async def get_sync_conflicts(include_resolved: bool = False) -> dict[str, Any]:
    from app.core.db import async_session_factory

    async with async_session_factory() as db:
        try:
            conflicts = await list_local_conflicts(db, include_resolved=include_resolved)
        except SyncError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message, "retryable": exc.retryable},
            ) from exc
    return {"ok": True, "conflicts": conflicts}


@router.post("/sync/conflicts/{conflict_id}/resolve")
async def resolve_sync_conflict(conflict_id: str, body: SyncResolveRequest) -> dict[str, Any]:
    try:
        result = await resolve_local_conflict(
            conflict_id, choice=body.choice, merged_payload=body.payload
        )
    except SyncError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return {"ok": True, "conflict": result}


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

    import httpx
    try:
        async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
            resp = await client.get(target)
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


