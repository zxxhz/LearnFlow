"""共享能力响应契约（GET /api/capabilities 基线）。

匿名/失效凭据只返回部署级占位，不携带用户、节点或私有能力信息；
已授权响应由服务端按可信身份与请求来源构造，前端不得自报角色或运行环境。
"""
from __future__ import annotations

from typing import Any, Optional

API_VERSION = "1.0"
AUTH_STATUSES = ("anonymous", "expired", "authenticated")
ACCESS_SCOPES = ("local_admin", "local_browser", "lan_client", "cloud_user")
FEATURE_KEYS = ("course_import", "course_generate", "code_execution", "local_worker")


def anonymous_features() -> dict[str, str]:
    """匿名/失效状态下的部署级能力占位（不含节点在线状态）。"""
    return {key: "unavailable" for key in FEATURE_KEYS}


def local_features(access_scope: str, *, course_generate: bool = False) -> dict[str, str]:
    """本地端实际能力：仅经校验的桌面管理权限可执行代码，普通浏览器与局域网禁用。"""
    can_execute = access_scope == "local_admin"
    return {
        "course_import": "ready",
        "course_generate": "ready" if course_generate else "needs_model",
        "code_execution": "ready" if can_execute else "disabled",
        "local_worker": "not_applicable",
    }


def cloud_features(
    *,
    local_worker_online: bool = False,
    course_import: bool = False,
    course_generate: bool = False,
) -> dict[str, str]:
    """云端实际能力：新学习业务未落地前不得谎报 ready；无模型时返 needs_model；网页代码执行禁用。"""
    return {
        "course_import": "ready" if course_import else "unavailable",
        "course_generate": "ready" if course_generate else "needs_model",
        "code_execution": "disabled",
        "local_worker": "connected" if local_worker_online else "disconnected",
    }


def _normalize_user(user: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not isinstance(user, dict):
        return None
    uid = str(user.get("id") or "").strip()
    if not uid:
        return None
    try:
        session_gen = int(user.get("session_gen") or 0)
    except (TypeError, ValueError):
        session_gen = 0
    return {
        "id": uid,
        "name": str(user.get("name") or ""),
        "session_gen": session_gen,
    }


def build_capabilities(
    *,
    deployment: str,
    instance_id: str,
    auth_status: str,
    access_scope: Optional[str] = None,
    user: Optional[dict[str, Any]] = None,
    features: Optional[dict[str, str]] = None,
    api_version: str = API_VERSION,
) -> dict[str, Any]:
    if deployment not in ("local", "cloud"):
        raise ValueError(f"invalid deployment: {deployment!r}")
    if auth_status not in AUTH_STATUSES:
        raise ValueError(f"invalid auth_status: {auth_status!r}")
    authenticated = auth_status == "authenticated"

    if not authenticated:
        return {
            "deployment": deployment,
            "api_version": api_version,
            "instance_id": instance_id,
            "auth_status": auth_status,
            "authenticated": False,
            "access_scope": None,
            "user": None,
            "features": anonymous_features(),
        }

    if access_scope not in ACCESS_SCOPES:
        raise ValueError(f"invalid access_scope: {access_scope!r}")
    norm_user = _normalize_user(user)
    if norm_user is None:
        raise ValueError("authenticated capabilities require user")
    split_features = {key: str((features or {}).get(key) or "unavailable") for key in FEATURE_KEYS}
    return {
        "deployment": deployment,
        "api_version": api_version,
        "instance_id": instance_id,
        "auth_status": "authenticated",
        "authenticated": True,
        "access_scope": access_scope,
        "user": norm_user,
        "features": split_features,
    }
