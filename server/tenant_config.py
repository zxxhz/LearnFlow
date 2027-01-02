"""云端租户模型配置读取（tenant_settings / tenant_secrets）与 URL 校验。

只读取认证租户 ``learnflow.db`` 内的 ``llm_meta`` 与加密密钥，不回落旧
``relay.db``、环境变量模型配置或在线桌面节点。主配置与场景（generation/chat/task）
按字段级继承解析，与 ``/api/settings`` 写入格式保持一致。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from urllib.parse import urlparse

from sqlalchemy import text

from server.tenant_db import tenant_engine_pool

logger = logging.getLogger("server.tenant_config")


def validate_llm_base_url(base_url: str) -> str:
    """校验服务端 LLM Base URL 必须是合法的 http/https 地址且不含内嵌认证信息。"""
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("Base URL 不能为空")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("Base URL 必须为合法的 http 或 https 地址")
    if parsed.username or parsed.password:
        raise ValueError("Base URL 不允许包含内嵌认证信息")
    return cleaned

DEFAULT_PREFERENCES: dict[str, Any] = {
    "chapter_length": 3000,
    "exercises_per_kp": 3,
    "highlight_colors": {},
    "auto_highlight": False,
    "adhd_mode": "off",
    # 批次 5：模型路由偏好，默认 cloud；local 离线绝不回退云端，auto 仅在用户允许范围内选择
    "ai_mode": "cloud",
}
AI_MODES = ("cloud", "local", "auto")
DEFAULT_SETTINGS_SCENES = ("generation", "chat", "task", "vision")


class ModelConfigError(RuntimeError):
    """模型配置错误（可由接口映射为 400）。"""

    code = "MODEL_CONFIG_INVALID"


class ModelNotConfiguredError(ModelConfigError):
    code = "MODEL_NOT_CONFIGURED"


class LocalNodeOfflineError(ModelConfigError):
    code = "LOCAL_NODE_OFFLINE"


@dataclass
class LLMRuntimeConfig:
    base_url: str
    api_key: str
    model: str
    scene: Optional[str] = None
    ai_mode: str = "cloud"
    cloud_configured: bool = False

    @property
    def configured(self) -> bool:
        return is_llm_configured(self.base_url, self.api_key) and bool(self.model)


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}
    return parsed if isinstance(parsed, dict) else {}


def normalize_llm_meta(raw: dict[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "base_url": str(raw.get("base_url") or ""),
        "model": str(raw.get("model") or ""),
        "scenes": {name: {"base_url": "", "model": ""} for name in DEFAULT_SETTINGS_SCENES},
    }
    scenes = raw.get("scenes")
    if isinstance(scenes, dict):
        for name, scene in scenes.items():
            if not isinstance(scene, dict):
                continue
            entry = meta["scenes"].setdefault(str(name), {"base_url": "", "model": ""})
            entry["base_url"] = str(scene.get("base_url") or "")
            entry["model"] = str(scene.get("model") or "")
    return meta


def is_llm_configured(base_url: str, api_key: str) -> bool:
    """与旧服务端判定口径一致：有密钥或指向本机/内网模型端点视为可调用。"""
    if api_key:
        return True
    url = (base_url or "").lower()
    return any(h in url for h in ("localhost", "127.0.0.1", ":11434", "ollama", "vllm"))


async def load_tenant_settings_raw(
    db_session: Any,
) -> tuple[dict[str, str], dict[str, str]]:
    rows = (
        await db_session.execute(
            text(
                "SELECT key, value FROM tenant_settings "
                "WHERE key IN ('preferences', 'llm_meta')"
            )
        )
    ).all()
    settings_map = {str(row[0]): str(row[1]) for row in rows}
    secret_rows = (
        await db_session.execute(
            text("SELECT key, ciphertext, key_version FROM tenant_secrets")
        )
    ).all()
    secrets_map = {str(row[0]): str(row[1]) for row in secret_rows}
    return settings_map, secrets_map


def _decrypt_secret(workspace: Any, ciphertext: str) -> str:
    if not ciphertext:
        return ""
    secret_box = getattr(workspace, "secret_box", None)
    if secret_box is None or not getattr(secret_box, "is_configured", False):
        raise ModelConfigError(
            "服务端未配置有效主密钥 SERVER_SECRET_KEYS，无法解密模型密钥；"
            "非 AI 学习功能仍可正常使用"
        )
    try:
        return secret_box.decrypt(ciphertext)
    except Exception as exc:  # noqa: BLE001
        raise ModelConfigError("模型密钥无法解密，请重新保存云端模型配置") from exc


async def load_preferences(workspace: Any) -> dict[str, Any]:
    prefs = dict(DEFAULT_PREFERENCES)
    async with workspace.session() as db_session:
        row = (
            await db_session.execute(
                text("SELECT value FROM tenant_settings WHERE key = 'preferences'")
            )
        ).first()
    if row is not None:
        prefs.update(_parse_json_dict(row[0]))
    return prefs


async def load_llm_runtime_config(
    workspace: Any, scene: Optional[str] = None, *, fallback_scene: Optional[str] = None
) -> LLMRuntimeConfig:
    """读取并解析当前租户生效模型配置与路由偏好。

    默认 cloud。local 模式仅允许已配对、开启推理授权且在线的本地节点，
    节点离线直接报错，绝不回退云端；auto 在节点在线时优先本地，否则回退已配置云端。
    """
    async with workspace.session() as db_session:
        settings_map, secrets_map = await load_tenant_settings_raw(db_session)
    prefs = _parse_json_dict(settings_map.get("preferences", ""))
    ai_mode = str(prefs.get("ai_mode") or "cloud").strip().lower()
    if ai_mode not in AI_MODES:
        ai_mode = "cloud"

    meta = normalize_llm_meta(_parse_json_dict(settings_map.get("llm_meta", "")))
    base_url = str(meta.get("base_url") or "").strip()
    model = str(meta.get("model") or "").strip()
    key_cipher = secrets_map.get("llm.api_key", "")
    if scene:
        entry = meta.get("scenes", {}).get(str(scene)) or {}
        scene_base = str(entry.get("base_url") or "").strip()
        scene_model = str(entry.get("model") or "").strip()
        scene_cipher = secrets_map.get(f"scenes.{scene}.api_key", "")
        if not (scene_base or scene_model or scene_cipher) and fallback_scene:
            entry = meta.get("scenes", {}).get(str(fallback_scene)) or {}
            scene_base = str(entry.get("base_url") or "").strip()
            scene_model = str(entry.get("model") or "").strip()
            scene_cipher = secrets_map.get(f"scenes.{fallback_scene}.api_key", "")
        if scene_base:
            if scene_base.rstrip("/") != base_url.rstrip("/"):
                key_cipher = ""
            base_url = scene_base
        if scene_model:
            model = scene_model
        if scene_cipher:
            key_cipher = scene_cipher

    cloud_base = base_url
    cloud_key = ""
    cloud_error: Optional[ModelConfigError] = None
    cloud_configured = False
    if not base_url or not model:
        cloud_error = ModelNotConfiguredError(
            "尚未配置云端模型，请先在「设置」页填写 Base URL、API Key 和模型名"
        )
    else:
        try:
            cleaned_url = validate_llm_base_url(base_url)
            cloud_base = cleaned_url
            cloud_key = _decrypt_secret(workspace, key_cipher)
            if not is_llm_configured(cleaned_url, cloud_key):
                cloud_error = ModelNotConfiguredError(
                    "云端模型配置不完整：缺少 API Key，请先在「设置」页补全模型配置"
                )
            else:
                cloud_configured = True
        except ModelConfigError as exc:
            cloud_error = exc
        except ValueError as exc:
            cloud_error = ModelConfigError(f"云端模型 Base URL 无效：{exc}")

    from server.tunnel import tunnel_manager

    local_available = tunnel_manager.has_inference_node(workspace.workspace_id)
    if ai_mode == "local":
        if not local_available:
            raise LocalNodeOfflineError(
                "本地推理节点未连接或未授权推理；当前设置为 local，不会将内容改发云端模型"
            )
    elif ai_mode == "auto":
        if not local_available and not cloud_configured:
            raise ModelNotConfiguredError(
                "本地 AI 节点未连接或未授权推理，且当前账号未配置云端大模型。"
                "请启动并配对本地客户端，或在设置中配置云端大模型 API。"
            )
    else:  # cloud（默认）
        if not cloud_configured:
            raise cloud_error or ModelNotConfiguredError(
                "尚未配置云端模型，请先在「设置」页填写 Base URL、API Key 和模型名"
            )

    return LLMRuntimeConfig(
        base_url=cloud_base if cloud_configured else "",
        api_key=cloud_key if cloud_configured else "",
        model=model,
        scene=scene,
        ai_mode=ai_mode,
        cloud_configured=cloud_configured,
    )


def has_model_config_readonly(user_id: str) -> bool:
    """能力探测用只读判断：不创建租户目录或数据库文件。"""
    try:
        db_path: Path = tenant_engine_pool.db_path_for(user_id)
        if not db_path.is_file():
            return False
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            prefs = conn.execute(
                "SELECT value FROM tenant_settings WHERE key = 'preferences'"
            ).fetchone()
            mode = str(_parse_json_dict(prefs[0]).get("ai_mode") or "cloud").strip().lower() if prefs else "cloud"
            from server.tunnel import tunnel_manager

            if mode == "local":
                return tunnel_manager.has_inference_node(user_id)
            if mode == "auto" and tunnel_manager.has_inference_node(user_id):
                return True
            row = conn.execute(
                "SELECT value FROM tenant_settings WHERE key = 'llm_meta'"
            ).fetchone()
            if not row:
                return False
            meta = normalize_llm_meta(_parse_json_dict(row[0]))
            base_url = str(meta.get("base_url") or "").strip()
            model = str(meta.get("model") or "").strip()
            # 大纲使用主模型。只有单独的视觉/轻量场景配置不能启动课程生成。
            if not base_url or not model:
                return False
            from learnflow_core.secretbox import EnvSecretBox
            secret = conn.execute(
                "SELECT ciphertext FROM tenant_secrets WHERE key = 'llm.api_key'"
            ).fetchone()
            api_key = EnvSecretBox.from_env().decrypt(secret[0]) if secret else ""
            return is_llm_configured(validate_llm_base_url(base_url), api_key)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        logger.warning("has_model_config_readonly failed for %s", user_id, exc_info=True)
        return False


__all__ = [
    "DEFAULT_PREFERENCES",
    "DEFAULT_SETTINGS_SCENES",
    "AI_MODES",
    "LLMRuntimeConfig",
    "LocalNodeOfflineError",
    "ModelConfigError",
    "ModelNotConfiguredError",
    "has_model_config_readonly",
    "is_llm_configured",
    "load_llm_runtime_config",
    "load_preferences",
    "load_tenant_settings_raw",
    "normalize_llm_meta",
]
