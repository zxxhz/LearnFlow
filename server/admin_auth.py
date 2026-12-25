"""管理端认证原语：密码哈希、TOTP、恢复码、会话令牌、CSRF 与限速。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import secrets
import struct
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException, Request, status

from server.admin_db import admin_db
from server.config import settings

ADMIN_COOKIE_NAME = "lf_admin_session"
ADMIN_SESSION_HOURS = int(os.getenv("ADMIN_SESSION_HOURS", "12"))
PENDING_TTL_SECONDS = 600
MAX_PENDING_ATTEMPTS = 5
ISSUER_NAME = "LearnFlow Admin"


# ---------------- 密码 ----------------
def hash_password(password: str) -> str:
    """scrypt 加盐哈希，格式 scrypt$salt_b64$hash_b64。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32
    )
    s_b64 = base64.b64encode(salt).decode("ascii")
    d_b64 = base64.b64encode(digest).decode("ascii")
    return f"scrypt${s_b64}${d_b64}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, s_b64, d_b64 = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(s_b64.encode("ascii"))
        expected = base64.b64decode(d_b64.encode("ascii"))
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32
        )
        return hmac.compare_digest(actual, expected)
    except Exception:  # noqa: BLE001
        return False


# ---------------- TOTP (RFC 6238) ----------------
def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _b32decode(secret: str) -> bytes:
    cleaned = secret.strip().replace(" ", "").upper()
    pad = (-len(cleaned)) % 8
    return base64.b32decode(cleaned + "=" * pad, casefold=True)


def totp_code(secret: str, counter: Optional[int] = None, digits: int = 6, period: int = 30) -> str:
    if counter is None:
        counter = int(time.time() // period)
    key = _b32decode(secret)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    code_int = binary % (10**digits)
    return str(code_int).zfill(digits)


def verify_totp(secret: str, code: str, window: int = 1, period: int = 30) -> bool:
    if not secret:
        return False
    raw = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(raw) != 6:
        return False
    counter = int(time.time() // period)
    for delta in range(-window, window + 1):
        expected = totp_code(secret, counter + delta, period=period)
        if hmac.compare_digest(expected, raw):
            return True
    return False


def build_otpauth_uri(secret: str, username: str, issuer: str = ISSUER_NAME) -> str:
    label = urllib.parse.quote(f"{issuer}:{username}")
    params = urllib.parse.urlencode(
        {
            "secret": secret,
            "issuer": issuer,
            "algorithm": "SHA1",
            "digits": "6",
            "period": "30",
        }
    )
    return f"otpauth://totp/{label}?{params}"


def make_qr_data_uri(data: str) -> str:
    """尽量生成二维码 data URI；未安装 segno 时返回空串，前端仍展示密钥与 otpauth URI。"""
    try:
        import segno  # type: ignore

        qr = segno.make(data, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=5, border=2, xmldecl=False)
        return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:  # noqa: BLE001
        return ""


# ---------------- 恢复码 ----------------
def _canon_recovery(code: str) -> str:
    return "".join(ch for ch in str(code).strip().upper() if ch.isalnum())


def _recovery_hash(code: str) -> str:
    return hashlib.sha256(_canon_recovery(code).encode("utf-8")).hexdigest()


def generate_recovery_codes(count: int = 8) -> tuple[list[str], str]:
    """返回 (明文恢复码列表, 存库的哈希 JSON)。明文只返回一次。"""
    plain: list[str] = []
    hashed: list[str] = []
    for _ in range(count):
        raw = secrets.token_hex(5).upper()
        code = f"{raw[:5]}-{raw[5:]}"
        plain.append(code)
        hashed.append(_recovery_hash(code))
    return plain, json.dumps(hashed)


def verify_recovery_code(code: str, stored_json: str) -> tuple[bool, str]:
    """校验并消费一个恢复码；成功返回 (True, 剩余哈希 JSON)。"""
    try:
        hashes = json.loads(stored_json or "[]")
        if not isinstance(hashes, list):
            hashes = []
    except Exception:  # noqa: BLE001
        hashes = []
    target = _recovery_hash(code)
    matched_idx = -1
    for idx, h in enumerate(hashes):
        if isinstance(h, str) and hmac.compare_digest(h, target):
            matched_idx = idx
            break
    if matched_idx < 0:
        return False, stored_json
    hashes.pop(matched_idx)
    return True, json.dumps(hashes)


# ---------------- 会话 / CSRF ----------------
def new_session_tokens() -> tuple[str, str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_session_token(raw), secrets.token_urlsafe(24)


def hash_session_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_pending_token() -> str:
    return secrets.token_urlsafe(28)


def hash_pending_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def session_expiry_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=ADMIN_SESSION_HOURS)).isoformat()


def is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def client_ip_of(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host)
    return "unknown"


# ---------------- 首次启动初始化码 ----------------
def setup_token_path() -> Path:
    return settings.data_dir / "admin_setup_token.txt"


def ensure_setup_token() -> str:
    env_token = (os.getenv("ADMIN_SETUP_TOKEN") or "").strip()
    if env_token:
        return env_token
    path = setup_token_path()
    try:
        if path.exists():
            val = path.read_text(encoding="utf-8").strip()
            if val:
                return val
    except Exception:  # noqa: BLE001
        pass
    token = secrets.token_urlsafe(18)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    return token


def clear_setup_token_file() -> None:
    try:
        path = setup_token_path()
        if path.exists():
            path.unlink()
    except Exception:  # noqa: BLE001
        pass


# ---------------- 登录限速 ----------------
class AdminRateLimiter:
    """按 (范围, IP, 账号) 限制失败次数。"""

    def __init__(self, max_failures: int = 8, window_seconds: float = 300.0):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, q: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while q and q[0] < cutoff:
            q.popleft()

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._failures.get(key)
            if not q:
                return False
            self._prune(q, now)
            if not q:
                self._failures.pop(key, None)
                return False
            return len(q) >= self.max_failures

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._failures) >= 4096 and key not in self._failures:
                oldest = next(iter(self._failures))
                self._failures.pop(oldest, None)
            q = self._failures.setdefault(key, deque())
            self._prune(q, now)
            q.append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._failures.clear()


admin_rate_limiter = AdminRateLimiter()


# ---------------- FastAPI 依赖 ----------------
def check_same_origin(request: Request) -> None:
    """若请求携带 Origin，则必须与当前 Host 同源。"""
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return
    try:
        parsed = urllib.parse.urlsplit(origin)
        origin_host = parsed.netloc.lower()
        req_host = (request.headers.get("host") or "").lower()
        if not origin_host or not req_host or origin_host != req_host:
            raise HTTPException(status_code=403, detail="跨源请求被拒绝")
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=403, detail="跨源请求被拒绝")


def get_optional_admin_session(request: Request) -> Optional[dict[str, Any]]:
    raw = request.cookies.get(ADMIN_COOKIE_NAME)
    if not raw:
        return None
    return admin_db.get_session(hash_session_token(raw))


async def require_admin(request: Request) -> dict[str, Any]:
    """管理端会话依赖；写操作额外校验 CSRF 头与同源。"""
    sess = get_optional_admin_session(request)
    if not sess:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="管理员未登录或会话已过期",
        )
    if request.method.upper() not in ("GET", "HEAD", "OPTIONS"):
        csrf = request.headers.get("x-csrf-token") or ""
        if not csrf or not hmac.compare_digest(csrf, sess["csrf_token"]):
            raise HTTPException(status_code=403, detail="CSRF 校验失败，请刷新管理页面")
        check_same_origin(request)
    request.state.admin = sess
    return sess
