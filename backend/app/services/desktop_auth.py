"""桌面管理端（local_admin）本机授权：环境令牌 + 进程内管理会话。

安全约束：
- 仅回环来源 + 有效桌面管理凭据（Header 令牌或已签发会话 Cookie）才授予 local_admin；
  绝不凭回环 IP 或前端自报头授予管理权限。
- 环境变量为空时 fail-closed（无人可成 local_admin）。
- 进程内只保存会话令牌的 SHA-256 哈希，不落明文。
"""
from __future__ import annotations

import hashlib
import os
import secrets
import threading
import urllib.parse

DESKTOP_ADMIN_TOKEN_ENV = "LEARNFLOW_DESKTOP_ADMIN_TOKEN"
DESKTOP_ADMIN_HEADER = "x-desktop-admin-token"
DESKTOP_ADMIN_COOKIE = "lf_desktop_admin"

_SESSION_LOCK = threading.Lock()
_DESKTOP_SESSIONS: set[str] = set()


def get_desktop_admin_token() -> str:
    """读取桌面管理令牌；未配置/空白返回空串（fail-closed）。"""
    return os.environ.get(DESKTOP_ADMIN_TOKEN_ENV, "").strip()


def verify_desktop_admin_token(token: str) -> bool:
    """常量时间校验桌面管理令牌；非 ASCII 或未配置一律拒绝。"""
    if not isinstance(token, str) or not token:
        return False
    if not token.isascii():
        return False
    expected = get_desktop_admin_token()
    if not expected or not expected.isascii():
        return False
    try:
        return secrets.compare_digest(token, expected)
    except Exception:  # noqa: BLE001
        return False


def _hash_session(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def issue_desktop_session() -> str:
    """签发新的桌面管理会话令牌，并仅保存其哈希。"""
    raw = f"lfd_{secrets.token_urlsafe(32)}"
    digest = _hash_session(raw)
    with _SESSION_LOCK:
        _DESKTOP_SESSIONS.add(digest)
    return raw


def is_valid_desktop_session(cookie_val: str) -> bool:
    if not isinstance(cookie_val, str) or not cookie_val:
        return False
    digest = _hash_session(cookie_val)
    with _SESSION_LOCK:
        return digest in _DESKTOP_SESSIONS


def reset_desktop_sessions() -> None:
    with _SESSION_LOCK:
        _DESKTOP_SESSIONS.clear()


def _get_header(scope, name: str) -> str:
    target = name.lower().encode("latin-1")
    for k, v in scope.get("headers", []):
        if k.lower() == target:
            return v.decode("latin-1")
    return ""


def _get_cookie(scope, name: str) -> str:
    prefix = name + "="
    for k, v in scope.get("headers", []):
        if k.lower() == b"cookie":
            for item in v.decode("latin-1").split(";"):
                item = item.strip()
                if item.startswith(prefix):
                    return urllib.parse.unquote(item[len(prefix):])
    return ""


def is_trusted_desktop_admin(scope, *, loopback: bool) -> bool:
    """回环来源且携带有效桌面管理 Header 令牌或有效会话 Cookie。"""
    if loopback is not True:
        return False
    header_token = _get_header(scope, DESKTOP_ADMIN_HEADER)
    if header_token and verify_desktop_admin_token(header_token):
        return True
    cookie_val = _get_cookie(scope, DESKTOP_ADMIN_COOKIE)
    if cookie_val and is_valid_desktop_session(cookie_val):
        return True
    return False


def has_invalid_desktop_admin_credential(scope, *, loopback: bool) -> bool:
    """提交了桌面管理 Header/Cookie 但未通过（含非回环提交）。"""
    if is_trusted_desktop_admin(scope, loopback=loopback):
        return False
    if _get_header(scope, DESKTOP_ADMIN_HEADER):
        return True
    if _get_cookie(scope, DESKTOP_ADMIN_COOKIE):
        return True
    return False
