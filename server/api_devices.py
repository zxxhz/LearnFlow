"""配对设备、固定设备身份与同步/推理分开授权的云端接口（批次 5 首轮）。

- 账号侧：用访问密钥直绑本机设备（默认同步授权开启、推理授权关闭）、查看设备、分别开关同步/推理授权、撤销设备；
- 设备侧：使用固定设备凭据刷新状态；
- 所有设备连接与推理请求都会重新校验账号启用状态、账号 session_gen 与设备 auth_gen。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from learnflow_core.relay_protocol import NODE_PROTOCOLS, SYNC_PROTOCOLS

from server.admin_db import admin_db, hash_api_key
from server.auth import require_token
from server.tenancy import get_current_auth, get_current_user_id
from server.tenant_config import (
    ModelConfigError,
    load_llm_runtime_config,
    normalize_reasoning_effort,
)
from server.tunnel import tunnel_manager
from server.workspace import ServerLearningWorkspace

router = APIRouter(prefix="/api/relay", tags=["devices"])

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")


class DeviceBindRequest(BaseModel):
    device_id: str = Field(min_length=8, max_length=128)
    device_secret: str = Field(min_length=16, max_length=256)
    device_name: str = Field(default="", max_length=120)
    node_protocols: list[str] = Field(default_factory=lambda: list(NODE_PROTOCOLS))
    sync_protocols: list[str] = Field(default_factory=lambda: list(SYNC_PROTOCOLS))


class DeviceGrantsRequest(BaseModel):
    sync: Optional[bool] = None


def _current_account() -> dict[str, Any]:
    uid = get_current_user_id() or ""
    auth = get_current_auth() or {}
    user = admin_db.get_api_user_by_id(uid) if uid else None
    if user:
        return {"id": str(user["id"]), "name": str(user.get("name") or "")}
    return {"id": uid, "name": str(auth.get("user_name") or "")}


def _protocols_payload() -> dict[str, list[str]]:
    return {"node": list(NODE_PROTOCOLS), "sync": list(SYNC_PROTOCOLS)}


@router.post("/devices/bind")
async def bind_device(
    body: DeviceBindRequest,
    request: Request,
    _: bool = Depends(require_token),
):
    """账号使用访问密钥（lfk_）一次性直绑本机固定设备身份；默认同步开启、推理关闭。"""
    account = _current_account()
    if not account["id"]:
        raise HTTPException(status_code=401, detail="缺少已认证账号")
    if not _DEVICE_ID_RE.match(body.device_id):
        raise HTTPException(status_code=400, detail="device_id 格式无效")
    if len(body.device_secret) < 16:
        raise HTTPException(status_code=400, detail="device_secret 长度不足")
    status, device = admin_db.bind_device_by_account(
        user_id=account["id"],
        device_id=body.device_id.strip(),
        device_secret_hash=hash_api_key(body.device_secret),
        device_name=(body.device_name or "").strip()[:120],
        sync_granted=True,
    )
    if status != "ok" or not device:
        mapping = {
            "invalid": (400, "BIND_INVALID", "绑定参数无效"),
            "account_unavailable": (403, "ACCOUNT_UNAVAILABLE", "账号不可用"),
            "device_bound_other": (409, "DEVICE_BOUND_OTHER_ACCOUNT", "该设备已绑定其他账号"),
        }
        status_code, code, detail = mapping.get(
            status, (400, "BIND_FAILED", "绑定失败")
        )
        raise HTTPException(status_code=status_code, detail={"code": code, "message": detail})
    client_ip = request.client.host if request.client else ""
    admin_db.touch_device_last_seen(str(device["device_id"]), ip=client_ip)
    # 重新绑定会轮换设备密钥与代次，旧连接必须立即失效
    await tunnel_manager.disconnect_device(
        str(device["device_id"]), reason="device re-bound", close_code=4403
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
    """仅支持调整同步授权；推理授权已移除并固定关闭。"""
    if body.sync is None:
        raise HTTPException(status_code=400, detail="仅支持调整同步授权")
    account = _current_account()
    device = admin_db.update_device_grants(account["id"], device_id, sync=body.sync)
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


_DEVICE_CHAT_PASSTHROUGH_FIELDS = (
    "messages",
    "stream",
    "stream_options",
    "max_tokens",
    "temperature",
    "response_format",
    "tools",
    "tool_choice",
    "reasoning_effort",
)
_DEVICE_CHAT_SCENES = ("generation", "chat", "task", "vision")


def _redact_secret(value: Any, secret: str) -> Any:
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, list):
        return [_redact_secret(item, secret) for item in value]
    if isinstance(value, dict):
        return {k: _redact_secret(v, secret) for k, v in value.items()}
    return value


def _relay_json_payload(resp: httpx.Response, secret: str = "") -> Any:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return {"detail": f"上游模型返回 HTTP {resp.status_code}"}
    return _redact_secret(data, secret)


@router.post("/device/chat/completions")
async def device_chat_completions(request: Request):
    """设备级 OpenAI 兼容代理：用固定设备凭据调用该账号的云端模型。"""
    device_id = (request.headers.get("x-device-id") or "").strip()
    device_secret = (request.headers.get("x-device-token") or "").strip()
    device = admin_db.verify_device_credentials(device_id, device_secret)
    if not device:
        raise HTTPException(status_code=401, detail="设备凭据无效、已撤销或代次已失效")
    account_id = str(device.get("account_id") or "")
    account_session_gen = int(device.get("account_session_gen") or 0)
    if not account_id:
        raise HTTPException(status_code=401, detail="设备凭据无效、已撤销或代次已失效")

    raw_scene = (request.headers.get("x-learnflow-scene") or "").strip().lower()
    scene = raw_scene if raw_scene in _DEVICE_CHAT_SCENES else "chat"

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="请求体必须为合法 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须为 JSON 对象")
    if not isinstance(body.get("messages"), list):
        raise HTTPException(status_code=400, detail="messages 必须为数组")

    workspace = ServerLearningWorkspace(account_id, session_gen=account_session_gen)
    try:
        cfg = await load_llm_runtime_config(workspace, scene=scene)
    except ModelConfigError as exc:
        return JSONResponse(
            status_code=400,
            content={"code": getattr(exc, "code", "MODEL_CONFIG_INVALID"), "detail": str(exc)},
        )

    payload: dict[str, Any] = {}
    for field in _DEVICE_CHAT_PASSTHROUGH_FIELDS:
        if field in body and body[field] is not None:
            payload[field] = body[field]
    # 模型与目标地址只能来自服务端配置，禁止客户端覆盖。
    payload["model"] = cfg.model

    client_effort_raw = payload.get("reasoning_effort")
    try:
        client_effort = (
            normalize_reasoning_effort(client_effort_raw)
            if client_effort_raw is not None
            else ""
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    effort = client_effort or (cfg.reasoning_effort or "")
    if effort:
        payload["reasoning_effort"] = effort
    else:
        payload.pop("reasoning_effort", None)

    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    url = f"{cfg.base_url}/chat/completions"

    from server import model_client as model_client_module

    transport = model_client_module._transport_override
    timeout = httpx.Timeout(180.0, connect=10.0)
    stream = bool(payload.get("stream"))

    if not stream:
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except Exception:  # noqa: BLE001
            return JSONResponse(
                status_code=502,
                content={"detail": "无法连接到云端模型服务"},
            )
        return JSONResponse(status_code=resp.status_code, content=_relay_json_payload(resp, cfg.api_key))

    client = httpx.AsyncClient(timeout=timeout, transport=transport)
    try:
        req = client.build_request("POST", url, headers=headers, json=payload)
        upstream = await client.send(req, stream=True)
    except Exception:  # noqa: BLE001
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse(status_code=502, content={"detail": "无法连接到云端模型服务"})

    if upstream.status_code != 200:
        status_code = upstream.status_code
        try:
            raw = await upstream.aread()
        except Exception:  # noqa: BLE001
            raw = b""
        try:
            payload_err = json.loads(raw.decode("utf-8")) if raw else {
                "detail": f"上游模型返回 HTTP {status_code}"
            }
        except Exception:  # noqa: BLE001
            payload_err = {"detail": f"上游模型返回 HTTP {status_code}"}
        payload_err = _redact_secret(payload_err, cfg.api_key)
        try:
            await upstream.aclose()
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse(status_code=status_code, content=payload_err)

    async def _stream_body():
        try:
            async for chunk in upstream.aiter_bytes():
                if chunk:
                    yield chunk
        finally:
            try:
                await upstream.aclose()
            except Exception:  # noqa: BLE001
                pass
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass

    return StreamingResponse(
        _stream_body(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
