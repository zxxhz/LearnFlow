"""节点状态和身份保留。旧同步和模型接口不能再访问 relay.db。"""
import json
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from learnflow_core.sync_core import ALL_DOMAINS, SyncValidationError

from server.admin_db import admin_db
from server.auth import require_token
from server.config import settings
from server.export_store import build_account_export, build_account_export_zip
from server import sync_engine
from server.tenancy import get_current_auth, get_current_user_id
from server.tunnel import tunnel_manager
from server.workspace import get_current_server_workspace

router = APIRouter(prefix="/api/relay", tags=["relay"])

_SYNC_UNAVAILABLE_BODY = {
    "code": "FEATURE_UNAVAILABLE",
    "feature": "sync",
    "detail": "云端同步尚未完成新协议适配，当前默认关闭",
}


@router.post("/sync/push")
async def sync_push(
    request: Request,
    _: bool = Depends(require_token),
):
    """旧同步协议已关闭：鉴权后直接返回 503，不触碰、不创建 relay.db。"""
    return JSONResponse(status_code=503, content=dict(_SYNC_UNAVAILABLE_BODY))


@router.get("/sync/pull")
async def sync_pull(_: bool = Depends(require_token)):
    """旧同步协议已关闭：鉴权后直接返回 503，不触碰、不创建 relay.db。"""
    return JSONResponse(status_code=503, content=dict(_SYNC_UNAVAILABLE_BODY))


class SyncConflictResolveIn(BaseModel):
    choice: str = Field(pattern="^(local|remote|merged)$")
    payload: Optional[dict[str, Any]] = None


@router.get("/sync/conflicts")
async def list_sync_conflicts(
    include_resolved: bool = False,
    _: bool = Depends(require_token),
):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        conflicts = await sync_engine.list_conflicts(
            db, list(ALL_DOMAINS), include_resolved=include_resolved
        )
    return {"ok": True, "conflicts": conflicts}


@router.post("/sync/conflicts/{conflict_id}/resolve")
async def resolve_sync_conflict(
    conflict_id: str,
    body: SyncConflictResolveIn,
    _: bool = Depends(require_token),
):
    workspace = get_current_server_workspace()
    try:
        result = await sync_engine.resolve_conflict_server(
            workspace,
            conflict_id,
            choice=body.choice,
            merged_payload=body.payload,
        )
    except sync_engine.SyncError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message}) from exc
    except SyncValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": getattr(exc, "code", "SYNC_INVALID_PAYLOAD"), "message": str(exc)},
        ) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="同步冲突不存在")
    return {"ok": True, "conflict": result}


def _current_user_public() -> Optional[dict[str, Any]]:
    uid = get_current_user_id()
    if not uid:
        return None
    auth = get_current_auth() or {}
    user = admin_db.get_api_user_by_id(uid)
    if user:
        return {
            "id": str(user["id"]),
            "name": user.get("name", ""),
            "key_prefix": user.get("key_prefix", ""),
            "note": user.get("note", ""),
        }
    return {
        "id": uid,
        "name": str(auth.get("user_name") or ""),
        "key_prefix": "",
        "note": "",
    }


@router.get("/me")
async def get_current_relay_user(_: bool = Depends(require_token)):
    """返回当前访问密钥对应的脱敏账号信息（仅自己可见）。"""
    return {"ok": True, "user": _current_user_public()}


@router.get("/export")
async def export_current_user_data(
    format: Literal["zip", "json"] = "zip",
    _: bool = Depends(require_token),
):
    """导出当前账号的云端学习数据（JSON 或 ZIP：backup.json + Markdown 正文）。"""
    workspace = get_current_server_workspace()
    user = admin_db.get_api_user_by_id(workspace.workspace_id) or {}
    auth = get_current_auth() or {}
    user_name = str(user.get("name") or auth.get("user_name") or "")
    async with workspace.session() as db:
        payload = await build_account_export(
            workspace,
            db,
            user_id=workspace.workspace_id,
            user_name=user_name,
        )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    if format == "json":
        filename = f"learnflow-cloud-backup-{stamp}.json"
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=raw,
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=\"{filename}\"; "
                    f"filename*=UTF-8''{quote(filename)}"
                )
            },
        )
    filename = f"learnflow-cloud-export-{stamp}.zip"
    return Response(
        content=build_account_export_zip(payload),
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{filename}\"; "
                f"filename*=UTF-8''{quote(filename)}"
            )
        },
    )


@router.api_route("/ai-mode", methods=["GET", "POST", "PUT"])
@router.api_route("/server-llm", methods=["GET", "POST", "PUT"])
@router.post("/ai-mode/test")
@router.post("/server-llm/test")
@router.get("/ai-usage")
@router.api_route("/config", methods=["GET", "POST", "PUT"])
async def legacy_config_unavailable():
    return JSONResponse(status_code=503, content={
        "code": "FEATURE_UNAVAILABLE",
        "feature": "relay_ai",
        "detail": "旧节点模型接口已关闭，云端模型配置请使用 /api/settings",
    })


@router.get("/status")
async def relay_status():
    """只报告可用的连接状态，节点在线不代表可用桌面推理。"""
    tunnel_status = tunnel_manager.get_status()
    return {
        "is_relay_server": True,
        "role": "server",
        "status": "running",
        "service": "LearnFlow-Relay-Server",
        "version": settings.server_version,
        "server_time": datetime.now(timezone.utc).isoformat(),
        "auth": {"required": True, "enabled": True},
        "tunnel": tunnel_status,
        "worker_online": tunnel_status["online"],
        "ai_available": False,
        "current_user": _current_user_public(),
    }


@router.get("/health")
async def relay_health():
    """轻量级探针检测（公开）。"""
    return {
        "status": "ok",
        "service": "LearnFlow-Relay-Server",
        "worker_online": tunnel_manager.is_worker_online(),
        "ai_mode": "per-user",
        "auth_enabled": True,
    }
