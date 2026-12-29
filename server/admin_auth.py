"""管理端认证原语：密码哈希、TOTP、恢复码、会话令牌、CSRF 与限速。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import secrets
import struct
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException, Request, status

from server.admin_db import admin_db
from server.auth import FailureRateLimiter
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


_DUMMY_LOCK = threading.Lock()
_DUMMY_PASSWORD_HASH: Optional[str] = None


def _get_dummy_password_hash() -> str:
    global _DUMMY_PASSWORD_HASH
    with _DUMMY_LOCK:
        if _DUMMY_PASSWORD_HASH is None:
            _DUMMY_PASSWORD_HASH = hash_password("learnflow-dummy-constant-time-check")
        return _DUMMY_PASSWORD_HASH


def verify_password_constant_time(password: str, stored: Optional[str]) -> bool:
    """恒定耗时密码校验：账号不存在时同样跑一遍 scrypt，避免时间侧信道枚举用户名。"""
    if not stored:
        verify_password(password, _get_dummy_password_hash())
        return False
    return verify_password(password, stored)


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


RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_recovery_codes(count: int = 8) -> tuple[list[str], str]:
    """返回 (明文恢复码列表, 存库的哈希 JSON)。明文只返回一次。

    新生成恢复码为 12 位无歧义字符（XXXX-XXXX-XXXX，60 bit 熵）；
    校验侧通过 _canon_recovery 自动向后兼容旧版 10 位 XXXXX-XXXXX 哈希。
    """
    plain: list[str] = []
    hashed: list[str] = []
    for _ in range(count):
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(12))
        code = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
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


def _is_trusted_proxy_peer(peer_host: str) -> bool:
    try:
        addr = ipaddress.ip_address(peer_host)
        return addr.is_loopback or addr.is_private
    except ValueError:
        return False


def _parse_valid_ip(raw: str) -> Optional[str]:
    cand = (raw or "").strip()
    if not cand:
        return None
    try:
        return str(ipaddress.ip_address(cand))
    except ValueError:
        return None


def client_ip_of(request: Request) -> str:
    peer = str(request.client.host) if request.client and request.client.host else "unknown"
    trust_env = (os.getenv("TRUST_PROXY_HEADERS") or "").strip().lower()
    if trust_env in ("1", "true", "yes") and _is_trusted_proxy_peer(peer):
        real_ip = _parse_valid_ip(request.headers.get("x-real-ip") or "")
        if real_ip:
            return real_ip
        xff = request.headers.get("x-forwarded-for") or ""
        if xff:
            first = _parse_valid_ip(xff.split(",")[0])
            if first:
                return first
    return peer


# ---------------- 首次启动初始化码 ----------------
# 初始化码仅保存在进程内存中，不写入任何磁盘文件；未设置 ADMIN_SETUP_TOKEN 时
# 同一进程内多次调用返回同一个 token，重启后重新生成并只在启动日志中输出。
_setup_token_lock = threading.Lock()
_setup_token_cache: dict[str, str] = {}


def ensure_setup_token() -> str:
    """返回首次初始化码：优先环境变量，否则按当前 data_dir 生成并缓存在内存中。"""
    env_token = (os.getenv("ADMIN_SETUP_TOKEN") or "").strip()
    if env_token:
        return env_token
    cache_key = str(settings.data_dir)
    with _setup_token_lock:
        token = _setup_token_cache.get(cache_key)
        if not token:
            token = secrets.token_urlsafe(18)
            _setup_token_cache[cache_key] = token
        return token


def clear_setup_token_cache() -> None:
    """清除进程内缓存的初始化码（管理员初始化完成或测试隔离清理时调用）。"""
    with _setup_token_lock:
        _setup_token_cache.clear()


# ---------------- 登录防爆破持久化守卫 ----------------
LOCKOUT_POLICIES: dict[str, dict[str, Any]] = {
    "login_ip_user": {
        "decay_seconds": 1800.0,
        "tiers": ((5, 60), (8, 300), (12, 900), (15, 3600)),
    },
    "login_account": {
        "decay_seconds": 3600.0,
        "tiers": ((10, 300), (15, 900), (20, 3600)),
    },
    "login_ip": {
        "decay_seconds": 1800.0,
        "tiers": ((15, 300), (30, 1800)),
    },
    "totp_ip_admin": {
        "decay_seconds": 1800.0,
        "tiers": ((5, 300), (8, 900), (12, 3600)),
    },
    "totp_account": {
        "decay_seconds": 3600.0,
        "tiers": ((8, 300), (12, 900), (16, 3600)),
    },
    "setup_ip": {
        "decay_seconds": 1800.0,
        "tiers": ((5, 300), (10, 1800)),
    },
    "sensitive_admin": {
        "decay_seconds": 1800.0,
        "tiers": ((5, 300), (10, 900)),
    },
}


def format_wait_zh(seconds: int) -> str:
    s = max(1, int(seconds))
    if s < 60:
        return f"{s} 秒"
    if s < 3600:
        m, rem = divmod(s, 60)
        return f"{m} 分钟" if rem == 0 else f"{m} 分 {rem} 秒"
    h, rem = divmod(s, 3600)
    m = rem // 60
    return f"{h} 小时" if m == 0 else f"{h} 小时 {m} 分钟"


class PersistentLoginGuard:
    """持久化到 admin.db 的多维度阶梯式防爆破守卫。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._op_count = 0

    def _maybe_purge(self, now: float) -> None:
        self._op_count += 1
        if self._op_count >= 200:
            self._op_count = 0
            admin_db.purge_expired_login_guards(now - 7200.0)

    def check_keys(self, keys: list[tuple[str, str]]) -> int:
        now = time.time()
        max_retry = 0
        with self._lock:
            for guard_key, _policy_name in keys:
                rec = admin_db.get_login_guard(guard_key)
                if not rec:
                    continue
                locked_until = float(rec.get("locked_until") or 0.0)
                if locked_until > now:
                    retry = int(math.ceil(locked_until - now))
                    if retry > max_retry:
                        max_retry = retry
        return max_retry

    def record_failure(self, keys: list[tuple[str, str]]) -> dict[str, Any]:
        now = time.time()
        max_retry = 0
        min_remaining: Optional[int] = None
        with self._lock:
            self._maybe_purge(now)
            for guard_key, policy_name in keys:
                policy = LOCKOUT_POLICIES[policy_name]
                decay = float(policy["decay_seconds"])
                tiers: tuple[tuple[int, int], ...] = policy["tiers"]

                rec = admin_db.get_login_guard(guard_key)
                if (
                    not rec
                    or (
                        float(rec["locked_until"]) <= now
                        and (now - float(rec["last_failed_at"])) > decay
                    )
                ):
                    failures = 1
                    first_failed_at = now
                else:
                    failures = int(rec["failures"]) + 1
                    first_failed_at = float(rec["first_failed_at"]) or now

                lock_secs = 0
                for threshold, secs in tiers:
                    if failures >= threshold:
                        lock_secs = secs
                locked_until = now + lock_secs if lock_secs > 0 else 0.0
                if lock_secs > 0 and lock_secs > max_retry:
                    max_retry = lock_secs

                first_threshold = tiers[0][0]
                if failures < first_threshold:
                    rem = first_threshold - failures
                    if min_remaining is None or rem < min_remaining:
                        min_remaining = rem
                else:
                    min_remaining = 0

                admin_db.upsert_login_guard(
                    guard_key=guard_key,
                    failures=failures,
                    first_failed_at=first_failed_at,
                    last_failed_at=now,
                    locked_until=locked_until,
                )
        return {
            "locked": max_retry > 0,
            "retry_after": int(max_retry),
            "remaining_until_lock": 0 if max_retry > 0 else (min_remaining or 0),
        }

    def reset_keys(self, keys: list[str]) -> None:
        with self._lock:
            for guard_key in keys:
                admin_db.delete_login_guard(guard_key)

    def clear(self, prefix: str = "") -> int:
        with self._lock:
            return admin_db.clear_login_guards(prefix=prefix)

    def clear_for_admin(self, username: str = "", admin_id: Optional[int] = None) -> int:
        patterns: list[str] = []
        uname = (username or "").strip().lower()
        if uname:
            patterns.append(f"login:acct:{uname}")
            patterns.append(f"login:ip_user:%:{uname}")
        if admin_id is not None:
            patterns.append(f"totp:acct:{int(admin_id)}")
            patterns.append(f"totp:ip_admin:%:{int(admin_id)}")
            patterns.append(f"sensitive:{int(admin_id)}")
        if not patterns:
            return 0
        with self._lock:
            return admin_db.clear_login_guards_matching(patterns)

    # 兼容旧调用接口
    def is_blocked(self, guard_key: str) -> bool:
        return self.check_keys([(guard_key, "login_ip_user")]) > 0

    def reset(self, guard_key: str) -> None:
        self.reset_keys([guard_key])


admin_login_guard = PersistentLoginGuard()
admin_rate_limiter = admin_login_guard


# ---------------- FastAPI 依赖 ----------------
def get_optional_admin_session(request: Request) -> Optional[dict[str, Any]]:
    raw = request.cookies.get(ADMIN_COOKIE_NAME)
    if not raw:
        return None
    return admin_db.get_session(hash_session_token(raw))


async def require_admin(request: Request) -> dict[str, Any]:
    """管理端会话依赖；写操作额外校验 CSRF 头。"""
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
    request.state.admin = sess
    return sess
