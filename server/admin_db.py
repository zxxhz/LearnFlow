"""管理端持久化数据库。

独立于租户学习数据：保存管理员账号、管理会话、待验证登录/绑定状态、
API 用户（每个用户绑定一把访问 key）、站点备案配置与审计日志。

注意：用户自己的云端大模型配置与 AI 用量存放在各自的租户库中，
本库与管理员接口不读取、不展示这些数据。
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
import uuid

from server.config import settings

logger = logging.getLogger("server.admin_db")

DEFAULT_SITE_SETTINGS: dict[str, str] = {
    "icp_number": "",
    "icp_url": "https://beian.miit.gov.cn/",
    "police_number": "",
    "police_url": "https://beian.mps.gov.cn/",
    "show_app_entry": "0",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_api_key(key: str) -> str:
    """API key 只存 SHA-256 哈希；key 本身为高熵随机串。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_api_key() -> str:
    """生成默认随机访问 key：lfk_ + 32 字节 urlsafe base64。"""
    return "lfk_" + secrets.token_urlsafe(32)


def make_key_prefix(key: str) -> str:
    """后台列表展示用的掩码前缀/尾缀，绝不包含完整 key。"""
    if len(key) <= 10:
        return "******"
    return f"{key[:5]}…{key[-4:]}"


class AdminDatabase:
    """管理端 SQLite 存储（WAL，连接按操作短开短关）。"""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or (settings.data_dir / "admin.db")
        self._site_cache: Optional[dict[str, str]] = None
        self._site_lock = threading.Lock()
        self._touch_lock = threading.Lock()
        self._last_touch: dict[str, float] = {}

    @contextmanager
    def _get_connection(self):
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def init_db_sync(self) -> None:
        with self._get_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS admins (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    totp_secret TEXT NOT NULL DEFAULT '',
                    totp_enabled INTEGER NOT NULL DEFAULT 0,
                    recovery_codes TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    last_login_at TEXT
                );

                CREATE TABLE IF NOT EXISTS admin_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_hash TEXT NOT NULL UNIQUE,
                    admin_id INTEGER NOT NULL,
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    ip TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_admin_sessions_admin ON admin_sessions(admin_id);

                CREATE TABLE IF NOT EXISTS pending_auth (
                    token_hash TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    admin_id INTEGER,
                    secret TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS api_users (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    key_hash TEXT NOT NULL UNIQUE,
                    key_prefix TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    key_created_at TEXT NOT NULL,
                    last_used_at TEXT,
                    last_used_ip TEXT NOT NULL DEFAULT '',
                    rotated_at TEXT,
                    session_gen INTEGER NOT NULL DEFAULT 1,
                    deleting INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_api_users_key_hash ON api_users(key_hash);

                CREATE TABLE IF NOT EXISTS user_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_hash TEXT NOT NULL UNIQUE,
                    user_id TEXT NOT NULL,
                    session_gen INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    revoked_at TEXT,
                    ip TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions(user_id);

                CREATE TABLE IF NOT EXISTS paired_devices (
                    device_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    device_name TEXT NOT NULL DEFAULT '',
                    secret_hash TEXT NOT NULL,
                    auth_gen INTEGER NOT NULL DEFAULT 1,
                    sync_granted INTEGER NOT NULL DEFAULT 0,
                    inference_granted INTEGER NOT NULL DEFAULT 0,
                    account_session_gen INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    paired_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    last_seen_ip TEXT NOT NULL DEFAULT '',
                    revoked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_paired_devices_user ON paired_devices(user_id);

                CREATE TABLE IF NOT EXISTS device_pairing_codes (
                    code_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT,
                    claimed_device_id TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_device_pairing_codes_user ON device_pairing_codes(user_id);

                CREATE TABLE IF NOT EXISTS site_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    admin_username TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    ip TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS admin_login_guards (
                    guard_key TEXT PRIMARY KEY,
                    failures INTEGER NOT NULL DEFAULT 0,
                    first_failed_at REAL NOT NULL DEFAULT 0,
                    last_failed_at REAL NOT NULL DEFAULT 0,
                    locked_until REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS deletion_manifest (
                    user_id TEXT PRIMARY KEY,
                    user_name TEXT NOT NULL DEFAULT '',
                    deleted_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tenant_upgrade_failures (
                    user_id TEXT PRIMARY KEY,
                    failed_at TEXT NOT NULL,
                    from_version TEXT NOT NULL DEFAULT '',
                    target_version TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    backup_path TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # 老库幂等补列（SQLite CREATE TABLE IF NOT EXISTS 不会为既有表追加新列）
            for alter_sql in (
                "ALTER TABLE api_users ADD COLUMN session_gen INTEGER NOT NULL DEFAULT 1",
                "ALTER TABLE api_users ADD COLUMN deleting INTEGER NOT NULL DEFAULT 0",
            ):
                try:
                    conn.execute(alter_sql)
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
        self.reload_cache()

    def reload_cache(self) -> None:
        with self._site_lock:
            self._site_cache = None

    # ---------------- 管理员 ----------------
    def count_admins(self) -> int:
        with self._get_connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM admins").fetchone()
            return int(row["c"] if row else 0)

    def has_admin(self) -> bool:
        return self.count_admins() > 0

    def _admin_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "username": row["username"],
            "password_hash": row["password_hash"],
            "totp_secret": row["totp_secret"],
            "totp_enabled": bool(row["totp_enabled"]),
            "recovery_codes": row["recovery_codes"],
            "created_at": row["created_at"],
            "last_login_at": row["last_login_at"],
        }

    def get_admin_by_username(self, username: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM admins WHERE username = ?", (username,)
            ).fetchone()
            return self._admin_dict(row) if row else None

    def get_admin_by_id(self, admin_id: int) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM admins WHERE id = ?", (admin_id,)).fetchone()
            return self._admin_dict(row) if row else None

    def create_admin(self, username: str, password_hash: str) -> int:
        with self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO admins (username, password_hash, created_at) VALUES (?, ?, ?)",
                (username, password_hash, now_iso()),
            )
            return int(cur.lastrowid)

    def update_admin_password(self, admin_id: int, password_hash: str) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE admins SET password_hash = ? WHERE id = ?", (password_hash, admin_id)
            )

    def update_admin_totp(
        self,
        admin_id: int,
        totp_secret: str,
        totp_enabled: bool,
        recovery_codes: str,
    ) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE admins SET totp_secret = ?, totp_enabled = ?, recovery_codes = ? WHERE id = ?",
                (totp_secret, 1 if totp_enabled else 0, recovery_codes, admin_id),
            )

    def update_admin_recovery_codes(self, admin_id: int, recovery_codes: str) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE admins SET recovery_codes = ? WHERE id = ?", (recovery_codes, admin_id)
            )

    def reset_admin_2fa(self, admin_id: int) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE admins SET totp_secret = '', totp_enabled = 0, recovery_codes = '[]' WHERE id = ?",
                (admin_id,),
            )

    def mark_admin_login(self, admin_id: int) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE admins SET last_login_at = ? WHERE id = ?", (now_iso(), admin_id)
            )

    # ---------------- 会话 ----------------
    def create_session(
        self,
        session_hash: str,
        admin_id: int,
        csrf_token: str,
        expires_at: str,
        ip: str,
        user_agent: str,
    ) -> None:
        now = now_iso()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO admin_sessions "
                "(session_hash, admin_id, csrf_token, created_at, expires_at, last_seen_at, ip, user_agent) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_hash, admin_id, csrf_token, now, expires_at, now, ip[:128], user_agent[:300]),
            )

    def get_session(self, session_hash: str) -> Optional[dict[str, Any]]:
        now = now_iso()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT s.*, a.username AS admin_username "
                "FROM admin_sessions s JOIN admins a ON a.id = s.admin_id "
                "WHERE s.session_hash = ?",
                (session_hash,),
            ).fetchone()
            if not row:
                return None
            if str(row["expires_at"]) <= now:
                conn.execute("DELETE FROM admin_sessions WHERE id = ?", (row["id"],))
                return None
            conn.execute(
                "UPDATE admin_sessions SET last_seen_at = ? WHERE id = ?", (now, row["id"])
            )
            return {
                "id": row["id"],
                "session_hash": row["session_hash"],
                "admin_id": row["admin_id"],
                "admin_username": row["admin_username"],
                "csrf_token": row["csrf_token"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "last_seen_at": now,
                "ip": row["ip"],
                "user_agent": row["user_agent"],
            }

    def delete_session(self, session_hash: str) -> None:
        with self._get_connection() as conn:
            conn.execute("DELETE FROM admin_sessions WHERE session_hash = ?", (session_hash,))

    def delete_admin_sessions(self, admin_id: int, keep_session_hash: Optional[str] = None) -> None:
        with self._get_connection() as conn:
            if keep_session_hash:
                conn.execute(
                    "DELETE FROM admin_sessions WHERE admin_id = ? AND session_hash != ?",
                    (admin_id, keep_session_hash),
                )
            else:
                conn.execute("DELETE FROM admin_sessions WHERE admin_id = ?", (admin_id,))

    def purge_expired_sessions(self) -> None:
        with self._get_connection() as conn:
            conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now_iso(),))

    def list_admin_sessions(self, admin_id: int) -> list[dict[str, Any]]:
        now = now_iso()
        with self._get_connection() as conn:
            conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
            rows = conn.execute(
                "SELECT id, session_hash, created_at, expires_at, last_seen_at, ip, user_agent "
                "FROM admin_sessions WHERE admin_id = ? "
                "ORDER BY COALESCE(last_seen_at, created_at) DESC, created_at DESC",
                (admin_id,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "session_hash": r["session_hash"],
                    "created_at": r["created_at"],
                    "expires_at": r["expires_at"],
                    "last_seen_at": r["last_seen_at"] or r["created_at"],
                    "ip": r["ip"],
                    "user_agent": r["user_agent"],
                }
                for r in rows
            ]

    def delete_admin_session_by_id(self, admin_id: int, session_id: int) -> bool:
        with self._get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM admin_sessions WHERE admin_id = ? AND id = ?",
                (admin_id, session_id),
            )
            return cur.rowcount > 0

    # ---------------- 待验证状态（登录第二步 / 首次 setup / 2FA 绑定） ----------------
    def create_pending(
        self,
        token_hash: str,
        kind: str,
        admin_id: Optional[int] = None,
        secret: str = "",
        payload: str = "{}",
        ttl_seconds: int = 600,
    ) -> None:
        now = datetime.now(timezone.utc)
        expires = datetime.fromtimestamp(now.timestamp() + ttl_seconds, timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO pending_auth "
                "(token_hash, kind, admin_id, secret, payload, created_at, expires_at, attempts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                (token_hash, kind, admin_id, secret, payload, now.isoformat(), expires),
            )

    def get_pending(self, token_hash: str) -> Optional[dict[str, Any]]:
        now = now_iso()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM pending_auth WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if not row:
                return None
            if str(row["expires_at"]) <= now:
                conn.execute("DELETE FROM pending_auth WHERE token_hash = ?", (token_hash,))
                return None
            return {
                "token_hash": row["token_hash"],
                "kind": row["kind"],
                "admin_id": row["admin_id"],
                "secret": row["secret"],
                "payload": row["payload"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "attempts": int(row["attempts"] or 0),
            }

    def update_pending_secret(self, token_hash: str, secret: str) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE pending_auth SET secret = ?, attempts = 0 WHERE token_hash = ?",
                (secret, token_hash),
            )

    def bump_pending_attempt(self, token_hash: str) -> int:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE pending_auth SET attempts = attempts + 1 WHERE token_hash = ?",
                (token_hash,),
            )
            row = conn.execute(
                "SELECT attempts FROM pending_auth WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            return int(row["attempts"]) if row else 0

    def delete_pending(self, token_hash: str) -> None:
        with self._get_connection() as conn:
            conn.execute("DELETE FROM pending_auth WHERE token_hash = ?", (token_hash,))

    # ---------------- API 用户与 Key ----------------
    def _user_public(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "id": row["id"],
            "name": row["name"],
            "note": row["note"],
            "key_prefix": row["key_prefix"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "key_created_at": row["key_created_at"],
            "last_used_at": row["last_used_at"],
            "last_used_ip": row["last_used_ip"],
            "rotated_at": row["rotated_at"],
            "session_gen": int(row["session_gen"]) if "session_gen" in keys and row["session_gen"] is not None else 1,
            "deleting": bool(row["deleting"]) if "deleting" in keys else False,
        }

    def list_api_users(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM api_users ORDER BY created_at DESC"
            ).fetchall()
            return [self._user_public(r) for r in rows]

    def get_api_user_by_id(self, user_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM api_users WHERE id = ?", (user_id,)).fetchone()
            return self._user_public(row) if row else None

    def get_api_user_by_key(self, key: str) -> Optional[dict[str, Any]]:
        """按 API key 查用户；返回内部字段（含 id/enabled/name），不返回 key_hash。"""
        if not key:
            return None
        key_hash = hash_api_key(key)
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM api_users WHERE key_hash = ?", (key_hash,)
            ).fetchone()
            if not row:
                return None
            keys = row.keys()
            return {
                "id": row["id"],
                "name": row["name"],
                "note": row["note"],
                "enabled": bool(row["enabled"]),
                "key_prefix": row["key_prefix"],
                "created_at": row["created_at"],
                "key_created_at": row["key_created_at"],
                "last_used_at": row["last_used_at"],
                "session_gen": int(row["session_gen"]) if "session_gen" in keys and row["session_gen"] is not None else 1,
                "deleting": bool(row["deleting"]) if "deleting" in keys else False,
            }

    def key_hash_exists(self, key_hash: str) -> bool:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM api_users WHERE key_hash = ?", (key_hash,)
            ).fetchone()
            return row is not None

    def create_api_user(
        self, name: str, note: str, key_hash: str, key_prefix: str
    ) -> dict[str, Any]:
        user_id = uuid.uuid4().hex
        now = now_iso()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO api_users "
                "(id, name, note, key_hash, key_prefix, enabled, created_at, key_created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                (user_id, name, note, key_hash, key_prefix, now, now),
            )
        return self.get_api_user_by_id(user_id) or {}

    def update_api_user(
        self, user_id: str, name: Optional[str] = None, note: Optional[str] = None, enabled: Optional[bool] = None
    ) -> Optional[dict[str, Any]]:
        fields: list[str] = []
        values: list[Any] = []
        if name is not None:
            fields.append("name = ?")
            values.append(name)
        if note is not None:
            fields.append("note = ?")
            values.append(note)
        if enabled is not None:
            fields.append("enabled = ?")
            values.append(1 if enabled else 0)
        with self._get_connection() as conn:
            if enabled is False:
                # 禁用与撤销会话必须同一事务完成
                fields.append("session_gen = session_gen + 1")
                values.append(user_id)
                conn.execute(
                    f"UPDATE api_users SET {', '.join(fields)} WHERE id = ?", values
                )
                now = now_iso()
                conn.execute(
                    "UPDATE user_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                    (now, user_id),
                )
            elif fields:
                values.append(user_id)
                conn.execute(
                    f"UPDATE api_users SET {', '.join(fields)} WHERE id = ?", values
                )
        return self.get_api_user_by_id(user_id)

    def rotate_api_key(self, user_id: str, key_hash: str, key_prefix: str) -> Optional[dict[str, Any]]:
        now = now_iso()
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE api_users SET key_hash = ?, key_prefix = ?, key_created_at = ?, rotated_at = ?, "
                "session_gen = session_gen + 1 WHERE id = ?",
                (key_hash, key_prefix, now, now, user_id),
            )
            conn.execute(
                "UPDATE user_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now, user_id),
            )
        self._last_touch.pop(user_id, None)
        return self.get_api_user_by_id(user_id)

    # ---------------- 用户会话（HttpOnly 不透明 Cookie + session_gen 撤销） ----------------
    def create_user_session(
        self,
        user_id: str,
        session_gen: int,
        ip: str = "",
        user_agent: str = "",
        ttl_seconds: int = 2592000,
    ) -> str:
        raw = "lfs_" + secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        expires = datetime.fromtimestamp(now.timestamp() + int(ttl_seconds), timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO user_sessions "
                "(session_hash, user_id, session_gen, created_at, expires_at, last_seen_at, revoked_at, ip, user_agent) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                (
                    hash_api_key(raw),
                    user_id,
                    int(session_gen),
                    now.isoformat(),
                    expires,
                    now.isoformat(),
                    (ip or "")[:128],
                    (user_agent or "")[:300],
                ),
            )
        return raw

    def get_active_user_session(self, raw_token: str) -> Optional[dict[str, Any]]:
        if not raw_token:
            return None
        token_hash = hash_api_key(raw_token)
        now = now_iso()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT s.*, u.name AS user_name, u.enabled AS user_enabled, u.deleting AS user_deleting, "
                "u.session_gen AS user_session_gen "
                "FROM user_sessions s JOIN api_users u ON u.id = s.user_id "
                "WHERE s.session_hash = ?",
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            if row["revoked_at"] is not None:
                return None
            if str(row["expires_at"]) <= now:
                return None
            if not bool(row["user_enabled"]):
                return None
            if bool(row["user_deleting"]):
                return None
            if int(row["session_gen"]) != int(row["user_session_gen"]):
                return None
            conn.execute(
                "UPDATE user_sessions SET last_seen_at = ? WHERE id = ?", (now, row["id"])
            )
            return {
                "session_id": int(row["id"]),
                "user_id": str(row["user_id"]),
                "user_name": str(row["user_name"] or ""),
                "session_gen": int(row["session_gen"]),
                "expires_at": str(row["expires_at"]),
            }

    def revoke_user_session(self, raw_token: str) -> bool:
        if not raw_token:
            return False
        token_hash = hash_api_key(raw_token)
        with self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE user_sessions SET revoked_at = ? WHERE session_hash = ? AND revoked_at IS NULL",
                (now_iso(), token_hash),
            )
            return cur.rowcount > 0

    def revoke_all_user_sessions(self, user_id: str) -> int:
        with self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE user_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now_iso(), user_id),
            )
            return int(cur.rowcount or 0)

    def bump_user_session_gen(self, user_id: str) -> int:
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE api_users SET session_gen = session_gen + 1 WHERE id = ?", (user_id,)
            )
            row = conn.execute(
                "SELECT session_gen FROM api_users WHERE id = ?", (user_id,)
            ).fetchone()
            return int(row["session_gen"]) if row else 0

    def mark_api_user_deleting(self, user_id: str) -> None:
        now = now_iso()
        with self._get_connection() as conn:
            conn.execute(
                "UPDATE api_users SET deleting = 1, enabled = 0, session_gen = session_gen + 1 WHERE id = ?",
                (user_id,),
            )
            conn.execute(
                "UPDATE user_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now, user_id),
            )

    def delete_api_user(self, user_id: str) -> bool:
        existing = self.get_api_user_by_id(user_id)
        with self._get_connection() as conn:
            if existing is not None:
                conn.execute(
                    "INSERT INTO deletion_manifest (user_id, user_name, deleted_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                    " user_name = excluded.user_name, deleted_at = excluded.deleted_at",
                    (user_id, str(existing.get("name") or ""), now_iso()),
                )
            cur = conn.execute("DELETE FROM api_users WHERE id = ?", (user_id,))
            deleted = cur.rowcount > 0
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM paired_devices WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM device_pairing_codes WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM tenant_upgrade_failures WHERE user_id = ?", (user_id,))
        if deleted:
            with self._touch_lock:
                self._last_touch.pop(user_id, None)
            try:
                self._write_deletion_manifest_file()
            except Exception:  # noqa: BLE001
                logger.warning("写入 deletion_manifest.json 失败", exc_info=True)
        return deleted

    # ---------------- 可靠删除清单与升级失败隔离 ----------------
    def _deletion_manifest_path(self) -> Path:
        return Path(self.db_path).resolve().parent / "deletion_manifest.json"

    def _write_deletion_manifest_file(self) -> None:
        entries = self.list_deletion_manifest()
        payload = {
            "format": "learnflow-deletion-manifest-v1",
            "entries": entries,
        }
        path = self._deletion_manifest_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

    def record_deletion_manifest(
        self, user_id: str, user_name: str = "", deleted_at: Optional[str] = None
    ) -> None:
        now = deleted_at or now_iso()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO deletion_manifest (user_id, user_name, deleted_at) "
                "VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                " user_name = excluded.user_name, deleted_at = excluded.deleted_at",
                (str(user_id), str(user_name or ""), now),
            )
        self._write_deletion_manifest_file()

    def list_deletion_manifest(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT user_id, user_name, deleted_at FROM deletion_manifest "
                "ORDER BY deleted_at ASC, user_id ASC"
            ).fetchall()
        return [
            {
                "user_id": str(r["user_id"]),
                "user_name": str(r["user_name"] or ""),
                "deleted_at": str(r["deleted_at"] or ""),
            }
            for r in rows
        ]

    def mark_tenant_upgrade_failed(
        self,
        user_id: str,
        *,
        from_version: str,
        target_version: str,
        error: str,
        backup_path: str = "",
    ) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO tenant_upgrade_failures "
                "(user_id, failed_at, from_version, target_version, error, backup_path) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                " failed_at=excluded.failed_at, from_version=excluded.from_version, "
                " target_version=excluded.target_version, error=excluded.error, "
                " backup_path=excluded.backup_path",
                (
                    str(user_id),
                    now_iso(),
                    str(from_version or ""),
                    str(target_version or ""),
                    str(error or "")[:1000],
                    str(backup_path or ""),
                ),
            )

    def clear_tenant_upgrade_failure(self, user_id: str) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "DELETE FROM tenant_upgrade_failures WHERE user_id = ?", (str(user_id),)
            )

    def get_tenant_upgrade_failure(self, user_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM tenant_upgrade_failures WHERE user_id = ?", (str(user_id),)
            ).fetchone()
        if row is None:
            return None
        return {
            "user_id": str(row["user_id"]),
            "failed_at": str(row["failed_at"] or ""),
            "from_version": str(row["from_version"] or ""),
            "target_version": str(row["target_version"] or ""),
            "error": str(row["error"] or ""),
            "backup_path": str(row["backup_path"] or ""),
        }

    def list_tenant_upgrade_failures(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM tenant_upgrade_failures ORDER BY failed_at ASC, user_id ASC"
            ).fetchall()
        return [
            {
                "user_id": str(row["user_id"]),
                "failed_at": str(row["failed_at"] or ""),
                "from_version": str(row["from_version"] or ""),
                "target_version": str(row["target_version"] or ""),
                "error": str(row["error"] or ""),
                "backup_path": str(row["backup_path"] or ""),
            }
            for row in rows
        ]

    # ---------------- 配对设备与独立授权（批次 5 首轮） ----------------
    @staticmethod
    def _device_public(row: sqlite3.Row, user_name: str = "") -> dict[str, Any]:
        sync_granted = bool(row["sync_granted"])
        inference_granted = bool(row["inference_granted"])
        return {
            "device_id": str(row["device_id"]),
            "account_id": str(row["user_id"]),
            "account_name": str(user_name or ""),
            "device_name": str(row["device_name"] or ""),
            "auth_gen": int(row["auth_gen"] or 0),
            "grants": {
                "sync": sync_granted,
                "inference": inference_granted,
            },
            "sync_granted": sync_granted,
            "inference_granted": inference_granted,
            "account_session_gen": int(row["account_session_gen"] or 0),
            "created_at": str(row["created_at"] or ""),
            "paired_at": str(row["paired_at"] or ""),
            "last_seen_at": row["last_seen_at"],
            "last_seen_ip": str(row["last_seen_ip"] or ""),
            "revoked_at": row["revoked_at"],
        }

    def create_pairing_code(self, user_id: str, ttl_seconds: int = 600) -> dict[str, Any]:
        """为已认证账号签发一次性、短效、绑定账号的配对码（只存哈希）。"""
        ttl = max(60, min(int(ttl_seconds), 1800))
        code = "lfp_" + secrets.token_urlsafe(18)
        now_dt = datetime.now(timezone.utc)
        created_at = now_dt.isoformat()
        expires_at = datetime.fromtimestamp(now_dt.timestamp() + ttl, timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO device_pairing_codes "
                "(code_hash, user_id, created_at, expires_at, used_at, claimed_device_id) "
                "VALUES (?, ?, ?, ?, NULL, '')",
                (hash_api_key(code), user_id, created_at, expires_at),
            )
        return {"code": code, "created_at": created_at, "expires_at": expires_at, "ttl_seconds": ttl}

    def claim_pairing_code(
        self,
        *,
        code: str,
        device_id: str,
        device_secret_hash: str,
        device_name: str = "",
    ) -> tuple[str, Optional[dict[str, Any]]]:
        """消费配对码并把固定设备身份绑定到该账号；同步/推理授权默认关闭。"""
        if not code or not device_id or not device_secret_hash:
            return "invalid", None
        code_hash = hash_api_key(code)
        now = now_iso()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM device_pairing_codes WHERE code_hash = ?", (code_hash,)
            ).fetchone()
            if not row:
                return "invalid", None
            if row["used_at"] is not None:
                return "used", None
            if str(row["expires_at"]) <= now:
                return "expired", None
            user_id = str(row["user_id"])
            user_row = conn.execute(
                "SELECT * FROM api_users WHERE id = ?", (user_id,)
            ).fetchone()
            if not user_row:
                return "account_unavailable", None
            if not bool(user_row["enabled"]) or bool(user_row["deleting"]):
                return "account_unavailable", None
            existing = conn.execute(
                "SELECT * FROM paired_devices WHERE device_id = ?", (device_id,)
            ).fetchone()
            if (
                existing is not None
                and str(existing["user_id"]) != user_id
                and existing["revoked_at"] is None
            ):
                return "device_bound_other", None
            auth_gen = int(existing["auth_gen"] or 1) + 1 if existing is not None else 1
            created_at = str(existing["created_at"]) if existing is not None else now
            conn.execute(
                "INSERT INTO paired_devices "
                "(device_id, user_id, device_name, secret_hash, auth_gen, sync_granted, "
                " inference_granted, account_session_gen, created_at, paired_at, last_seen_at, "
                " last_seen_ip, revoked_at) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?, NULL, '', NULL) "
                "ON CONFLICT(device_id) DO UPDATE SET "
                " user_id = excluded.user_id, device_name = excluded.device_name, "
                " secret_hash = excluded.secret_hash, auth_gen = excluded.auth_gen, "
                " sync_granted = 0, inference_granted = 0, "
                " account_session_gen = excluded.account_session_gen, "
                " paired_at = excluded.paired_at, last_seen_at = NULL, "
                " last_seen_ip = '', revoked_at = NULL",
                (
                    device_id,
                    user_id,
                    (device_name or "")[:120],
                    device_secret_hash,
                    auth_gen,
                    int(user_row["session_gen"] or 1),
                    created_at,
                    now,
                ),
            )
            conn.execute(
                "UPDATE device_pairing_codes SET used_at = ?, claimed_device_id = ? "
                "WHERE code_hash = ? AND used_at IS NULL",
                (now, device_id, code_hash),
            )
            dev_row = conn.execute(
                "SELECT * FROM paired_devices WHERE device_id = ?", (device_id,)
            ).fetchone()
        if dev_row is None:
            return "invalid", None
        return "ok", self._device_public(dev_row, str(user_row["name"] or ""))

    def list_devices(self, user_id: str) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT d.*, u.name AS account_name FROM paired_devices d "
                "JOIN api_users u ON u.id = d.user_id WHERE d.user_id = ? "
                "ORDER BY d.paired_at DESC",
                (user_id,),
            ).fetchall()
            return [self._device_public(r, str(r["account_name"] or "")) for r in rows]

    def get_device(self, device_id: str) -> Optional[dict[str, Any]]:
        if not device_id:
            return None
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT d.*, u.name AS account_name FROM paired_devices d "
                "JOIN api_users u ON u.id = d.user_id WHERE d.device_id = ?",
                (device_id,),
            ).fetchone()
            return self._device_public(row, str(row["account_name"] or "")) if row else None

    def verify_device_credentials(
        self, device_id: str, device_secret: str
    ) -> Optional[dict[str, Any]]:
        """校验固定设备凭据 + 账号启用状态 + 账号/设备代次；失败返回 None。"""
        if not device_id or not device_secret:
            return None
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT d.*, u.name AS account_name, u.enabled AS user_enabled, "
                "u.deleting AS user_deleting, u.session_gen AS user_session_gen "
                "FROM paired_devices d JOIN api_users u ON u.id = d.user_id "
                "WHERE d.device_id = ?",
                (device_id,),
            ).fetchone()
            if not row:
                return None
            if row["revoked_at"] is not None:
                return None
            if not bool(row["user_enabled"]) or bool(row["user_deleting"]):
                return None
            if int(row["account_session_gen"] or 0) != int(row["user_session_gen"] or 0):
                return None
            expected_hash = str(row["secret_hash"] or "")
            actual_hash = hash_api_key(device_secret)
            try:
                if not secrets.compare_digest(expected_hash, actual_hash):
                    return None
            except Exception:  # noqa: BLE001
                return None
            device = self._device_public(row, str(row["account_name"] or ""))
            device["account_session_gen"] = int(row["user_session_gen"] or 0)
            return device

    def validate_active_device(
        self, device_id: str, *, expected_gen: Optional[int] = None, user_id: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """按当前库状态重新校验设备授权与代次（不依赖长连接缓存）。"""
        if not device_id:
            return None
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT d.*, u.name AS account_name, u.enabled AS user_enabled, "
                "u.deleting AS user_deleting, u.session_gen AS user_session_gen "
                "FROM paired_devices d JOIN api_users u ON u.id = d.user_id "
                "WHERE d.device_id = ?",
                (device_id,),
            ).fetchone()
            if not row:
                return None
            if row["revoked_at"] is not None:
                return None
            if not bool(row["user_enabled"]) or bool(row["user_deleting"]):
                return None
            if int(row["account_session_gen"] or 0) != int(row["user_session_gen"] or 0):
                return None
            if expected_gen is not None and int(row["auth_gen"] or 0) != int(expected_gen):
                return None
            if user_id is not None and str(row["user_id"]) != str(user_id):
                return None
            device = self._device_public(row, str(row["account_name"] or ""))
            device["account_session_gen"] = int(row["user_session_gen"] or 0)
            return device

    def update_device_grants(
        self,
        user_id: str,
        device_id: str,
        *,
        sync: Optional[bool] = None,
        inference: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        """显式更新同步/推理授权（分开控制），每次变更递增设备代次。"""
        if sync is None and inference is None:
            return None
        fields: list[str] = []
        values: list[Any] = []
        if sync is not None:
            fields.append("sync_granted = ?")
            values.append(1 if sync else 0)
        if inference is not None:
            fields.append("inference_granted = ?")
            values.append(1 if inference else 0)
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM paired_devices WHERE device_id = ? AND user_id = ?",
                (device_id, user_id),
            ).fetchone()
            if not row or row["revoked_at"] is not None:
                return None
            conn.execute(
                f"UPDATE paired_devices SET {', '.join(fields)}, "
                "auth_gen = auth_gen + 1 WHERE device_id = ? AND user_id = ?",
                [*values, device_id, user_id],
            )
        return self.get_device(device_id)

    def revoke_device(self, user_id: str, device_id: str) -> Optional[dict[str, Any]]:
        now = now_iso()
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM paired_devices WHERE device_id = ? AND user_id = ?",
                (device_id, user_id),
            ).fetchone()
            if not row:
                return None
            if row["revoked_at"] is None:
                conn.execute(
                    "UPDATE paired_devices SET revoked_at = ?, auth_gen = auth_gen + 1 "
                    "WHERE device_id = ? AND user_id = ?",
                    (now, device_id, user_id),
                )
        return self.get_device(device_id)

    def touch_device_last_seen(self, device_id: str, ip: str = "") -> None:
        try:
            with self._get_connection() as conn:
                conn.execute(
                    "UPDATE paired_devices SET last_seen_at = ?, last_seen_ip = ? "
                    "WHERE device_id = ?",
                    (now_iso(), (ip or "")[:128], device_id),
                )
        except Exception:  # noqa: BLE001
            logger.debug("更新设备最后使用时间失败", exc_info=True)

    def touch_api_user_last_used(
        self, user_id: str, ip: str = "", min_interval: float = 30.0, force: bool = False
    ) -> None:
        """更新最后使用时间；按用户节流，避免高频鉴权写放大。"""
        now_mono = time.monotonic()
        with self._touch_lock:
            prev = self._last_touch.get(user_id)
            if not force and prev is not None and (now_mono - prev) < min_interval:
                return
            self._last_touch[user_id] = now_mono
        try:
            with self._get_connection() as conn:
                conn.execute(
                    "UPDATE api_users SET last_used_at = ?, last_used_ip = ? WHERE id = ?",
                    (now_iso(), (ip or "")[:128], user_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("更新用户最后使用时间失败: %s", exc)

    def reset_touch_cache(self) -> None:
        with self._touch_lock:
            self._last_touch.clear()

    def count_api_users(self) -> dict[str, int]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(enabled), 0) AS enabled FROM api_users"
            ).fetchone()
            return {"total": int(row["total"] or 0), "enabled": int(row["enabled"] or 0)}

    # ---------------- 站点备案配置 ----------------
    def get_site_settings(self) -> dict[str, str]:
        with self._site_lock:
            if self._site_cache is not None:
                return dict(self._site_cache)
        data = dict(DEFAULT_SITE_SETTINGS)
        try:
            with self._get_connection() as conn:
                rows = conn.execute("SELECT key, value FROM site_settings").fetchall()
                for r in rows:
                    if r["key"] in data:
                        data[r["key"]] = str(r["value"] or "")
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取站点备案配置失败: %s", exc)
        with self._site_lock:
            self._site_cache = dict(data)
        return data

    def set_site_settings(self, updates: dict[str, str]) -> dict[str, str]:
        with self._get_connection() as conn:
            for key in DEFAULT_SITE_SETTINGS:
                if key in updates:
                    conn.execute(
                        "INSERT INTO site_settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, str(updates[key] or "")),
                    )
        self.reload_cache()
        return self.get_site_settings()

    # ---------------- 审计日志 ----------------
    def add_audit(
        self,
        admin_username: str,
        action: str,
        target: str = "",
        ip: str = "",
        detail: str = "",
    ) -> None:
        try:
            with self._get_connection() as conn:
                conn.execute(
                    "INSERT INTO audit_logs (created_at, admin_username, action, target, ip, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (now_iso(), admin_username, action, target, ip[:128], detail[:500]),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写审计日志失败: %s", exc)

    def list_audit_logs(self, limit: int = 50, action_prefix: str = "") -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 50), 200))
        prefix = (action_prefix or "").strip()
        with self._get_connection() as conn:
            if prefix:
                rows = conn.execute(
                    "SELECT id, created_at, admin_username, action, target, ip, detail "
                    "FROM audit_logs WHERE action LIKE ? ORDER BY id DESC LIMIT ?",
                    (f"{prefix}%", safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, created_at, admin_username, action, target, ip, detail "
                    "FROM audit_logs ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [
                {
                    "id": r["id"],
                    "created_at": r["created_at"],
                    "admin_username": r["admin_username"],
                    "action": r["action"],
                    "target": r["target"],
                    "ip": r["ip"],
                    "detail": r["detail"],
                }
                for r in rows
            ]


    # ---------------- 登录防爆破持久化守卫 ----------------
    def get_login_guard(self, guard_key: str) -> Optional[dict[str, Any]]:
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT guard_key, failures, first_failed_at, last_failed_at, locked_until "
                    "FROM admin_login_guards WHERE guard_key = ?",
                    (guard_key,),
                ).fetchone()
                if not row:
                    return None
                return {
                    "guard_key": str(row["guard_key"]),
                    "failures": int(row["failures"] or 0),
                    "first_failed_at": float(row["first_failed_at"] or 0.0),
                    "last_failed_at": float(row["last_failed_at"] or 0.0),
                    "locked_until": float(row["locked_until"] or 0.0),
                }
        except sqlite3.OperationalError:
            return None

    def upsert_login_guard(
        self,
        guard_key: str,
        failures: int,
        first_failed_at: float,
        last_failed_at: float,
        locked_until: float,
    ) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO admin_login_guards "
                "(guard_key, failures, first_failed_at, last_failed_at, locked_until) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(guard_key) DO UPDATE SET "
                "failures = excluded.failures, "
                "first_failed_at = excluded.first_failed_at, "
                "last_failed_at = excluded.last_failed_at, "
                "locked_until = excluded.locked_until",
                (
                    guard_key,
                    int(failures),
                    float(first_failed_at),
                    float(last_failed_at),
                    float(locked_until),
                ),
            )

    def delete_login_guard(self, guard_key: str) -> None:
        try:
            with self._get_connection() as conn:
                conn.execute("DELETE FROM admin_login_guards WHERE guard_key = ?", (guard_key,))
        except sqlite3.OperationalError:
            pass

    def clear_login_guards(self, prefix: str = "") -> int:
        try:
            with self._get_connection() as conn:
                if prefix:
                    cur = conn.execute(
                        "DELETE FROM admin_login_guards WHERE guard_key LIKE ?",
                        (f"{prefix}%",),
                    )
                else:
                    cur = conn.execute("DELETE FROM admin_login_guards")
                return int(cur.rowcount or 0)
        except sqlite3.OperationalError:
            return 0

    def clear_login_guards_matching(self, patterns: list[str]) -> int:
        if not patterns:
            return 0
        total = 0
        try:
            with self._get_connection() as conn:
                for pat in patterns:
                    cur = conn.execute(
                        "DELETE FROM admin_login_guards WHERE guard_key LIKE ?",
                        (pat,),
                    )
                    total += int(cur.rowcount or 0)
        except sqlite3.OperationalError:
            return 0
        return total

    def purge_expired_login_guards(self, stale_before: float) -> None:
        try:
            with self._get_connection() as conn:
                conn.execute(
                    "DELETE FROM admin_login_guards WHERE locked_until <= ? AND last_failed_at < ?",
                    (time.time(), float(stale_before)),
                )
        except sqlite3.OperationalError:
            pass


admin_db = AdminDatabase()
