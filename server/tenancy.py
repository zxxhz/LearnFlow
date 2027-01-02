"""请求级租户上下文与租户目录统计/清理工具。

- 每个 API 用户拥有一份独立学习库：data/users/<user_id>/learnflow.db 与受管 files/ 目录。
- 认证中间件把当前用户写入 ContextVar，业务层统一通过 LearningWorkspace 访问。
"""
from __future__ import annotations

from contextvars import ContextVar, Token
import logging
import shutil
from pathlib import Path
from typing import Any, Optional

from server.config import settings

logger = logging.getLogger("server.tenancy")

_current_auth: ContextVar[Optional[dict[str, Any]]] = ContextVar("lf_current_auth", default=None)


def set_current_auth(auth: dict[str, Any]) -> Token:
    return _current_auth.set(auth)


def reset_current_auth(token: Token) -> None:
    try:
        _current_auth.reset(token)
    except Exception:  # noqa: BLE001
        _current_auth.set(None)


def get_current_auth() -> Optional[dict[str, Any]]:
    return _current_auth.get()


def get_current_user_id() -> Optional[str]:
    auth = _current_auth.get()
    if isinstance(auth, dict):
        uid = auth.get("user_id")
        if uid:
            return str(uid)
    return None


def get_tenants_root() -> Path:
    return (settings.data_dir / "users").resolve()


def get_tenant_storage_bytes(user_id: str) -> int:
    """统计指定用户租户 learnflow.db（含 WAL/SHM）与 files/ 磁盘占用。"""
    safe = "".join(ch for ch in str(user_id) if ch.isalnum() or ch in ("-", "_"))
    if not safe:
        return 0
    tenant_dir = get_tenants_root() / safe
    db_path = tenant_dir / "learnflow.db"
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        try:
            if candidate.is_file():
                total += candidate.stat().st_size
        except OSError:
            continue
    files_dir = tenant_dir / "files"
    if files_dir.is_dir():
        try:
            for path in files_dir.rglob("*"):
                try:
                    if path.is_file():
                        total += path.stat().st_size
                except OSError:
                    continue
        except OSError:
            pass
    return total


def delete_tenant_storage(user_id: str) -> bool:
    """移除指定用户的租户目录；调用方必须先通过 tenant_engine_pool.close_tenant 释放连接。"""
    safe = "".join(ch for ch in str(user_id) if ch.isalnum() or ch in ("-", "_"))
    if not safe:
        return False
    tenants_root = get_tenants_root()
    tenant_dir = (tenants_root / safe).resolve()
    try:
        tenant_dir.relative_to(tenants_root)
    except ValueError:
        return False
    if tenant_dir == tenants_root or not tenant_dir.exists():
        return False
    shutil.rmtree(tenant_dir)
    return True


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "******"
    return f"{key[:3]}****{key[-4:]}"
