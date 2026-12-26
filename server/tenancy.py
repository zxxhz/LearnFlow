"""请求级租户上下文与每用户独立数据/LLM 配置。

- 每个 API 用户拥有一份独立 SQLite 文件：data/users/<user_id>/relay.db
- 认证中间件把当前用户写入 ContextVar；数据库代理、隧道管理器、LLM 调度
  都据此收敛到对应用户，避免 A 用户的数据/Worker 被 B 用户访问。
- 用户自己的云端大模型配置与 AI 用量保存在其租户库，管理员面板不读取。
"""
from __future__ import annotations

from contextvars import ContextVar, Token
import logging
import threading
from pathlib import Path
from typing import Any, Optional

from server.config import settings
from server.db import RelayDatabase

logger = logging.getLogger("server.tenancy")

_current_auth: ContextVar[Optional[dict[str, Any]]] = ContextVar("lf_current_auth", default=None)

_db_lock = threading.Lock()
_db_cache: dict[str, RelayDatabase] = {}
_initialized_paths: set[str] = set()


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


def get_tenant_db_path(user_id: str) -> Path:
    # user_id 由服务端生成 UUID hex；仍防御性过滤路径分隔符
    safe = "".join(ch for ch in str(user_id) if ch.isalnum() or ch in ("-", "_"))
    return get_tenants_root() / safe / "relay.db"


def _db_for_path(db_path: Path) -> RelayDatabase:
    key = str(db_path.resolve())
    with _db_lock:
        db = _db_cache.get(key)
        if db is None:
            db = RelayDatabase(db_path=db_path)
            _db_cache[key] = db
        if key not in _initialized_paths:
            db.init_db_sync()
            _initialized_paths.add(key)
        return db


def get_tenant_db(user_id: str) -> RelayDatabase:
    return _db_for_path(get_tenant_db_path(user_id))


def get_fallback_db() -> RelayDatabase:
    """无请求用户上下文时的兜底库（旧 data/relay.db，仅兼容/测试）。"""
    return _db_for_path((settings.data_dir / "relay.db").resolve())


def get_current_db() -> RelayDatabase:
    uid = get_current_user_id()
    if uid:
        return get_tenant_db(uid)
    return get_fallback_db()


def reset_tenant_cache() -> None:
    """清空实例缓存并关闭已缓存的库句柄（issue 24：避免覆盖/替换租户库时旧连接占用文件）。"""
    with _db_lock:
        dbs = list(_db_cache.values())
        _db_cache.clear()
        _initialized_paths.clear()
    for db in dbs:
        try:
            db.close_sync()
        except Exception:  # noqa: BLE001
            logger.debug("关闭租户库句柄失败（忽略）", exc_info=True)


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "******"
    return f"{key[:3]}****{key[-4:]}"


def _is_llm_configured(base_url: str, api_key: str) -> bool:
    if api_key:
        return True
    url = (base_url or "").lower()
    return any(h in url for h in ("localhost", "127.0.0.1", ":11434", "ollama", "vllm"))


def get_llm_config_for_user(user_id: str) -> dict[str, Any]:
    """读取指定用户的私有云端 LLM 配置；只使用该用户自己保存的值。"""
    db = get_tenant_db(user_id)
    saved = db.get_user_settings_sync()
    ai_mode = str(saved.get("ai_mode") or "auto").lower()
    if ai_mode not in ("auto", "local", "cloud"):
        ai_mode = "auto"
    base_url = str(
        saved.get("server_llm_base_url")
        if saved.get("server_llm_base_url") is not None
        else settings.server_llm_base_url
    ).rstrip("/")
    # 每用户私有 API Key：绝不回落到全局环境变量/旧 server_config.json
    api_key = str(saved.get("server_llm_api_key") or "").strip()
    model = str(
        saved.get("server_llm_model")
        if saved.get("server_llm_model") is not None
        else settings.server_llm_model
    ).strip()
    return {
        "ai_mode": ai_mode,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "configured": _is_llm_configured(base_url, api_key),
        "has_api_key": bool(api_key),
        "api_key_masked": mask_key(api_key),
        "has_custom_api_key": bool(saved.get("server_llm_api_key")),
    }


def get_current_llm_config() -> dict[str, Any]:
    uid = get_current_user_id()
    if uid:
        return get_llm_config_for_user(uid)
    return _get_fallback_llm_config()


def _get_fallback_llm_config() -> dict[str, Any]:
    db = get_fallback_db()
    saved = db.get_user_settings_sync()
    ai_mode = str(saved.get("ai_mode") or "auto").lower()
    if ai_mode not in ("auto", "local", "cloud"):
        ai_mode = "auto"
    base_url = str(
        saved.get("server_llm_base_url")
        if saved.get("server_llm_base_url") is not None
        else settings.server_llm_base_url
    ).rstrip("/")
    api_key = str(saved.get("server_llm_api_key") or "").strip()
    model = str(
        saved.get("server_llm_model")
        if saved.get("server_llm_model") is not None
        else settings.server_llm_model
    ).strip()
    return {
        "ai_mode": ai_mode,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "configured": _is_llm_configured(base_url, api_key),
        "has_api_key": bool(api_key),
        "api_key_masked": mask_key(api_key),
        "has_custom_api_key": bool(saved.get("server_llm_api_key")),
    }


def save_current_llm_config(updates: dict[str, Optional[str]]) -> dict[str, Any]:
    """把当前用户的 LLM 配置写入其租户库（仅保存非 None 字段）。"""
    db = get_current_db()
    clean: dict[str, str] = {}
    if updates.get("ai_mode") is not None:
        mode = str(updates["ai_mode"]).strip().lower()
        if mode in ("auto", "local", "cloud"):
            clean["ai_mode"] = mode
    if updates.get("server_llm_base_url") is not None:
        clean["server_llm_base_url"] = str(updates["server_llm_base_url"]).strip().rstrip("/")
    if updates.get("server_llm_api_key") is not None:
        clean["server_llm_api_key"] = str(updates["server_llm_api_key"]).strip()
    if updates.get("server_llm_model") is not None:
        clean["server_llm_model"] = str(updates["server_llm_model"]).strip()
    if clean:
        db.set_user_settings_sync(clean)
    return get_current_llm_config()


def is_current_llm_configured() -> bool:
    return bool(get_current_llm_config().get("configured"))


def record_current_ai_usage(
    scene: str, model: str, prompt_tokens: int, completion_tokens: int
) -> None:
    """记录一次云端大模型调用（仅存当前用户租户库，管理员不可见）。"""
    try:
        get_current_db().record_ai_usage_sync(
            scene=scene,
            model=model,
            prompt_tokens=max(0, int(prompt_tokens)),
            completion_tokens=max(0, int(completion_tokens)),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("记录 AI 用量失败: %s", exc)


def get_current_ai_usage_summary(days: int = 30) -> dict[str, Any]:
    try:
        return get_current_db().get_ai_usage_summary_sync(days=days)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 AI 用量失败: %s", exc)
        return {
            "days": [],
            "by_model": [],
            "today": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "tokens": 0},
            "totals": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "tokens": 0},
            "window_days": days,
        }
