"""固定设备身份（device_id + 设备密钥）持久化。

设备身份首次创建后固定复用；密钥复用既有 secretbox（Windows 用户级 DPAPI）
加密落盘，不随中转配置导出，也不在状态接口中回传明文。
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.secretbox import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

DEVICE_IDENTITY_FILENAME = "device_identity.json"
_IDENTITY_LOCK = threading.Lock()


def device_identity_path() -> Path:
    return settings.data_dir / DEVICE_IDENTITY_FILENAME


def _write_identity(payload: dict[str, Any]) -> None:
    path = device_identity_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _new_identity() -> dict[str, Any]:
    from app.models.base import utcnow_iso

    raw_secret = "lfdv_" + secrets.token_urlsafe(32)
    device_id = "dev_" + secrets.token_hex(12)
    stored = {
        "device_id": device_id,
        "device_secret": encrypt_secret(raw_secret),
        "created_at": utcnow_iso(),
    }
    _write_identity(stored)
    return {
        "device_id": device_id,
        "device_secret": raw_secret,
        "created_at": stored["created_at"],
    }


def load_or_create_device_identity() -> dict[str, Any]:
    """读取固定设备身份；首次使用或文件损坏时创建新的固定身份。"""
    with _IDENTITY_LOCK:
        path = device_identity_path()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                device_id = str(data.get("device_id") or "").strip()
                encrypted = str(data.get("device_secret") or "")
                secret = decrypt_secret(encrypted) if encrypted else ""
                if device_id and secret and secret.startswith("lfdv_"):
                    return {
                        "device_id": device_id,
                        "device_secret": secret,
                        "created_at": str(data.get("created_at") or ""),
                    }
                logger.warning("设备身份文件内容无效，将重新生成固定设备身份")
            except Exception:  # noqa: BLE001
                logger.warning("读取设备身份文件失败，将重新生成固定设备身份", exc_info=True)
        return _new_identity()


def device_identity_public() -> dict[str, str]:
    identity = load_or_create_device_identity()
    return {
        "device_id": str(identity["device_id"]),
        "created_at": str(identity.get("created_at") or ""),
    }
