"""桌面侧首次绑定与设备状态刷新（仅由本机管理员 API 调用）。

绑定使用账号访问密钥（lfk_）一次性直绑本机设备，绑定完成后立即丢弃访问密钥不落盘；
默认同步授权开启、推理授权关闭，可在账号侧分别调整；
设备密钥只保存在本机 device_identity.json（DPAPI 加密），请求走 HTTPS/本机回环。
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from learnflow_core.relay_protocol import NODE_PROTOCOLS, SYNC_PROTOCOLS

from app.services.relay.config import (
    get_relay_config,
    normalize_http_url,
    update_relay_config,
)
from app.services.relay.device import load_or_create_device_identity

logger = logging.getLogger(__name__)


class PairingError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 400, code: str = "PAIRING_FAILED") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _extract_error(resp: Any) -> tuple[str, str]:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        data = None
    if isinstance(data, dict):
        detail = data.get("detail")
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("code") or "配对失败"), str(
                detail.get("code") or "PAIRING_FAILED"
            )
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:300], "PAIRING_FAILED"
    return f"云端服务返回 HTTP {resp.status_code}", "PAIRING_FAILED"


def build_device_headers(identity: dict[str, Any]) -> dict[str, str]:
    return {
        "x-device-id": str(identity["device_id"]),
        "x-device-token": str(identity["device_secret"]),
    }


def device_headers_for_config(cfg: Any | None = None) -> dict[str, str]:
    cfg = cfg or get_relay_config()
    if cfg.paired:
        return build_device_headers(load_or_create_device_identity())
    return {}


async def bind_device(
    access_key: str,
    *,
    server_url: str | None = None,
    device_name: str | None = None,
) -> dict[str, Any]:
    cfg = get_relay_config()
    target = normalize_http_url(server_url or cfg.server_url)
    key = (access_key or "").strip()
    if not key:
        raise PairingError("请输入访问密钥", status_code=400, code="ACCESS_KEY_REQUIRED")
    identity = load_or_create_device_identity()
    chosen_name = (device_name or cfg.device_name or "").strip()
    if not chosen_name:
        import socket

        chosen_name = socket.gethostname() or "LearnFlow 桌面节点"
    payload = {
        "device_id": identity["device_id"],
        "device_secret": identity["device_secret"],
        "device_name": chosen_name[:120],
        "node_protocols": list(NODE_PROTOCOLS),
        "sync_protocols": list(SYNC_PROTOCOLS),
    }
    try:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.post(
                f"{target}/api/relay/devices/bind",
                headers={"x-server-token": key},
                json=payload,
            )
    except Exception as exc:  # noqa: BLE001
        raise PairingError(f"连接云端绑定服务失败: {exc}", status_code=502, code="PAIRING_UNREACHABLE") from exc
    if resp.status_code != 200:
        message, code = _extract_error(resp)
        raise PairingError(message, status_code=resp.status_code, code=code)
    data = resp.json() if isinstance(resp.json(), dict) else {}
    device = data.get("device") if isinstance(data.get("device"), dict) else {}
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    grants = device.get("grants") if isinstance(device.get("grants"), dict) else {}
    new_cfg = update_relay_config(
        server_url=target,
        enabled=True,
        server_token="",
        paired=True,
        account_id=str(account.get("id") or ""),
        account_name=str(account.get("name") or ""),
        device_name=str(device.get("device_name") or chosen_name)[:120],
        device_gen=int(device.get("auth_gen") or 0),
        inference_granted=False,
        sync_granted=bool(grants.get("sync")),
        paired_at=str(device.get("paired_at") or ""),
    )
    return {
        "ok": True,
        "account": {"id": new_cfg.account_id, "name": new_cfg.account_name},
        "device": {
            "device_id": identity["device_id"],
            "device_name": new_cfg.device_name,
            "auth_gen": new_cfg.device_gen,
            "grants": {"sync": new_cfg.sync_granted, "inference": False},
        },
        "supported_protocols": data.get("supported_protocols") or {},
    }


async def refresh_pairing_state() -> dict[str, Any]:
    cfg = get_relay_config()
    if not cfg.paired:
        return {"ok": False, "paired": False, "detail": "尚未配对"}
    identity = load_or_create_device_identity()
    target = normalize_http_url(cfg.server_url)
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            resp = await client.get(
                f"{target}/api/relay/device/me", headers=build_device_headers(identity)
            )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "paired": True, "detail": f"连接云端失败: {exc}"}
    if resp.status_code != 200:
        message, code = _extract_error(resp)
        # 已撤销/代次失效：保留固定设备身份，但清除本地已配对授权状态
        update_relay_config(
            paired=False,
            inference_granted=False,
            sync_granted=False,
            device_gen=0,
            account_id="",
            account_name="",
        )
        return {"ok": False, "paired": False, "code": code, "detail": message}
    data = resp.json()
    device = data.get("device") if isinstance(data.get("device"), dict) else {}
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    grants = device.get("grants") if isinstance(device.get("grants"), dict) else {}
    new_cfg = update_relay_config(
        paired=True,
        account_id=str(account.get("id") or cfg.account_id),
        account_name=str(account.get("name") or cfg.account_name),
        device_name=str(device.get("device_name") or cfg.device_name),
        device_gen=int(device.get("auth_gen") or cfg.device_gen),
        inference_granted=False,
        sync_granted=bool(grants.get("sync")),
    )
    return {
        "ok": True,
        "paired": True,
        "device": {
            "device_id": identity["device_id"],
            "device_name": new_cfg.device_name,
            "auth_gen": new_cfg.device_gen,
            "grants": {"sync": new_cfg.sync_granted, "inference": False},
        },
        "account": {"id": new_cfg.account_id, "name": new_cfg.account_name},
    }


def unpair_local() -> dict[str, Any]:
    """仅清除本机配对关系，固定设备身份保留；云端撤销需在账号侧执行。"""
    new_cfg = update_relay_config(
        paired=False,
        account_id="",
        account_name="",
        device_gen=0,
        inference_granted=False,
        sync_granted=False,
        paired_at=None,
    )
    return {
        "ok": True,
        "paired": False,
        "account": {"id": new_cfg.account_id, "name": new_cfg.account_name},
        "detail": "已清除本机配对关系；如需云端撤销设备请调用账号侧设备撤销接口",
    }
