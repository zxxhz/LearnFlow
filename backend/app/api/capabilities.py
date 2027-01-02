"""桌面端能力响应路由（GET /api/capabilities）。

访问范围与认证状态完全由门禁中间件写入的 scope["state"] 决定，本路由不自行解析
凭据、不采信前端自报角色，也不创建数据库。
"""
from __future__ import annotations

from pathlib import Path
import json
import sqlite3
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from learnflow_core.capabilities import build_capabilities, local_features
from learnflow_core.instance import ensure_instance_id

from app.core.config import settings
from app.core.workspace import get_local_workspace

router = APIRouter(tags=["capabilities"])

_NO_STORE_HEADERS = {"Cache-Control": "no-store, must-revalidate"}


def _has_local_model_config_readonly() -> bool:
    """只读探测本地主模型是否已配置（不创建库、不解密或外泄密钥/地址）。"""
    try:
        db_path: Path = settings.db_path
        if not db_path.is_file():
            return False
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            row = conn.execute("SELECT llm FROM app_settings WHERE id = 'local'").fetchone()
            if not row or not row[0]:
                return False
            llm = json.loads(row[0]) if isinstance(row[0], str) else row[0]
            if not isinstance(llm, dict):
                return False
            base_url = str(llm.get("base_url") or "").strip()
            model = str(llm.get("model") or "").strip()
            if not base_url or not model:
                return False
            parsed = urlparse(base_url)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
                return False
            is_loopback = parsed.hostname.lower() in ("localhost", "127.0.0.1", "::1")
            if is_loopback:
                return True
            api_key = str(llm.get("api_key") or "").strip()
            return bool(api_key)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return False


@router.get("/capabilities")
async def get_capabilities(request: Request):
    instance_id = ensure_instance_id(settings.data_dir)
    state = request.scope.get("state") or {}
    auth_status = state.get("lf_auth_status") or "anonymous"
    access_scope = state.get("lf_access_scope")

    if auth_status != "authenticated":
        payload = build_capabilities(
            deployment="local",
            instance_id=instance_id,
            auth_status=auth_status if auth_status in ("anonymous", "expired") else "anonymous",
        )
        return JSONResponse(payload, headers=_NO_STORE_HEADERS)

    if access_scope not in ("local_admin", "local_browser", "lan_client"):
        payload = build_capabilities(
            deployment="local",
            instance_id=instance_id,
            auth_status="anonymous",
        )
        return JSONResponse(payload, headers=_NO_STORE_HEADERS)

    workspace = get_local_workspace()
    user = {"id": workspace.workspace_id, "name": "本机学习空间", "session_gen": workspace.session_gen}
    payload = build_capabilities(
        deployment="local",
        instance_id=instance_id,
        auth_status="authenticated",
        access_scope=access_scope,
        user=user,
        features=local_features(
            access_scope,
            course_generate=_has_local_model_config_readonly(),
        ),
    )
    return JSONResponse(payload, headers=_NO_STORE_HEADERS)
