"""数据同步与中转服务器状态 API。

端点：
- POST /api/relay/sync/push：接收本地客户端上传的结构化数据并写入云端 SQLite。
- GET /api/relay/sync/pull：从云端拉取已同步的全部结构化数据。
- GET /api/relay/status：获取中转服务端状态、本地 Worker 连接状态、AI 模式、Token 鉴权状态及云端存储统计。
- GET /api/relay/ai-mode：获取当前服务端的 AI 模式与内置大模型配置。
- POST /api/relay/ai-mode：动态切换 AI 模式（cloud/local/auto）及热更新服务端大模型配置。
- GET /api/relay/health 或 /health：健康检查接口。
"""
import io
import json
import logging
import re
import urllib.parse
import zipfile
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from server.admin_db import admin_db
from server.auth import require_token
from server.config import settings
from server.db import relay_db
from server.llm import resolve_effective_ai_mode, server_llm_service, validate_llm_base_url
from server.tenancy import (
    SCENE_OVERRIDE_NAMES,
    get_current_ai_usage_summary,
    get_current_auth,
    get_current_llm_config,
    get_current_user_id,
    mask_key,
    save_current_llm_config,
)
from server.tunnel import tunnel_manager

logger = logging.getLogger("server.api_sync")

router = APIRouter(prefix="/api/relay", tags=["relay"])


def _clamp_mastery_threshold(value: Any) -> Optional[int]:
    """掌握阈值 1–5 夹取；None/非法值返回 None（缺省不覆盖云端已有值）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return max(1, min(5, n))


class SyncPushPayload(BaseModel):
    courses: Optional[list[dict[str, Any]]] = None
    documents: Optional[list[dict[str, Any]]] = None
    bank_courses: Optional[list[dict[str, Any]]] = None
    banks: Optional[list[dict[str, Any]]] = None
    question_banks: Optional[list[dict[str, Any]]] = None
    bank_questions: Optional[list[dict[str, Any]]] = None
    questions: Optional[list[dict[str, Any]]] = None
    bank_attempts: Optional[list[dict[str, Any]]] = None
    attempts: Optional[list[dict[str, Any]]] = None
    mistakes: Optional[list[dict[str, Any]]] = None
    wrong_questions: Optional[list[dict[str, Any]]] = None
    mindmaps: Optional[list[dict[str, Any]]] = None
    annotations: Optional[list[dict[str, Any]]] = None
    learner_profile: Optional[dict[str, Any]] = None
    # 桌面端掌握阈值偏好（1–5）；缺省/非法不覆盖云端值
    bank_mastery_threshold: Optional[int] = Field(default=None, ge=1, le=5)
    synced_at: Optional[str] = None

    @field_validator("bank_mastery_threshold", mode="before")
    @classmethod
    def _clamp_threshold(cls, v):
        return _clamp_mastery_threshold(v)

    class Config:
        extra = "allow"


class SceneOverrideInput(BaseModel):
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None


class AiModeUpdateRequest(BaseModel):
    ai_mode: Optional[Literal["cloud", "local", "auto"]] = None
    server_llm_base_url: Optional[str] = None
    server_llm_api_key: Optional[str] = None
    server_llm_model: Optional[str] = None
    scenes: Optional[dict[str, SceneOverrideInput]] = None


async def _read_sync_body(request: Request) -> dict[str, Any]:
    max_bytes = settings.max_relay_body_bytes
    cl = request.headers.get("content-length")
    if cl:
        try:
            if int(cl) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"同步请求体超过上限 ({max_bytes} 字节)",
                )
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"同步请求体超过上限 ({max_bytes} 字节)",
            )
        chunks.append(chunk)
    try:
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="同步请求体必须为合法 JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="同步请求体必须为 JSON 对象")
    return data


@router.post("/sync/push")
async def sync_push(
    request: Request,
    _: bool = Depends(require_token),
):
    """接收本地客户端上传的结构化数据，批量保存至云端 SQLite。"""
    payload = await _read_sync_body(request)
    # 新字段只有单标量：在入口处校验/夹取，避免异常值或缺失覆盖云端已有阈值
    if "bank_mastery_threshold" in payload:
        clamped = _clamp_mastery_threshold(payload.get("bank_mastery_threshold"))
        if clamped is None:
            payload.pop("bank_mastery_threshold", None)
        else:
            payload["bank_mastery_threshold"] = clamped
    try:
        result = await relay_db.save_sync_payload(payload)
        return {
            "ok": True,
            "message": "数据同步成功",
            "synced_at": result["synced_at"],
            "counts": result["counts"],
            "unsupported_sync": result.get("unsupported_sync", []),
        }
    except Exception as e:
        logger.exception("数据落库异常")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="数据落库异常",
        ) from e


@router.get("/sync/pull")
async def sync_pull(_: bool = Depends(require_token)):
    """从云端拉取已存储的全部数据包（供本地客户端同步拉取合并）。"""
    try:
        data = await relay_db.get_sync_payload()
        return {
            "ok": True,
            **data,
        }
    except Exception as e:
        logger.exception("数据拉取失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="数据拉取失败",
        ) from e


class AiModeTestRequest(BaseModel):
    server_llm_base_url: Optional[str] = None
    server_llm_api_key: Optional[str] = None
    server_llm_model: Optional[str] = None
    scene: Optional[Literal["vision", "light"]] = None


def _public_scenes(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw_scenes = cfg.get("scenes") or {}
    out: dict[str, dict[str, Any]] = {}
    for s_name in SCENE_OVERRIDE_NAMES:
        sc = raw_scenes.get(s_name) or {}
        out[s_name] = {
            "base_url": str(sc.get("base_url") or ""),
            "model": str(sc.get("model") or ""),
            "has_api_key": bool(sc.get("has_api_key")),
            "api_key_masked": str(sc.get("api_key_masked") or ""),
            "configured": bool(sc.get("configured")),
        }
    return out


def _current_user_public() -> Optional[dict[str, Any]]:
    uid = get_current_user_id()
    if not uid:
        return None
    auth = get_current_auth() or {}
    user = admin_db.get_api_user_by_id(uid)
    if user:
        return {
            "id": str(user["id"]),
            "name": user.get("name", ""),
            "key_prefix": user.get("key_prefix", ""),
            "note": user.get("note", ""),
        }
    return {
        "id": uid,
        "name": str(auth.get("user_name") or ""),
        "key_prefix": "",
        "note": "",
    }


def _safe_filename(name: str, fallback: str = "item") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "").strip()).strip(". ")
    return (cleaned[:60] or fallback)


def _ai_mode_payload(cfg: dict[str, Any], include_usage: bool = True) -> dict[str, Any]:
    decision = resolve_effective_ai_mode(cfg)
    payload: dict[str, Any] = {
        "ok": True,
        "ai_mode": cfg["ai_mode"],
        "effective_ai_mode": decision["effective_ai_mode"],
        "ai_available": decision["available"],
        "ai_unavailable_reason": decision["reason"],
        "server_llm_configured": cfg["configured"],
        "server_llm_model": cfg["model"],
        "server_llm_base_url": cfg["base_url"],
        "server_llm_api_key_masked": mask_key(cfg["api_key"]),
        "worker_online": tunnel_manager.is_worker_online(),
        "scenes": _public_scenes(cfg),
    }
    if include_usage:
        payload["ai_usage"] = get_current_ai_usage_summary(30)
    return payload


@router.get("/me")
async def get_current_relay_user(_: bool = Depends(require_token)):
    """返回当前访问密钥对应的脱敏账号信息（仅自己可见）。"""
    return {"ok": True, "user": _current_user_public()}


@router.get("/export")
async def export_current_user_data(
    format: Literal["zip", "json"] = "zip",
    _: bool = Depends(require_token),
):
    """导出当前用户的云端学习数据快照（ZIP 含 JSON + Markdown 讲义，或纯 JSON）。"""
    payload = await relay_db.get_sync_payload()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    if format == "json":
        filename = f"learnflow-cloud-backup-{stamp}.json"
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        encoded = urllib.parse.quote(filename)
        return Response(
            content=raw,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{encoded}"},
        )

    buf = io.BytesIO()
    courses_by_id = {
        str(c.get("id")): c for c in (payload.get("courses") or []) if isinstance(c, dict) and c.get("id")
    }
    docs = [d for d in (payload.get("documents") or []) if isinstance(d, dict)]
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("backup.json", json.dumps(payload, ensure_ascii=False, indent=2))
        per_course_idx: dict[str, int] = {}
        used_paths: set[str] = set()
        for doc in docs:
            cid = str(doc.get("course_id") or "uncategorized")
            course = courses_by_id.get(cid)
            course_dir = _safe_filename(course.get("title", "") if course else "", "未分类课程")
            per_course_idx[cid] = per_course_idx.get(cid, 0) + 1
            order = doc.get("chapter_index")
            try:
                num = int(order) if order is not None else per_course_idx[cid]
            except (TypeError, ValueError):
                num = per_course_idx[cid]
            title = _safe_filename(str(doc.get("title") or ""), f"chapter-{num}")
            rel = f"courses/{course_dir}/{num:02d}-{title}.md"
            if rel in used_paths:
                suffix = _safe_filename(str(doc.get("id") or per_course_idx[cid]), str(per_course_idx[cid]))[:8]
                rel = f"courses/{course_dir}/{num:02d}-{title}-{suffix}.md"
            used_paths.add(rel)
            content = str(doc.get("content_md") or doc.get("content") or "")
            zf.writestr(rel, content)
    filename = f"learnflow-cloud-export-{stamp}.zip"
    encoded = urllib.parse.quote(filename)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{encoded}"},
    )


@router.get("/ai-mode")
@router.get("/server-llm")
async def get_ai_mode():
    """获取当前账号的 AI 执行模式、私有云端大模型配置与个人 AI 用量。"""
    return _ai_mode_payload(get_current_llm_config())


@router.post("/ai-mode")
@router.put("/ai-mode")
@router.post("/server-llm")
@router.put("/server-llm")
async def update_ai_mode(
    req: AiModeUpdateRequest,
    _: bool = Depends(require_token),
):
    """更新当前账号自己的云端大模型配置（对其他用户与管理后台均不可见）。"""
    updates: dict[str, Optional[str]] = {}
    if req.ai_mode is not None:
        updates["ai_mode"] = req.ai_mode
    if req.server_llm_base_url is not None:
        try:
            updates["server_llm_base_url"] = validate_llm_base_url(req.server_llm_base_url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    if req.server_llm_api_key is not None:
        updates["server_llm_api_key"] = req.server_llm_api_key.strip()
    if req.server_llm_model is not None:
        updates["server_llm_model"] = req.server_llm_model.strip()
    if req.scenes:
        for s_name, sc in req.scenes.items():
            if s_name not in SCENE_OVERRIDE_NAMES or sc is None:
                continue
            if sc.base_url is not None:
                raw_url = sc.base_url.strip()
                if raw_url:
                    try:
                        updates[f"server_llm_{s_name}_base_url"] = validate_llm_base_url(raw_url)
                    except ValueError as e:
                        raise HTTPException(status_code=400, detail=f"{s_name} 场景 {e}") from e
                else:
                    updates[f"server_llm_{s_name}_base_url"] = ""
            if sc.api_key is not None:
                updates[f"server_llm_{s_name}_api_key"] = sc.api_key.strip()
            if sc.model is not None:
                updates[f"server_llm_{s_name}_model"] = sc.model.strip()

    cfg = save_current_llm_config(updates)
    payload = _ai_mode_payload(cfg)
    payload["message"] = f"AI 配置已更新并保存到当前账号 (当前模式: {cfg['ai_mode']})"
    return payload


@router.get("/ai-usage")
async def get_ai_usage(days: int = 30, _: bool = Depends(require_token)):
    """当前账号自己的云端 AI 用量统计（管理员不可见）。"""
    return get_current_ai_usage_summary(days)


@router.post("/ai-mode/test")
@router.post("/server-llm/test")
async def test_server_llm_connection(
    req: AiModeTestRequest,
    _: bool = Depends(require_token),
):
    """在线测试当前账号的大模型配置连通性；未填写的字段使用已保存配置。"""
    result = await server_llm_service.test_connection(
        base_url=(req.server_llm_base_url or None),
        api_key=(req.server_llm_api_key if req.server_llm_api_key not in (None, "") else None),
        model=(req.server_llm_model or None),
        scene_override=req.scene,
    )
    return result


class RelayConfigUpdateRequest(BaseModel):
    ai_mode: Optional[str] = None
    enabled: Optional[bool] = None
    server_url: Optional[str] = None
    server_token: Optional[str] = None
    token: Optional[str] = None
    auto_sync: Optional[bool] = None


def _config_payload() -> dict[str, Any]:
    cfg = get_current_llm_config()
    tunnel_status = tunnel_manager.get_status()
    worker_online = tunnel_status["online"]
    configured_ai_mode = cfg["ai_mode"]
    # issue 25：effective_ai_mode 与调度器 dispatch_ai_request 同一决策逻辑；
    # local 模式节点离线时返回 unavailable + 原因，不再误显示 cloud。
    decision = resolve_effective_ai_mode(cfg)
    effective_ai_mode = decision["effective_ai_mode"]
    return {
        "is_relay_server": True,
        "role": "server",
        "service": "LearnFlow-Relay-Server",
        "enabled": True,
        "status": "running",
        "server_url": "",
        "token": "",
        "ai_mode": configured_ai_mode,
        "effective_ai_mode": effective_ai_mode,
        "ai_available": decision["available"],
        "ai_unavailable_reason": decision["reason"],
        "worker_online": worker_online,
        "server_llm_configured": cfg["configured"],
        "server_llm_model": cfg["model"],
        "server_llm_base_url": cfg["base_url"],
        "current_user": _current_user_public(),
    }


@router.get("/config")
async def relay_server_config():
    """获取当前账号视角下的中转与运行配置。"""
    return _config_payload()


@router.post("/config")
@router.put("/config")
async def update_relay_server_config(
    req: RelayConfigUpdateRequest,
    _: bool = Depends(require_token),
):
    """更新当前账号的 AI 执行模式（服务端地址/Token 由部署配置管理，忽略）。"""
    if req.ai_mode is not None:
        mode = req.ai_mode.strip().lower()
        if mode in ("auto", "local", "cloud"):
            save_current_llm_config({"ai_mode": mode})
    return _config_payload()


@router.get("/status")
async def relay_status():
    """获取当前账号的中转运行状态（Worker、AI 配置与个人数据存储指标）。"""
    tunnel_status = tunnel_manager.get_status()
    db_stats = await relay_db.get_db_stats()
    worker_online = tunnel_status["online"]
    cfg = get_current_llm_config()
    configured_ai_mode = cfg["ai_mode"]
    decision = resolve_effective_ai_mode(cfg)
    effective_ai_mode = decision["effective_ai_mode"]

    return {
        "is_relay_server": True,
        "role": "server",
        "status": "running",
        "service": "LearnFlow-Relay-Server",
        "version": settings.server_version,
        "server_time": datetime.now(timezone.utc).isoformat(),
        "auth": {
            "required": True,
            "enabled": True,
        },
        "ai": {
            "mode": configured_ai_mode,
            "effective_mode": effective_ai_mode,
            "available": decision["available"],
            "unavailable_reason": decision["reason"],
            "server_llm_configured": cfg["configured"],
            "server_llm_model": cfg["model"],
            "server_llm_base_url": cfg["base_url"],
        },
        "tunnel": {
            "worker_online": worker_online,
            "worker_count": tunnel_status["worker_count"],
            "worker_info": tunnel_status["worker_info"],
        },
        "worker_online": worker_online,
        "effective_ai_mode": effective_ai_mode,
        "ai_available": decision["available"],
        "ai_unavailable_reason": decision["reason"],
        "storage": {
            "db_path": str(relay_db.db_path),
            "stats": db_stats,
        },
        "current_user": _current_user_public(),
    }


@router.get("/health")
async def relay_health():
    """轻量级探针检测（公开）。"""
    return {
        "status": "ok",
        "service": "LearnFlow-Relay-Server",
        "worker_online": tunnel_manager.is_worker_online(),
        "ai_mode": "per-user",
        "auth_enabled": True,
    }
