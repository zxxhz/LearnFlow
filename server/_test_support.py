"""服务端测试隔离环境辅助（临时 data 目录 + 独立 admin.db + 租户缓存重置）。"""
from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
from typing import Optional

from server.admin_auth import admin_rate_limiter, clear_setup_token_cache
from server.admin_db import admin_db, generate_api_key, hash_api_key, make_key_prefix
from server.auth import auth_rate_limiter
from server.config import settings
from server.tenancy import reset_tenant_cache


class IsolatedEnv:
    def __init__(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="lf-test-"))
        self._old_data_dir = settings.data_dir
        self._old_static_dir = settings.static_dir
        self._old_admin_db_path = admin_db.db_path
        self._old_setup_token = None
        self.users: list[tuple[dict, str]] = []

    def start(self):
        settings.data_dir = self.tmp_dir
        admin_db.db_path = self.tmp_dir / "admin.db"
        clear_setup_token_cache()
        admin_db.reload_cache()
        admin_db.reset_touch_cache()
        admin_db.init_db_sync()
        reset_tenant_cache()
        auth_rate_limiter.clear()
        admin_rate_limiter.clear()
        return self

    def create_user(self, name: str = "测试用户", note: str = "", key: Optional[str] = None):
        full_key = key or generate_api_key()
        user = admin_db.create_api_user(
            name=name,
            note=note,
            key_hash=hash_api_key(full_key),
            key_prefix=make_key_prefix(full_key),
        )
        self.users.append((user, full_key))
        return user, full_key

    def stop(self):
        admin_db.reload_cache()
        admin_db.reset_touch_cache()
        reset_tenant_cache()
        auth_rate_limiter.clear()
        admin_rate_limiter.clear()
        clear_setup_token_cache()
        settings.data_dir = self._old_data_dir
        settings.static_dir = self._old_static_dir
        admin_db.db_path = self._old_admin_db_path
        shutil.rmtree(self.tmp_dir, ignore_errors=True)


def create_test_user(db=None, name: str = "测试用户", key: Optional[str] = None):
    """在全局 admin_db 上创建测试用户（调用方需先设置隔离环境）。"""
    target_db = db or admin_db
    full_key = key or generate_api_key()
    user = target_db.create_api_user(
        name=name,
        note="",
        key_hash=hash_api_key(full_key),
        key_prefix=make_key_prefix(full_key),
    )
    return user, full_key
