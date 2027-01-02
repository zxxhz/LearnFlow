"""LearnFlow 云端入口。提供鉴权、管理后台、租户 API 与桌面节点连接。
生产部署的首页与学习应用归 Web 镜像。旧 HTTP 隧道业务未挂载。
"""
import base64
import contextlib
import html
import json
import logging
import mimetypes
import re
import secrets
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Body, FastAPI, HTTPException, Request, Response, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from learnflow_core.capabilities import API_VERSION
from learnflow_core.secretbox import SecretBoxUnavailableError

from server.admin_api import router as admin_router
from server.admin_auth import ensure_setup_token, is_https_request
from server.admin_db import admin_db, now_iso
from server.api_annotations import router as annotations_router
from server.api_assistant import router as assistant_router
from server.api_bank import router as bank_router
from server.api_capabilities import router as capabilities_router
from server.api_courses import router as courses_router
from server.api_devices import router as devices_router
from server.api_exports import router as exports_router
from server.api_generation import router as generation_router
from server.api_import_media import router as import_media_router
from server.api_insights import router as insights_router
from server.api_math import router as math_router
from server.api_mindmap import router as mindmap_router
from server.api_practice import router as practice_router
from server.api_solve import router as solve_router
from server.api_revision import router as revision_router
from server.api_sync import router as sync_router
from server.recompute_service import recompute_scheduler
from server.course_store import cleanup_all_expired_imports
from server.generation_runner import generation_scheduler
from server.generation_store import task_event_bus
from server.api_system import read_api_compat, router as system_router
from server.auth import (
    USER_SESSION_COOKIE,
    RelayAuthMiddleware,
    auth_rate_limiter,
    csrf_rejected_response,
    csrf_same_origin_ok,
    extract_client_ip,
    extract_header_api_key,
    render_token_entry_html,
)
from server.config import settings
from server.tenancy import mask_key
from server.tenant_config import (
    DEFAULT_PREFERENCES as DEFAULT_SETTINGS_PREFERENCES,
    DEFAULT_SETTINGS_SCENES,
    _parse_json_dict,
    load_tenant_settings_raw as _load_tenant_settings_raw,
    normalize_llm_meta as _normalize_llm_meta,
    normalize_reasoning_effort,
    validate_llm_base_url,
)
from server.tenant_db import tenant_engine_pool
from server.tunnel import (
    handle_relay_websocket,
    tunnel_manager,
)
from server.workspace import get_current_server_workspace

ADMIN_UI_DIR = (Path(__file__).resolve().parent / "admin_ui").resolve()

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}


logger = logging.getLogger("server.main")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


class _TokenLogFilter(logging.Filter):
    """访问日志 token 脱敏（v0.5.8 全量体检 P1-2）：对齐本地后端 _TokenLogFilter。

    旧客户端兼容路径仍接受 ?token=...，该共享令牌此前会完整落 uvicorn access log /
    反代 / Docker 日志——任何能读到日志的一方即获得云端全部读写权。"""
    _TOKEN_RE = re.compile(r"([?&])token=[^&\s]+")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if "token=" in msg:
                record.msg = self._TOKEN_RE.sub(r"\1token=***", msg)
                record.args = None
        except Exception:  # noqa: BLE001
            pass
        return True


logging.getLogger("uvicorn.access").addFilter(_TokenLogFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """服务端生命周期管理。"""
    logger.info("LearnFlow 云端中转服务端正在启动...")
    logger.info("配置端口: %s", settings.port)
    logger.info("静态资源目录: %s", settings.static_dir)
    logger.info("数据存储目录: %s", settings.data_dir)

    # 初始化管理端数据库与每用户租户数据目录
    admin_db.init_db_sync()
    # 启动补扫：清理各租户 files/imports 下过期的未确认导入预览
    try:
        cleanup_all_expired_imports(settings.data_dir / "users")
    except Exception:  # noqa: BLE001
        logger.warning("启动补扫导入临时区失败", exc_info=True)
    # 启动恢复：staged 补提交、running -> interrupted、调度 pending 任务
    try:
        await generation_scheduler.startup()
    except Exception:  # noqa: BLE001
        logger.warning("启动恢复生成任务失败", exc_info=True)
    if not admin_db.has_admin():
        token = ensure_setup_token()
        logger.warning(
            "尚未初始化管理员：请访问 /admin，使用一次性初始化码完成建号与 2FA 绑定。"
            "初始化码: %s（仅本次启动日志中可见，不会写入磁盘；如需固定，可设置环境变量 ADMIN_SETUP_TOKEN）",
            token,
        )
    else:
        logger.info("管理后台已就绪: /admin（用户访问入口: /app，公开首页: /）")

    yield

    logger.info("LearnFlow 云端中转服务端正在关闭...")
    await generation_scheduler.shutdown()
    await recompute_scheduler.shutdown()
    task_event_bus.clear()
    await tenant_engine_pool.close_all()


app = FastAPI(
    title="LearnFlow Relay Server",
    description="LearnFlow 独立的自建云端中转服务端（Web静态托管、Token鉴权、WebSocket反向隧道、云端AI模式与数据中转）",
    version="1.1.0",
    lifespan=lifespan,
)

# 挂载 CORS 中间件（v0.5.8 全量体检 P3-1）：allow_origins=['*'] 与
# allow_credentials=True 组合是反模式——cookie 一旦调整为 SameSite=None 或关闭
# 鉴权，任意网页即可携带凭据跨源读写全部 API。本服务只被自家 SPA 同源访问，
# 默认不放开任何跨源；确有需要经 CORS_ORIGINS 环境变量显式白名单
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=bool(settings.cors_origins),
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["x-server-token", "x-access-token", "content-type"],
)

# 挂载 Token 鉴权中间件
app.add_middleware(RelayAuthMiddleware)


class SecurityHeadersMiddleware:
    """安全响应头（v0.5.8 全量体检 P3-2）：对齐本地后端 _SecurityHeaders 基线。

    SPA 为 Vite 产物（无内联脚本），script-src 'self' 收紧；auth 录入页含内联
    JS 且自行携带宽松 CSP，此处对已有 CSP 的响应不覆盖。最后 add（最外层），
    使鉴权页短路响应同样经过这里。"""

    _CSP = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Any):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}

                def _add(name: bytes, value: bytes) -> None:
                    if name not in existing:
                        headers.append((name, value))

                _add(b"x-content-type-options", b"nosniff")
                _add(b"referrer-policy", b"no-referrer")
                _add(b"x-frame-options", b"DENY")
                content_type = next(
                    (v for k, v in headers if k.lower() == b"content-type"), b""
                )
                if b"text/html" in content_type.lower():
                    _add(b"content-security-policy", self._CSP.encode("latin-1"))
                    _add(b"permissions-policy", b"camera=(), microphone=(), geolocation=()")
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


# 最后挂载 = 最外层：鉴权页 / SPA / API 全部响应都带上安全头
app.add_middleware(SecurityHeadersMiddleware)

# 挂载数据同步、状态 API 与管理后台路由
app.include_router(admin_router)
app.include_router(sync_router)
app.include_router(devices_router)
app.include_router(system_router)
app.include_router(capabilities_router)
# 批次 1/2/3 新云端课程/生成/批注/导出/练习路由：必须在下方 _legacy 兜底注册之前挂载
app.include_router(courses_router)
app.include_router(generation_router)
app.include_router(revision_router)
app.include_router(import_media_router)
app.include_router(annotations_router)
app.include_router(assistant_router)
app.include_router(exports_router)
app.include_router(practice_router)
app.include_router(bank_router)
app.include_router(insights_router)
app.include_router(mindmap_router)
app.include_router(math_router)
app.include_router(solve_router)


# ----------------------------------------------------
# 1. 反向隧道 WebSocket 接入端点
# ----------------------------------------------------
@app.websocket("/ws/relay")
async def websocket_relay_endpoint(websocket: WebSocket):
    """本地客户端 Worker 反向连接接入点。"""
    await handle_relay_websocket(websocket)


# ----------------------------------------------------
# 2. 探针与基础状态端点
# ----------------------------------------------------
@app.get("/health")
async def health_check():
    """轻量级探针检测（公开，供 Docker / 反代健康检查）。"""
    return {
        "status": "ok",
        "service": "LearnFlow-Relay-Server",
        "component": "server",
        "supported_api": read_api_compat()["supported_api"],
        "version": settings.server_version,
        "api_version": API_VERSION,
        "worker_online": tunnel_manager.is_worker_online(),
        "auth_enabled": True,
    }


@app.post("/auth/verify")
async def auth_verify(request: Request):
    """Header 校验 API key 后签发不透明 HttpOnly 用户会话 Cookie（绝不写入原始 key）。"""
    client_ip = extract_client_ip(request.scope)
    if auth_rate_limiter.is_blocked(client_ip):
        raise HTTPException(status_code=429, detail="尝试次数过多，请稍后再试")
    token = extract_header_api_key(request.scope)
    user = admin_db.get_api_user_by_key(token) if token else None
    if not user or not user.get("enabled") or user.get("deleting", False):
        auth_rate_limiter.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="访问密钥错误或已失效")
    auth_rate_limiter.reset(client_ip)
    user_id = str(user["id"])
    admin_db.touch_api_user_last_used(user_id, ip=client_ip, force=True)
    try:
        session_gen = int(user.get("session_gen", 1))
    except (TypeError, ValueError):
        session_gen = 1
    raw_session = admin_db.create_user_session(
        user_id,
        session_gen,
        ip=client_ip,
        user_agent=request.headers.get("user-agent", ""),
        ttl_seconds=2592000,
    )
    secure = is_https_request(request)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        USER_SESSION_COOKIE,
        raw_session,
        max_age=2592000,
        path="/",
        samesite="lax",
        httponly=True,
        secure=secure,
    )
    # 清除旧版原始 key Cookie
    for legacy_name in ("lf_server_token", "lf_token"):
        resp.delete_cookie(legacy_name, path="/", samesite="lax", httponly=True, secure=secure)
    return resp


@app.post("/auth/logout")
async def auth_logout(request: Request):
    """撤销当前用户会话并清除全部登录 Cookie；带会话 Cookie 时强制同源 CSRF 校验。"""
    cookies = request.cookies
    has_session_cookie = USER_SESSION_COOKIE in cookies
    if has_session_cookie:
        if not csrf_same_origin_ok(request.scope):
            return csrf_rejected_response()
        raw_session = cookies.get(USER_SESSION_COOKIE) or ""
        if raw_session:
            admin_db.revoke_user_session(raw_session)
    resp = JSONResponse({"ok": True})
    secure = is_https_request(request)
    for cookie_name in (USER_SESSION_COOKIE, "lf_server_token", "lf_token"):
        resp.delete_cookie(cookie_name, path="/", samesite="lax", httponly=True, secure=secure)
    return resp



# ----------------------------------------------------
# 租户设置 API（读写 learnflow.db，复用 server.tenant_config 公共定义）
# ----------------------------------------------------
SECRET_KEY_UNAVAILABLE_BODY = {
    "code": "SECRET_KEY_UNAVAILABLE",
    "detail": "服务端未配置有效主密钥 SERVER_SECRET_KEYS，暂不允许保存模型密钥；非 AI 学习功能仍可正常使用",
}


async def _read_json_dict(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _masked_secret(secret_box: Any, ciphertext: str | None) -> str:
    if not ciphertext:
        return ""
    if secret_box is None or not getattr(secret_box, "is_configured", False):
        return "******"
    try:
        plaintext = secret_box.decrypt(ciphertext)
    except Exception:  # noqa: BLE001
        return "******"
    return mask_key(plaintext)


def _build_tenant_settings_payload(
    settings_map: dict[str, str],
    secrets_map: dict[str, str],
    secret_box: Any,
) -> dict[str, Any]:
    prefs = dict(DEFAULT_SETTINGS_PREFERENCES)
    prefs.update(_parse_json_dict(settings_map.get("preferences", "")))
    meta = _normalize_llm_meta(_parse_json_dict(settings_map.get("llm_meta", "")))
    scenes_out: dict[str, dict[str, str]] = {}
    for name, scene in meta["scenes"].items():
        scenes_out[name] = {
            "base_url": str(scene.get("base_url") or ""),
            "api_key": _masked_secret(secret_box, secrets_map.get(f"scenes.{name}.api_key")),
            "model": str(scene.get("model") or ""),
            "reasoning_effort": str(scene.get("reasoning_effort") or ""),
        }
    return {
        "llm": {
            "base_url": meta["base_url"],
            "api_key": _masked_secret(secret_box, secrets_map.get("llm.api_key")),
            "model": meta["model"],
            "reasoning_effort": str(meta.get("reasoning_effort") or ""),
        },
        "scenes": scenes_out,
        "preferences": prefs,
    }


async def _read_cloud_settings(workspace: Any) -> dict[str, Any]:
    async with workspace.session() as db_session:
        settings_map, secrets_map = await _load_tenant_settings_raw(db_session)
    return _build_tenant_settings_payload(settings_map, secrets_map, workspace.secret_box)


async def _write_cloud_settings(workspace: Any, body: dict[str, Any]) -> dict[str, Any]:
    prefs_in = body.get("preferences")
    llm_in = body.get("llm")
    scenes_in = body.get("scenes")
    async with workspace.session() as db_session:
        await db_session.execute(text("BEGIN IMMEDIATE"))
        settings_map, _secrets_map = await _load_tenant_settings_raw(db_session)
        prefs = dict(DEFAULT_SETTINGS_PREFERENCES)
        prefs.update(_parse_json_dict(settings_map.get("preferences", "")))
        if isinstance(prefs_in, dict):
            prefs.update(prefs_in)
        # 网页端永远只走云端模型：无论请求携带什么 ai_mode 都固定为 cloud
        prefs["ai_mode"] = "cloud"
        meta = _normalize_llm_meta(_parse_json_dict(settings_map.get("llm_meta", "")))
        old_base = meta["base_url"]
        old_scene_urls = {k: v.get("base_url") or old_base for k, v in meta["scenes"].items()}
        new_secrets: dict[str, str] = {}
        if isinstance(llm_in, dict):
            if "base_url" in llm_in and llm_in.get("base_url") is not None:
                raw_url = str(llm_in.get("base_url") or "").strip()
                if raw_url:
                    try:
                        raw_url = validate_llm_base_url(raw_url)
                    except ValueError as e:
                        raise HTTPException(status_code=400, detail=str(e)) from e
                meta["base_url"] = raw_url
            if "model" in llm_in and llm_in.get("model") is not None:
                meta["model"] = str(llm_in.get("model") or "").strip()
            if "reasoning_effort" in llm_in and llm_in.get("reasoning_effort") is not None:
                try:
                    meta["reasoning_effort"] = normalize_reasoning_effort(
                        llm_in.get("reasoning_effort")
                    )
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e)) from e
            if "api_key" in llm_in and llm_in.get("api_key") is not None:
                raw_key = str(llm_in.get("api_key") or "").strip()
                if raw_key and "****" not in raw_key:
                    new_secrets["llm.api_key"] = raw_key
        if isinstance(scenes_in, dict):
            for scene_name, scene_in in scenes_in.items():
                if not isinstance(scene_in, dict):
                    continue
                name = str(scene_name)
                entry = meta["scenes"].setdefault(
                    name, {"base_url": "", "model": "", "reasoning_effort": ""}
                )
                if "base_url" in scene_in and scene_in.get("base_url") is not None:
                    raw_scene_url = str(scene_in.get("base_url") or "").strip()
                    if raw_scene_url:
                        try:
                            raw_scene_url = validate_llm_base_url(raw_scene_url)
                        except ValueError as e:
                            raise HTTPException(status_code=400, detail=str(e)) from e
                    entry["base_url"] = raw_scene_url
                if "model" in scene_in and scene_in.get("model") is not None:
                    entry["model"] = str(scene_in.get("model") or "").strip()
                if "reasoning_effort" in scene_in and scene_in.get("reasoning_effort") is not None:
                    try:
                        entry["reasoning_effort"] = normalize_reasoning_effort(
                            scene_in.get("reasoning_effort")
                        )
                    except ValueError as e:
                        raise HTTPException(status_code=400, detail=str(e)) from e
                if "api_key" in scene_in and scene_in.get("api_key") is not None:
                    raw_key = str(scene_in.get("api_key") or "").strip()
                    if raw_key and "****" not in raw_key:
                        new_secrets[f"scenes.{name}.api_key"] = raw_key
        # 即使绕过前端直接 PUT，也不能把已存凭据指向另一模型服务。
        def check_key_target(key: str, before: str, after: str) -> None:
            if before.rstrip("/") != after.rstrip("/") and _secrets_map.get(key) and key not in new_secrets:
                raise HTTPException(status_code=400, detail="更换模型地址时请重新填写对应 API Key")

        check_key_target("llm.api_key", old_base, meta["base_url"])
        for name, scene in meta["scenes"].items():
            check_key_target(f"scenes.{name}.api_key", old_scene_urls.get(name, old_base),
                             scene.get("base_url") or meta["base_url"])
        # 所有新密钥必须先成功加密，再统一落盘，避免明文或部分写入
        encrypted: dict[str, tuple[str, str]] = {}
        if new_secrets:
            secret_box = workspace.secret_box
            if secret_box is None:
                raise SecretBoxUnavailableError("未配置密钥封装盒")
            for secret_name, plaintext in new_secrets.items():
                encrypted[secret_name] = secret_box.encrypt(plaintext)
        now = now_iso()
        await db_session.execute(
            text(
                "INSERT INTO tenant_settings (key, value, updated_at) VALUES ('preferences', :value, :updated_at) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
            ),
            {"value": json.dumps(prefs, ensure_ascii=False), "updated_at": now},
        )
        await db_session.execute(
            text(
                "INSERT INTO tenant_settings (key, value, updated_at) VALUES ('llm_meta', :value, :updated_at) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
            ),
            {"value": json.dumps(meta, ensure_ascii=False), "updated_at": now},
        )
        for secret_name, (ciphertext, key_id) in encrypted.items():
            await db_session.execute(
                text(
                    "INSERT INTO tenant_secrets (key, ciphertext, key_version, updated_at) "
                    "VALUES (:key, :ciphertext, :key_version, :updated_at) "
                    "ON CONFLICT(key) DO UPDATE SET ciphertext = excluded.ciphertext, "
                    "key_version = excluded.key_version, updated_at = excluded.updated_at"
                ),
                {
                    "key": secret_name,
                    "ciphertext": ciphertext,
                    "key_version": key_id,
                    "updated_at": now,
                },
            )
        await db_session.commit()
        settings_map, secrets_map = await _load_tenant_settings_raw(db_session)
    return _build_tenant_settings_payload(settings_map, secrets_map, workspace.secret_box)


@app.get("/api/settings")
async def get_server_settings():
    """读取当前租户 learnflow.db 中的设置（不转发本地隧道，不读写 relay.db）。"""
    workspace = get_current_server_workspace()
    return await _read_cloud_settings(workspace)


@app.put("/api/settings")
async def update_server_settings(request: Request):
    """更新当前租户 learnflow.db 中的偏好与非敏感模型元数据；密钥加密写入 tenant_secrets。"""
    body = await _read_json_dict(request)
    workspace = get_current_server_workspace()
    try:
        return await _write_cloud_settings(workspace, body)
    except SecretBoxUnavailableError:
        return JSONResponse(status_code=503, content=dict(SECRET_KEY_UNAVAILABLE_BODY))


class CloudLLMTestIn(BaseModel):
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None


@app.post("/api/settings/llm/test")
async def test_cloud_llm_connection(body: Optional[CloudLLMTestIn] = None):
    """云端租户模型连接测试：草稿值优先，空白/掩码密钥按同地址沿用已保存密钥。"""
    import time

    import httpx

    started = time.perf_counter()

    def _fail(message: str) -> JSONResponse:
        return JSONResponse(
            {
                "ok": False,
                "model_reply": None,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error": message,
            }
        )

    workspace = get_current_server_workspace()
    async with workspace.session() as db_session:
        settings_map, secrets_map = await _load_tenant_settings_raw(db_session)
    meta = _normalize_llm_meta(_parse_json_dict(settings_map.get("llm_meta", "")))
    old_base = str(meta.get("base_url") or "").strip().rstrip("/")
    old_model = str(meta.get("model") or "").strip()
    old_cipher = secrets_map.get("llm.api_key", "")
    has_draft = body is not None and any(
        v is not None for v in (body.base_url, body.api_key, body.model, body.reasoning_effort)
    )
    effort_raw = (
        body.reasoning_effort
        if body is not None and body.reasoning_effort is not None
        else str(meta.get("reasoning_effort") or "")
    )
    try:
        reasoning_effort = normalize_reasoning_effort(effort_raw)
    except ValueError as e:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "model_reply": None,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error": str(e),
            },
        )
    new_base = (
        str(body.base_url if body.base_url is not None else old_base).strip()
        if has_draft and body is not None
        else old_base
    )
    new_model = (
        str(body.model if body.model is not None else old_model).strip()
        if has_draft and body is not None
        else old_model
    )
    if new_base:
        try:
            new_base = validate_llm_base_url(new_base)
        except ValueError as e:
            return _fail(str(e))
    is_local = bool(
        new_base
        and re.match(
            r"^https?://(localhost|127\.0\.0\.1)(:\d+)?(/|$)", new_base, re.I
        )
    )
    raw_key = (body.api_key or "").strip() if body is not None else ""
    if raw_key and "****" not in raw_key:
        new_key = raw_key
    elif old_base and new_base.rstrip("/") == old_base:
        if old_cipher:
            secret_box = workspace.secret_box
            if secret_box is None or not getattr(secret_box, "is_configured", False):
                return _fail("服务端未配置有效主密钥，无法读取已保存的模型密钥，请重新填写 API Key")
            try:
                new_key = secret_box.decrypt(old_cipher)
            except Exception:  # noqa: BLE001
                return _fail("已保存的模型密钥无法解密，请重新填写 API Key")
        else:
            new_key = ""
    elif not is_local and old_base and new_base.rstrip("/") != old_base:
        return _fail("更换服务地址（Base URL）后请重新填写对应的 API Key 再测试。")
    else:
        new_key = ""
    if not new_base or not new_model or (not new_key and not is_local):
        return _fail(
            "请填写完整的服务地址（Base URL）、API Key 和模型名（本地 Ollama 可留空 Key）。"
        )
    headers = {"Content-Type": "application/json"}
    if new_key:
        headers["Authorization"] = f"Bearer {new_key}"
    payload = {
        "model": new_model,
        "messages": [{"role": "user", "content": "请只回复两个字母：OK"}],
        "max_tokens": 10,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{new_base}/chat/completions", headers=headers, json=payload
            )
            if (
                resp.status_code in (400, 422)
                and "reasoning_effort" in payload
                and "reasoning_effort" in (resp.text or "").lower()
            ):
                payload.pop("reasoning_effort", None)
                resp = await client.post(
                    f"{new_base}/chat/completions", headers=headers, json=payload
                )
        if resp.status_code != 200:
            # 不回显上游响应正文，避免泄露请求头/用户内容/密钥
            return _fail(f"上游接口返回 HTTP {resp.status_code}")
        data = resp.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        message = (
            choices[0].get("message") if isinstance(choices, list) and choices else None
        )
        content = message.get("content") if isinstance(message, dict) else ""
        reply = str(content or "").strip() or "OK"
        return JSONResponse(
            {
                "ok": True,
                "model_reply": reply[:100],
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error": None,
            }
        )
    except httpx.TimeoutException:
        return _fail("连接超时（15 秒未响应），请检查 Base URL 是否可达")
    except Exception:  # noqa: BLE001
        return _fail("请求失败，请检查 Base URL 与网络连通性")


# ----------------------------------------------------

# ----------------------------------------------------
# 5. 公开首页、管理后台静态页与 /app 前端 SPA 托管
# ----------------------------------------------------
_HOME_PAGE_SCRIPT = """(function () {
    var frame = document.querySelector('.lf-stage');
    if (!frame) return;
    var card = frame.firstElementChild;
    var buffer = 84, limit = 8;
    var x = 0, y = 0, tx = 0, ty = 0, id = 0, last = 0;
    var bounds, radius;
    var reducedMotion = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

    function isReduced() {
        return Boolean(reducedMotion && reducedMotion.matches);
    }

    function animate(now) {
        if (isReduced()) { reset(); return; }
        var dt = Math.max(0, Math.min(now - last, 64));
        last = now;
        // 与帧率无关的指数阻尼：离开时回位更慢，靠近时跟随更紧
        var alpha = 1 - Math.exp(-dt / (tx || ty ? 68 : 124));
        x += (tx - x) * alpha;
        y += (ty - y) * alpha;
        var done = Math.hypot(tx - x, ty - y) < 0.003;
        if (done) { x = tx; y = ty; }
        var angle = Math.hypot(x, y);
        if (angle) {
            card.style.transform = 'perspective(640px) rotate3d(' + x + ',' + y + ',0,' + angle + 'deg)';
            card.style.setProperty('--sx', (50 + y * 4.5).toFixed(2) + '%');
            card.style.setProperty('--sy', (36 - x * 4.5).toFixed(2) + '%');
        } else {
            card.style.transform = '';
            card.style.removeProperty('--sx');
            card.style.removeProperty('--sy');
        }
        id = done ? 0 : requestAnimationFrame(animate);
    }

    function aim(a, b) {
        tx = a; ty = b;
        if (isReduced()) { reset(); return; }
        if (!id && (x !== tx || y !== ty)) {
            last = performance.now();
            id = requestAnimationFrame(animate);
        }
    }

    function measure() {
        bounds = frame.getBoundingClientRect();
        radius = Math.min(parseFloat(getComputedStyle(frame).borderTopLeftRadius), bounds.height / 2);
        aim(0, 0);
    }

    function follow(event) {
        if (isReduced()) return;
        if (event.pointerType && event.pointerType !== 'mouse') return;
        if (event.sourceCapabilities && event.sourceCapabilities.firesTouchEvents) return;
        // 始终以静止外框为基准，沿圆角轮廓计算缓冲带距离；鼠标在卡片哪侧，卡片就朝相反方向倾斜躲开
        var w = bounds.width / 2, h = bounds.height / 2;
        var dx = event.clientX - bounds.left - w;
        var dy = event.clientY - bounds.top - h;
        var d = Math.hypot(
            Math.max(0, Math.abs(dx) - w + radius),
            Math.max(0, Math.abs(dy) - h + radius)
        ) - radius;
        if (d >= buffer) return center();
        var t = Math.max(0, d) / buffer;
        var u = dx / w, v = dy / h;
        var r = Math.hypot(u, v);
        if (!r) return center();
        var angle = limit * Math.sin(Math.min(1, r) * Math.PI / 2);
        var gain = angle * (1 - t * t * (3 - 2 * t)) / r;
        aim(-v * gain, u * gain);
    }

    function center() { aim(0, 0); }

    function reset() {
        cancelAnimationFrame(id);
        id = 0; x = y = tx = ty = 0;
        card.style.transform = '';
        card.style.removeProperty('--sx');
        card.style.removeProperty('--sy');
    }

    measure();
    if (reducedMotion && reducedMotion.addEventListener) {
        reducedMotion.addEventListener('change', function () {
            if (isReduced()) reset();
        });
    }
    window.addEventListener('pointerdown', function (event) {
        if (event.pointerType === 'touch') reset();
    }, { passive: true });
    window.addEventListener('resize', measure);
    var pointers = 'PointerEvent' in window;
    window.addEventListener(pointers ? 'pointermove' : 'mousemove', follow, { passive: true });
    document.documentElement.addEventListener(pointers ? 'pointerleave' : 'mouseleave', center);
    window.addEventListener('pointercancel', center);
    window.addEventListener('blur', center);
    document.addEventListener('visibilitychange', reset);
})();"""


_BRAND_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="8" fill="#4f46e5"/>'
    '<path d="M9.5 22.5A2.5 2.5 0 0 1 12 20h10.5V7.5H12A2.5 2.5 0 0 0 9.5 10v12.5z" '
    'fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M9.5 22.5V24a1 1 0 0 0 1 1h12" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round"/>'
    '</svg>'
)


def _render_blank_homepage(nonce: str = "") -> str:
    """对外公开首页：白色背景上的 LearnFlow 悬浮卡片（指针连续跟随、阻尼回弹），底部固定备案号与链接。"""
    site = admin_db.get_site_settings()

    def _filing_link(number: str, url: str) -> str:
        num = (number or "").strip()
        if not num:
            return ""
        safe_num = html.escape(num)
        link = (url or "").strip()
        if link:
            try:
                parsed = urllib.parse.urlsplit(link)
                if parsed.scheme.lower() in ("http", "https") and parsed.netloc and not parsed.username:
                    return (
                        f'<a href="{html.escape(link, quote=True)}" target="_blank" '
                        f'rel="noopener noreferrer">{safe_num}</a>'
                    )
            except Exception:  # noqa: BLE001
                pass
        return f"<span>{safe_num}</span>"

    items = [
        _filing_link(site.get("icp_number", ""), site.get("icp_url", "")),
        _filing_link(site.get("police_number", ""), site.get("police_url", "")),
    ]
    links = [x for x in items if x]
    footer = (
        '<footer class="filing">' + '<span class="sep">·</span>'.join(links) + "</footer>"
        if links
        else ""
    )
    app_entry = (
        '<a class="app-entry" href="/app/">进入学习 <span aria-hidden="true">→</span></a>'
        if str(site.get("show_app_entry") or "0") == "1"
        else ""
    )
    script_tag = f'<script nonce="{nonce}">{_HOME_PAGE_SCRIPT}</script>'
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="robots" content="noindex,nofollow">
    <link rel="icon" type="image/svg+xml" href="/favicon.svg">
    <title>LearnFlow</title>
    <style>
        :root {{ color-scheme: light; }}
        * {{ box-sizing: border-box; }}
        html, body {{ margin: 0; padding: 0; }}
        ::selection {{ background: rgba(79, 70, 229, 0.14); color: #1e1b4b; }}
        body {{
            min-height: 100vh;
            min-height: 100dvh;
            position: relative;
            display: grid;
            place-items: center;
            padding-bottom: 72px;
            overflow: hidden;
            background: radial-gradient(ellipse 68% 58% at 50% 48%, #f4f7ff 0%, #fafcff 50%, #ffffff 100%);
            color: #0f172a;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, "PingFang SC", "Microsoft YaHei", sans-serif;
            -webkit-font-smoothing: antialiased;
        }}
        body::before {{
            content: "";
            position: fixed;
            inset: 0;
            background-image: radial-gradient(rgba(15, 23, 42, 0.036) 1px, transparent 1px);
            background-size: 24px 24px;
            mask-image: radial-gradient(ellipse 62% 58% at 50% 48%, #000 0%, transparent 74%);
            -webkit-mask-image: radial-gradient(ellipse 62% 58% at 50% 48%, #000 0%, transparent 74%);
            pointer-events: none;
            z-index: 0;
        }}
        .lf-stage {{
            width: min(480px, 86vw, 135vh);
            aspect-ratio: 1.92;
            position: relative;
            isolation: isolate;
            container-type: inline-size;
            border-radius: clamp(16px, 6vw, 34px);
            z-index: 1;
        }}
        .lf-stage::after {{
            content: "";
            position: absolute;
            inset: 10% 5% 2%;
            background: rgba(59, 91, 219, 0.08);
            filter: blur(14px);
            pointer-events: none;
            border-radius: inherit;
            z-index: -1;
            box-shadow:
                0 12px 28px rgba(15, 23, 42, 0.07),
                0 28px 56px rgba(59, 91, 219, 0.10),
                0 46px 88px rgba(79, 70, 229, 0.08);
        }}
        .lf-stage::before {{
            content: "";
            position: absolute;
            inset: 94% 14% -12%;
            border-radius: 50%;
            background: rgba(15, 23, 42, 0.14);
            filter: blur(18px);
            pointer-events: none;
            z-index: -1;
        }}
        .lf-card {{
            margin: 0;
            position: absolute;
            inset: 0;
            display: grid;
            place-items: center;
            overflow: hidden;
            border: 1px solid rgba(203, 213, 225, 0.85);
            border-radius: inherit;
            background: linear-gradient(155deg, #ffffff 10%, #fbfcff 58%, #f1f5ff 100%);
            transform-origin: 50% 50%;
            box-shadow:
                inset 0 1px 0 rgba(255, 255, 255, 0.98),
                inset 0 -2px 6px rgba(99, 102, 241, 0.06);
            font: 800 min(62px, 11vw, 17vh)/1.2 "Segoe UI", system-ui, -apple-system, sans-serif;
            font-size: 13cqw;
            letter-spacing: -0.045em;
        }}
        .lf-card::before {{
            content: "";
            position: absolute;
            inset: 0;
            border-radius: inherit;
            background: radial-gradient(
                circle at var(--sx, 50%) var(--sy, 36%),
                rgba(255, 255, 255, 0.85) 0%,
                rgba(255, 255, 255, 0) 58%
            );
            pointer-events: none;
        }}
        .lf-title {{
            position: relative;
            margin: 0;
            padding-inline: 0.06em;
            background: linear-gradient(108deg, #2563eb 4%, #4f46e5 52%, #6366f1 98%);
            background-clip: text;
            -webkit-background-clip: text;
            color: transparent;
            -webkit-text-fill-color: transparent;
        }}
        @media (forced-colors: active) {{
            .lf-card {{ border-color: CanvasText; background: Canvas; }}
            .lf-card::before {{ display: none; }}
            .lf-title {{ color: CanvasText; -webkit-text-fill-color: CanvasText; }}
        }}
        .filing {{
            position: fixed;
            left: 0;
            right: 0;
            bottom: 0;
            width: 100%;
            padding: 12px 14px calc(12px + env(safe-area-inset-bottom, 0px));
            text-align: center;
            color: #64748b;
            font-size: 12px;
            line-height: 1.8;
            font-variant-numeric: tabular-nums;
            overflow-wrap: anywhere;
            z-index: 3;
        }}
        .filing a {{
            color: #475569;
            text-decoration: none;
            margin: 0 4px;
            display: inline-block;
            border-radius: 4px;
            text-underline-offset: 3px;
            transition: color 0.15s ease;
        }}
        .filing a:hover {{ color: #4f46e5; text-decoration: underline; }}
        .filing a:focus-visible {{ outline: 2px solid #4f46e5; outline-offset: 2px; }}
        .filing .sep {{ margin: 0 8px; color: #cbd5e1; }}
        .home-wrap {{
            position: relative;
            z-index: 1;
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 28px;
        }}
        .app-entry {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 7px 16px;
            border-radius: 999px;
            border: 1px solid rgba(203, 213, 225, 0.9);
            background: rgba(255, 255, 255, 0.88);
            color: #334155;
            font-size: 13.5px;
            font-weight: 500;
            text-decoration: none;
            transition: color 0.15s ease, border-color 0.15s ease, background-color 0.15s ease;
        }}
        .app-entry:hover {{
            color: #4f46e5;
            border-color: #c7d2fe;
            background: #eef2ff;
        }}
        .app-entry:focus-visible {{ outline: 2px solid #4f46e5; outline-offset: 2px; }}
        @media (max-width: 420px) {{
            body {{ padding-bottom: 76px; }}
            .lf-stage {{ width: min(86vw, 135vh); }}
        }}
    </style>
</head>
<body>
<div class="home-wrap">
<main class="lf-stage"><h1 class="lf-card"><span class="lf-title">LearnFlow</span></h1></main>
{app_entry}
</div>
{footer}
{script_tag}
</body>
</html>"""


def _homepage_csp(nonce: str) -> str:
    """公开首页内联脚本使用单次 nonce 放行，其余保持默认安全基线。"""
    return (
        "default-src 'self'; "
        f"script-src 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )


def _render_app_unavailable_page() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>LearnFlow</title></head>
<body style="font-family: sans-serif; padding: 32px;">前端页面尚未构建，请重新构建服务端镜像后访问 /app/。</body></html>"""


def _spa_file_response(target: Path, static_root: Path, url_path: str) -> Optional[FileResponse]:
    """在 static_root 内安全定位静态文件并返回响应（越界 403，缺失 None）。"""
    try:
        resolved = target.resolve()
        resolved.relative_to(static_root)
    except ValueError:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not resolved.is_file():
        return None
    media_type, _ = mimetypes.guess_type(str(resolved))
    name = resolved.name.lower()
    headers: dict[str, str] = {}
    if name == "sw.js":
        media_type = "application/javascript"
        headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        headers["Service-Worker-Allowed"] = url_path.rsplit("/", 1)[0] + "/"
    elif name == "manifest.webmanifest":
        media_type = "application/manifest+json"
        headers["Cache-Control"] = "no-cache"
    return FileResponse(resolved, media_type=media_type, headers=headers)


@app.get("/", include_in_schema=False)
async def serve_public_homepage():
    """公开首页：白色背景 LearnFlow 悬浮卡片 + 底部备案号。"""
    nonce = secrets.token_urlsafe(16)
    return HTMLResponse(
        content=_render_blank_homepage(nonce),
        headers={
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
            "Content-Security-Policy": _homepage_csp(nonce),
        },
    )


@app.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    return Response(
        content=_BRAND_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    ico_path = (settings.static_dir / "favicon.ico").resolve()
    try:
        ico_path.relative_to(settings.static_dir.resolve())
        if ico_path.is_file():
            return FileResponse(ico_path, media_type="image/x-icon", headers={"Cache-Control": "public, max-age=86400"})
    except ValueError:
        pass
    return Response(
        content=_BRAND_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    return Response(content="User-agent: *\nDisallow: /\n", media_type="text/plain")


@app.get("/admin", include_in_schema=False)
@app.get("/admin/", include_in_schema=False)
@app.get("/admin/{rest:path}", include_in_schema=False)
async def serve_admin_ui(rest: str = ""):
    """管理后台独立静态界面（/admin 与 /admin/assets/*）。"""
    index_html = ADMIN_UI_DIR / "index.html"
    if rest:
        target = (ADMIN_UI_DIR / rest.lstrip("/")).resolve()
        try:
            target.relative_to(ADMIN_UI_DIR)
        except ValueError:
            raise HTTPException(status_code=403, detail="Forbidden")
        if target.is_file():
            media_type, _ = mimetypes.guess_type(str(target))
            return FileResponse(
                target,
                media_type=media_type,
                headers={"Cache-Control": "no-store"},
            )
    if not index_html.is_file():
        raise HTTPException(status_code=404, detail="Admin UI not found")
    return FileResponse(
        index_html, media_type="text/html", headers={"Cache-Control": "no-store"}
    )


@app.get("/app", include_in_schema=False)
async def redirect_app_trailing_slash(request: Request):
    """无尾斜杠 /app 统一重定向到 /app/，确保落在 Service Worker scope 内。"""
    qs = request.url.query
    target = f"/app/?{qs}" if qs else "/app/"
    return RedirectResponse(url=target, status_code=307)


@app.get("/app/", include_in_schema=False)
@app.get("/app/{static_file:path}", include_in_schema=False)
async def serve_app_spa(static_file: str = ""):
    """LearnFlow 网页 SPA（挂载在 /app/，由 API key 鉴权进入）。

    issue 26：无论构建基路径是 / 还是 /app/，都以静态目录中 index.html 引用的
    基路径为准；/app/* 始终可访问静态资源与 SPA 回退（/app/ 子路径部署）。
    """
    static_root = settings.static_dir.resolve()
    if static_file:
        target_path = (static_root / static_file).resolve()
        try:
            target_path.relative_to(static_root)
        except ValueError:
            raise HTTPException(status_code=403, detail="Forbidden")
        if target_path.is_file():
            resp = _spa_file_response(target_path, static_root, "/app/" + static_file)
            if resp is not None:
                return resp
        if static_file.startswith(("assets/", "icons/")):
            raise HTTPException(status_code=404, detail="Not Found")

    index_html = static_root / "index.html"
    if index_html.is_file():
        return FileResponse(
            index_html, media_type="text/html", headers={"Cache-Control": "no-cache"}
        )
    return HTMLResponse(content=_render_app_unavailable_page(), status_code=503)


def run():
    """CLI 启动命令入口。"""
    import uvicorn

    # uvicorn 默认开启 ProxyHeadersMiddleware 且信任 127.0.0.1/::1，会先改写
    # scope 的 client/scheme，绕过显式 TRUSTED_PROXIES 校验；此处关闭，统一由
    # server.proxy_trust 按可信代理链解析来源 IP 与 HTTPS。
    uvicorn.run(
        "server.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    run()
