"""云端能力响应基线（GET /api/capabilities）。

匿名/失效凭据仅返回部署级占位，不泄露用户或节点信息；已认证账号由服务端
按已验证的 API key 身份返回 cloud_user 能力，不采信前端自报角色。
本模块只读管理库身份与隧道状态，不触碰 relay.db / 新租户库。
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from learnflow_core.capabilities import build_capabilities, cloud_features
from learnflow_core.instance import ensure_instance_id

from server.config import settings
from server.tenancy import get_current_auth
from server.tenant_config import has_model_config_readonly
from server.tunnel import tunnel_manager
from server.workspace import get_current_server_workspace

router = APIRouter(tags=["capabilities"])

_NO_STORE_HEADERS = {"Cache-Control": "no-store, must-revalidate"}


@router.get("/api/capabilities")
async def get_capabilities(request: Request):
    instance_id = ensure_instance_id(settings.data_dir)
    state = request.scope.get("state") or {}
    auth_status = state.get("lf_capabilities_auth") or "anonymous"

    if auth_status != "authenticated":
        payload = build_capabilities(
            deployment="cloud",
            instance_id=instance_id,
            auth_status=auth_status if auth_status in ("anonymous", "expired") else "anonymous",
        )
        return JSONResponse(payload, headers=_NO_STORE_HEADERS)

    auth = get_current_auth() or {}
    try:
        auth_session_gen = int(auth.get("session_gen") or 0)
    except (TypeError, ValueError):
        auth_session_gen = 0
    workspace = get_current_server_workspace(session_gen=auth_session_gen)
    payload = build_capabilities(
        deployment="cloud",
        instance_id=instance_id,
        auth_status="authenticated",
        access_scope="cloud_user",
        user={
            "id": workspace.workspace_id,
            "name": str(auth.get("user_name") or ""),
            "session_gen": workspace.session_gen,
        },
        features=cloud_features(
            local_worker_online=tunnel_manager.is_worker_online(workspace.workspace_id),
            course_import=True,   # 批次 1：云端手工建课 / Markdown 导入已落地
            course_generate=has_model_config_readonly(workspace.workspace_id),
        ),
    )
    return JSONResponse(payload, headers=_NO_STORE_HEADERS)
