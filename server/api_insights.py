"""云端仪表盘、统计画像与学习者画像路由（批次 3 最后一轮）。

所有数据读取/写入认证租户的 ``learnflow.db``；写接口按请求 ID 幂等。
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from server import insights_store, profile_store
from server.api_courses import _request_id
from server.api_practice import _persist_idempotent
from server.course_store import canonical_digest
from server.profile_store import ProfileNotFoundError
from server.workspace import get_current_server_workspace

router = APIRouter(tags=["insights"])


class LearnerProfileUpdateIn(BaseModel):
    background_summary: Optional[str] = None
    socratic_mode: Optional[bool] = None


async def _write(
    workspace: Any,
    *,
    operation: str,
    request_id: Optional[str],
    digest: str,
    action: Any,
) -> JSONResponse:
    async def wrapped(db):
        try:
            return await action(db)
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=wrapped,
    )


# ----------------------------------------------------
# 仪表盘
# ----------------------------------------------------
@router.get("/api/dashboard/summary")
async def dashboard_summary():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await insights_store.dashboard_summary(db)


@router.get("/api/dashboard/bank-heatmap")
async def dashboard_bank_heatmap(weeks: int = Query(default=32, ge=1, le=52)):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await insights_store.bank_heatmap(db, weeks=weeks)


@router.get("/api/dashboard/usage-daily")
async def dashboard_usage_daily(days: int = Query(default=30, ge=1, le=365)):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await insights_store.usage_daily(db, days=days)


# ----------------------------------------------------
# 学习者画像
# ----------------------------------------------------
@router.get("/api/study/profile")
async def get_study_profile():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        profile = await profile_store.get_or_create_profile(db)
        await db.commit()
        return await profile_store.profile_out(db, profile)


@router.put("/api/study/profile")
async def update_study_profile(body: LearnerProfileUpdateIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    fields = body.model_dump(exclude_unset=True)
    digest = canonical_digest({"fields": fields})

    async def action(db):
        profile = await profile_store.update_profile(
            db,
            background_summary=body.background_summary,
            socratic_mode=body.socratic_mode,
        )
        return await profile_store.profile_out(db, profile), 200

    return await _write(
        workspace,
        operation="study.profile.update",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/study/profile/reset")
@router.delete("/api/study/profile/reset")
async def reset_study_profile(request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"op": "reset"})

    async def action(db):
        profile = await profile_store.reset_profile(db)
        return await profile_store.profile_out(db, profile), 200

    return await _write(
        workspace,
        operation="study.profile.reset",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.delete("/api/study/profile/misconceptions/{misconception_id}")
async def remove_study_misconception(misconception_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"misconception_id": misconception_id})

    async def action(db):
        await profile_store.resolve_misconception(db, misconception_id)
        return {"ok": True}, 200

    return await _write(
        workspace,
        operation="study.profile.misconception.delete",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/executions")
async def cloud_code_execution_unavailable():
    """云端不提供代码执行入口，也不转发在线节点。"""
    return JSONResponse(
        status_code=503,
        content={
            "code": "FEATURE_UNAVAILABLE",
            "feature": "code_execution",
            "detail": "网页端暂不支持运行代码，请在桌面客户端运行验证",
        },
    )


@router.get("/api/documents/{document_id}/executions")
async def cloud_code_execution_history_unavailable(document_id: str):
    """云端不提供代码执行历史入口。"""
    del document_id
    return JSONResponse(
        status_code=503,
        content={
            "code": "FEATURE_UNAVAILABLE",
            "feature": "code_execution",
            "detail": "网页端暂不支持运行代码，无云端执行记录",
        },
    )


__all__ = ["router"]
