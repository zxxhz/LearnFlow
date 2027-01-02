"""配对设备、固定设备身份与同步/推理分开授权的云端接口（批次 5 首轮）。

- 账号侧：签发一次性配对码、查看设备、分别开关同步/推理授权、撤销设备；
- 设备侧：使用一次性配对码完成首次配对（默认两项授权都关闭），以及用固定设备凭据刷新状态；
- 所有设备连接与推理请求都会重新校验账号启用状态、账号 session_gen 与设备 auth_gen。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from learnflow_core.relay_protocol import NODE_PROTOCOLS, SYNC_PROTOCOLS

from server.admin_db import admin_db, hash_api_key
from server.auth import require_token
from server.tenancy import get_current_auth, get_current_user_id
from server.tunnel import tunnel_manager

router = APIRouter(prefix="/api/relay", tags=["devices"])

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")


class PairingCodeRequest(BaseModel):
    ttl_seconds: int = Field(default=600, ge=60, le=1800)


class PairingClaimRequest(BaseModel):
    code: str = Field(min_length=8, max_length=256)
    device_id: str = Field(min_length=8, max_length=128)
    device_secret: str = Field(min_length=16, max_length=256)
    device_name: str = Field(default="", max_length=120)
    node_protocols: list[str] = Field(default_factory=lambda: list(NODE_PROTOCOLS))
    sync_protocols: list[str] = Field(default_factory=lambda: list(SYNC_PROTOCOLS))


class DeviceGrantsRequest(BaseModel):
    sync: Optional[bool] = None
    inference: Optional[bool] = None


def _current_account() -> dict[str, Any]:
    uid = get_current_user_id() or ""
    auth = get_current_auth() or {}
    user = admin_db.get_api_user_by_id(uid) if uid else None
    if user:
        return {"id": str(user["id"]), "name": str(user.get("name") or "")}
    return {"id": uid, "name": str(auth.get("user_name") or "")}


def _protocols_payload() -> dict[str, list[str]]:
    return {"node": list(NODE_PROTOCOLS), "sync": list(SYNC_PROTOCOLS)}


@router.post("/pairing/codes")
async def create_pairing_code(
    body: Optional[PairingCodeRequest] = None,
    _: bool = Depends(require_token),
):
    """账号显式签发一次性配对码（只返回一次明文，库内仅存哈希）。"""
    account = _current_account()
    if not account["id"]:
        raise HTTPException(status_code=401, detail="缺少已认证账号")
    ttl = body.ttl_seconds if body else 600
    created = admin_db.create_pairing_code(account["id"], ttl_seconds=ttl)
    return {
        "ok": True,
        "code": created["code"],
        "expires_at": created["expires_at"],
        "created_at": created["created_at"],
        "account": account,
        "supported_protocols": _protocols_payload(),
    }


@router.post("/pairing/claim")
async def claim_pairing_code(body: PairingClaimRequest, request: Request):
    """桌面本机管理员使用配对码绑定固定设备身份；授权默认关闭。"""
    if not _DEVICE_ID_RE.match(body.device_id):
        raise HTTPException(status_code=400, detail="device_id 格式无效")
    if len(body.device_secret) < 16:
        raise HTTPException(status_code=400, detail="device_secret 长度不足")
    status, device = admin_db.claim_pairing_code(
        code=body.code.strip(),
        device_id=body.device_id.strip(),
        device_secret_hash=hash_api_key(body.device_secret),
        device_name=(body.device_name or "").strip()[:120],
    )
    if status != "ok" or not device:
        mapping = {
            "invalid": (404, "PAIRING_CODE_INVALID", "配对码无效"),
            "used": (409, "PAIRING_CODE_USED", "配对码已被使用"),
            "expired": (410, "PAIRING_CODE_EXPIRED", "配对码已过期，请重新生成"),
            "account_unavailable": (403, "ACCOUNT_UNAVAILABLE", "账号不可用"),
            "device_bound_other": (409, "DEVICE_BOUND_OTHER_ACCOUNT", "该设备已绑定其他账号"),
        }
        status_code, code, detail = mapping.get(
            status, (400, "PAIRING_FAILED", "配对失败")
        )
        raise HTTPException(status_code=status_code, detail={"code": code, "message": detail})
    client_ip = request.client.host if request.client else ""
    admin_db.touch_device_last_seen(str(device["device_id"]), ip=client_ip)
    # 重新配对会轮换设备密钥与代次，旧连接必须立即失效
    await tunnel_manager.disconnect_device(
        str(device["device_id"]), reason="device re-paired", close_code=4403
    )
    return {
        "ok": True,
        "account": {
            "id": device["account_id"],
            "name": device["account_name"],
        },
        "device": {
            "device_id": device["device_id"],
            "device_name": device["device_name"],
            "auth_gen": device["auth_gen"],
            "grants": device["grants"],
            "paired_at": device["paired_at"],
        },
        "supported_protocols": _protocols_payload(),
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/devices")
async def list_devices(_: bool = Depends(require_token)):
    account = _current_account()
    devices = admin_db.list_devices(account["id"])
    for dev in devices:
        dev["worker_online"] = tunnel_manager.is_device_online(
            account["id"], str(dev.get("device_id") or "")
        )
    return {
        "ok": True,
        "account": account,
        "devices": devices,
        "supported_protocols": _protocols_payload(),
    }


@router.post("/devices/{device_id}/grants")
async def update_device_grants(
    device_id: str,
    body: DeviceGrantsRequest,
    _: bool = Depends(require_token),
):
    """分别显式授权同步/推理；未提交的项保持原值，默认仍为关闭。"""
    if body.sync is None and body.inference is None:
        raise HTTPException(status_code=400, detail="至少提交 sync 或 inference 授权项")
    account = _current_account()
    device = admin_db.update_device_grants(
        account["id"], device_id, sync=body.sync, inference=body.inference
    )
    if not device:
        raise HTTPException(status_code=404, detail="设备不存在、不属于当前账号或已撤销")
    if body.sync is False:
        # 撤销同步授权时按契约立即断开设备连接以中止在途同步（重连后按新代次重新握手）
        await tunnel_manager.disconnect_device(
            device_id, reason="sync grant revoked", close_code=4403
        )
    else:
        await tunnel_manager.notify_device_updated(device, reason="grants updated")
    return {"ok": True, "device": device, "account": account}


@router.post("/devices/{device_id}/revoke")
@router.delete("/devices/{device_id}")
async def revoke_device(device_id: str, _: bool = Depends(require_token)):
    account = _current_account()
    device = admin_db.revoke_device(account["id"], device_id)
    if not device:
        raise HTTPException(status_code=404, detail="设备不存在或不属于当前账号")
    await tunnel_manager.disconnect_device(device_id, reason="device revoked", close_code=4403)
    return {"ok": True, "device": device, "account": account}


@router.get("/device/me")
async def get_device_me(request: Request):
    """固定设备凭据自检/刷新当前代次与授权（不返回设备密钥或账号密钥）。"""
    device_id = (request.headers.get("x-device-id") or "").strip()
    device_secret = (request.headers.get("x-device-token") or "").strip()
    device = admin_db.verify_device_credentials(device_id, device_secret)
    if not device:
        raise HTTPException(status_code=401, detail="设备凭据无效、已撤销或代次已失效")
    return {
        "ok": True,
        "account": {
            "id": device["account_id"],
            "name": device["account_name"],
        },
        "device": {
            "device_id": device["device_id"],
            "device_name": device["device_name"],
            "auth_gen": device["auth_gen"],
            "grants": device["grants"],
            "paired_at": device["paired_at"],
            "revoked_at": device["revoked_at"],
        },
        "supported_protocols": _protocols_payload(),
        "server_time": datetime.now(timezone.utc).isoformat(),
    }
