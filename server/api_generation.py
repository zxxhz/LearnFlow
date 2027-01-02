"""云端课程生产路由（批次 2 首轮）。

对接桌面前端 DTO：
- POST   /api/courses                       主题建课（同步生成大纲，写租户任务/attempt 用量）
- PUT    /api/courses/{id}/outline          编辑大纲
- POST   /api/courses/{id}/generate         异步逐章持久化生成
- GET    /api/courses/{id}/progress         进度 SSE（先订阅后快照，携带持久化序号）
- POST   /api/documents/{id}/regenerate     章节失败确认重试 / 用户主动重生成
- GET    /api/courses/{id}/task             当前任务、步骤与 attempt 用量查询

所有模型配置来自租户 tenant_settings / tenant_secrets，不读取旧 relay.db，
不调用在线桌面节点或 HTTP 隧道。
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from server.api_courses import _request_id
from server.course_store import (
    canonical_digest,
    course_out,
    fetch_course,
    fetch_document,
    fetch_documents,
    get_idempotency,
    insert_idempotency_placeholder,
    update_idempotency,
)
from server.generation_runner import (
    INTERRUPTED_DETAIL,
    create_outline_task,
    fail_outline_task,
    generation_scheduler,
    run_outline_call,
)
from server.generation_store import (
    TERMINAL_TASK_STATUSES,
    TaskGoneError,
    attempt_out,
    create_step,
    create_task,
    emit_event,
    events_after,
    fetch_active_task_for_course,
    fetch_attempts,
    fetch_latest_task_for_course,
    fetch_steps,
    fetch_task,
    new_id,
    publish_event,
    snapshot_for_task,
    step_out,
    task_event_bus,
    task_out,
)
from server.admin_db import now_iso
from server.model_client import ModelError
from server.tenant_config import (
    ModelConfigError,
    load_llm_runtime_config,
)
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_generation")

router = APIRouter(tags=["generation"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}


# ----------------------------------------------------
# 请求模型（与桌面前端 DTO 对齐，新增字段均为可选）
# ----------------------------------------------------
class CourseCreateIn(BaseModel):
    topic: str = Field(min_length=1, max_length=200)
    level: Optional[str] = Field(default=None, max_length=100)
    scope: Optional[str] = Field(default=None, max_length=1000)
    chapter_count: Optional[int] = Field(default=None, ge=1, le=100)

    @field_validator("topic")
    @classmethod
    def _clean_topic(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("请填写学习主题")
        return v


class OutlineItemIn(BaseModel):
    index: int = 0
    title: str = ""
    points: list[str] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("章节标题不能为空")
        return v


class OutlineUpdateIn(BaseModel):
    outline: list[OutlineItemIn] = Field(default_factory=list)


class CourseGenerateIn(BaseModel):
    auto_highlight: Optional[bool] = None
    confirm_retry: bool = False
    confirm_interrupted: bool = False


class RegenerateIn(BaseModel):
    instruction: Optional[str] = Field(default=None, max_length=4000)
    auto_highlight: Optional[bool] = None
    confirm_retry: bool = False
    confirm_interrupted: bool = False


# ----------------------------------------------------
# 辅助
# ----------------------------------------------------
def _error_json(
    status_code: int,
    code: str,
    detail: str,
    extra: Optional[dict[str, Any]] = None,
) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "detail": detail}
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=status_code)


def _model_error_response(exc: ModelConfigError) -> JSONResponse:
    return _error_json(400, getattr(exc, "code", "MODEL_CONFIG_INVALID"), str(exc))


def _normalize_outline(items: list[OutlineItemIn]) -> list[dict[str, Any]]:
    if not items:
        raise HTTPException(status_code=400, detail="大纲不能为空")
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        title = (item.title or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="章节标题不能为空")
        points = [str(p).strip() for p in (item.points or []) if str(p).strip()]
        normalized.append({"index": idx + 1, "title": title, "points": points})
    return normalized


def _parse_outline_raw(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return []
    return parsed if isinstance(parsed, list) else []


def _outline_matches_docs(docs: list[Any], outline: list[dict[str, Any]]) -> bool:
    if len(docs) != len(outline):
        return False
    by_idx = {int(d.get("chapter_index") or 0): d for d in docs}
    for pos, item in enumerate(outline):
        idx = int(item.get("index") or (pos + 1))
        doc = by_idx.get(idx)
        if doc is None or str(doc.get("title") or "") != str(item.get("title") or ""):
            return False
    return True


async def _peek_cached_idempotent(
    workspace: Any, operation: str, request_id: Optional[str], digest: str
) -> Optional[JSONResponse]:
    """在模型调用前先检查幂等记录，避免重复请求再次触发模型费用。"""
    if not request_id:
        return None
    async with workspace.session() as db:
        existing = await get_idempotency(db, operation, request_id)
    if existing is None:
        return None
    if existing["input_digest"] != digest:
        raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
    if not existing["response_json"]:
        raise HTTPException(status_code=409, detail="相同请求 ID 正在处理中，请稍后重试")
    return JSONResponse(
        json.loads(existing["response_json"]),
        status_code=int(existing["status_code"] or 200),
    )


async def _clear_idempotency(
    workspace: Any, operation: str, request_id: Optional[str]
) -> None:
    if not request_id:
        return
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            await db.execute(
                text(
                    "DELETE FROM idempotency_keys WHERE operation = :op "
                    "AND request_id = :rid AND response_json = ''"
                ),
                {"op": operation, "rid": request_id},
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("清理幂等占位失败", exc_info=True)


ActionFn = Callable[
    [Any],
    Any,
]


async def _execute_idempotent(
    workspace: Any,
    *,
    operation: str,
    request_id: Optional[str],
    input_digest: str,
    action: ActionFn,
) -> JSONResponse:
    """短事务内执行写操作；成功响应按 (operation, request_id) 缓存。"""
    attempts = 0
    while True:
        attempts += 1
        rollback_cleanup: Optional[Callable[[], None]] = None
        post_commit: Optional[Callable[[], None]] = None
        try:
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                if request_id:
                    existing = await get_idempotency(db, operation, request_id)
                    if existing is not None:
                        if existing["input_digest"] != input_digest:
                            raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
                        if not existing["response_json"]:
                            raise HTTPException(
                                status_code=409, detail="相同请求 ID 正在处理中，请稍后重试"
                            )
                        return JSONResponse(
                            json.loads(existing["response_json"]),
                            status_code=int(existing["status_code"] or 200),
                        )
                    existing = await insert_idempotency_placeholder(
                        db, operation, request_id, input_digest
                    )
                    if existing is not None:
                        if existing["input_digest"] != input_digest:
                            raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
                        if not existing["response_json"]:
                            raise HTTPException(
                                status_code=409, detail="相同请求 ID 正在处理中，请稍后重试"
                            )
                        return JSONResponse(
                            json.loads(existing["response_json"]),
                            status_code=int(existing["status_code"] or 200),
                        )
                try:
                    result = await action(db)
                    if len(result) == 4:
                        payload, status_code, rollback_cleanup, post_commit = result
                    elif len(result) == 3:
                        payload, status_code, rollback_cleanup = result
                    else:
                        payload, status_code = result
                    if request_id and 200 <= int(status_code) < 300:
                        await update_idempotency(
                            db,
                            operation,
                            request_id,
                            status_code=int(status_code),
                            response_json=json.dumps(payload, ensure_ascii=False),
                        )
                    elif request_id:
                        await db.execute(
                            text(
                                "DELETE FROM idempotency_keys WHERE operation = :op "
                                "AND request_id = :rid AND response_json = ''"
                            ),
                            {"op": operation, "rid": request_id},
                        )
                    await db.commit()
                    if post_commit is not None:
                        post_commit()
                    return JSONResponse(payload, status_code=int(status_code))
                except HTTPException:
                    await db.rollback()
                    raise
                except Exception:
                    await db.rollback()
                    raise
        except HTTPException:
            raise
        except OperationalError as exc:
            if rollback_cleanup is not None:
                try:
                    rollback_cleanup()
                except Exception:  # noqa: BLE001
                    pass
            msg = str(exc).lower()
            if attempts < 3 and ("locked" in msg or "busy" in msg):
                await asyncio.sleep(0.05 * attempts)
                continue
            logger.warning("云端生成写操作失败：%s", operation, exc_info=True)
            raise HTTPException(status_code=503, detail="学习库暂时繁忙，请稍后重试") from exc
        except Exception:
            if rollback_cleanup is not None:
                try:
                    rollback_cleanup()
                except Exception:  # noqa: BLE001
                    pass
            raise


def _confirm_flag(body: Any) -> bool:
    return bool(
        getattr(body, "confirm_retry", False)
        or getattr(body, "confirm_interrupted", False)
    )


def _resume_task_snapshot(
    db: Any, task_id: str, steps: list[Any]
) -> dict[str, Any]:
    updated_task = {
        "id": task_id,
        "status": "pending",
    }
    return {
        "task_id": task_id,
        "status": "pending",
        "steps": [step_out(s) for s in steps],
    }


# ----------------------------------------------------
# POST /api/courses：主题建课，同步生成大纲
# ----------------------------------------------------
@router.post("/api/courses")
async def create_course_by_topic(body: CourseCreateIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    req_dict = body.model_dump()
    digest = canonical_digest(
        {
            "topic": body.topic,
            "level": body.level,
            "scope": body.scope,
            "chapter_count": body.chapter_count,
        }
    )
    operation = "courses.create"
    cached = await _peek_cached_idempotent(workspace, operation, request_id, digest)
    if cached is not None:
        return cached

    try:
        await load_llm_runtime_config(workspace, scene=None)
    except ModelConfigError as exc:
        await _clear_idempotency(workspace, operation, request_id)
        return _model_error_response(exc)

    # 先占位，避免并发同请求 ID 重复调用模型
    if request_id:
        try:
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                existing = await get_idempotency(db, operation, request_id)
                if existing is not None:
                    await db.rollback()
                    if existing["input_digest"] != digest:
                        raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
                    if not existing["response_json"]:
                        raise HTTPException(
                            status_code=409, detail="相同请求 ID 正在处理中，请稍后重试"
                        )
                    return JSONResponse(
                        json.loads(existing["response_json"]),
                        status_code=int(existing["status_code"] or 200),
                    )
                await insert_idempotency_placeholder(db, operation, request_id, digest)
                await db.commit()
        except HTTPException:
            raise

    try:
        task_id, step_id = await create_outline_task(workspace, req_dict)
    except Exception:  # noqa: BLE001
        logger.exception("创建大纲任务失败")
        await _clear_idempotency(workspace, operation, request_id)
        return _error_json(503, "OUTLINE_TASK_FAILED", "创建大纲任务失败，请稍后重试")
    try:
        title, chapters = await run_outline_call(workspace, task_id, step_id, req_dict)
    except ModelConfigError as exc:
        await fail_outline_task(workspace, task_id, step_id, str(exc))
        await _clear_idempotency(workspace, operation, request_id)
        return _model_error_response(exc)
    except ModelError as exc:
        await fail_outline_task(workspace, task_id, step_id, exc.message)
        await _clear_idempotency(workspace, operation, request_id)
        return _error_json(exc.http_status, exc.code, exc.message)
    except asyncio.CancelledError:
        await fail_outline_task(workspace, task_id, step_id, "生成大纲请求已取消")
        await _clear_idempotency(workspace, operation, request_id)
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("生成大纲失败", exc_info=True)
        await fail_outline_task(workspace, task_id, step_id, "生成大纲失败")
        await _clear_idempotency(workspace, operation, request_id)
        return _error_json(502, "OUTLINE_FAILED", "生成大纲失败，请稍后重试")

    now = now_iso()
    course_id = new_id()
    outline_json = json.dumps(chapters, ensure_ascii=False)
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            await db.execute(
                text(
                    "INSERT INTO courses "
                    "(id, title, topic, level, outline, status, course_settings, scope, "
                    " chapter_count, outline_version, created_at, updated_at) "
                    "VALUES (:id, :title, :topic, :level, :outline, 'draft', '{}', "
                    "        :scope, :chapter_count, 1, :created_at, :updated_at)"
                ),
                {
                    "id": course_id,
                    "title": title,
                    "topic": body.topic,
                    "level": body.level,
                    "outline": outline_json,
                    "scope": body.scope,
                    "chapter_count": len(chapters),
                    "created_at": now,
                    "updated_at": now,
                },
            )
            await db.execute(
                text(
                    "UPDATE task_steps SET status = 'done', error = NULL, updated_at = :now "
                    "WHERE id = :id"
                ),
                {"now": now, "id": step_id},
            )
            await db.execute(
                text(
                    "UPDATE generation_tasks SET status = 'done', course_id = :cid, "
                    "updated_at = :now, finished_at = :now WHERE id = :id"
                ),
                {"cid": course_id, "now": now, "id": task_id},
            )
            course_row = await fetch_course(db, course_id)
            if course_row is None:
                raise RuntimeError("课程创建后读取失败")
            payload = {"course": course_out(course_row), "outline": chapters}
            if request_id:
                await update_idempotency(
                    db,
                    operation,
                    request_id,
                    status_code=200,
                    response_json=json.dumps(payload, ensure_ascii=False),
                )
            await db.commit()
        return JSONResponse(payload)
    except Exception:  # noqa: BLE001
        logger.exception("保存大纲课程失败")
        await fail_outline_task(workspace, task_id, step_id, "保存课程失败")
        await _clear_idempotency(workspace, operation, request_id)
        return _error_json(503, "COURSE_SAVE_FAILED", "保存课程失败，请稍后重试")


# ----------------------------------------------------
# PUT /api/courses/{id}/outline：编辑大纲
# ----------------------------------------------------
@router.put("/api/courses/{course_id}/outline")
async def save_course_outline(
    course_id: str, body: OutlineUpdateIn, request: Request
):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    normalized = _normalize_outline(body.outline)
    digest = canonical_digest({"course_id": course_id, "outline": normalized})

    async def action(db):
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        active = await fetch_active_task_for_course(db, course_id)
        if active is not None:
            raise HTTPException(status_code=409, detail="生成任务正在进行中，无法修改大纲")
        latest = await fetch_latest_task_for_course(
            db, course_id, kinds=("course_generate", "chapter_regenerate")
        )
        if latest is not None and latest["status"] == "interrupted":
            raise HTTPException(
                status_code=409,
                detail="存在中断的生成任务，请先确认重试或完成后再修改大纲",
            )
        old_outline = _parse_outline_raw(course.get("outline"))
        if canonical_digest(old_outline) == canonical_digest(normalized):
            return course_out(course), 200
        new_version = int(course.get("outline_version") or 1) + 1
        now = now_iso()
        await db.execute(
            text(
                "UPDATE courses SET outline = :outline, outline_version = :version, "
                "chapter_count = :count, updated_at = :now WHERE id = :id"
            ),
            {
                "outline": json.dumps(normalized, ensure_ascii=False),
                "version": new_version,
                "count": len(normalized),
                "now": now,
                "id": course_id,
            },
        )
        updated = await fetch_course(db, course_id)
        if updated is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        return course_out(updated), 200

    return await _execute_idempotent(
        workspace,
        operation="courses.outline.save",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


# ----------------------------------------------------
# POST /api/courses/{id}/generate：异步逐章生成
# ----------------------------------------------------
@router.post("/api/courses/{course_id}/generate")
async def generate_course(
    course_id: str,
    request: Request,
    body: Optional[CourseGenerateIn] = None,
):
    body = body or CourseGenerateIn()
    confirm = _confirm_flag(body)
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "course_id": course_id,
            "auto_highlight": body.auto_highlight,
            "confirm_retry": confirm,
        }
    )
    operation = "courses.generate"
    cached = await _peek_cached_idempotent(workspace, operation, request_id, digest)
    if cached is not None:
        return cached

    try:
        await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)

    async def action(db):
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        active = await fetch_active_task_for_course(db, course_id)
        if active is not None:
            raise HTTPException(status_code=409, detail="该课程的生成任务正在进行中")
        outline = _parse_outline_raw(course.get("outline"))
        if not outline:
            raise HTTPException(status_code=400, detail="请先保存大纲")
        input_version = int(course.get("outline_version") or 1)
        latest = await fetch_latest_task_for_course(
            db, course_id, kinds=("course_generate",)
        )
        if latest is None:
            latest = await fetch_latest_task_for_course(
                db, course_id, kinds=("chapter_regenerate",)
            )
        now = now_iso()

        # 1) 已存在可恢复任务（中断/失败章节或上次异常失败）
        if latest is not None:
            steps = await fetch_steps(db, latest["id"])
            task_status = latest["status"]
            has_retryable = any(
                s["status"] in ("failed", "interrupted") for s in steps
            )
            if task_status == "interrupted" or (
                task_status in ("done", "failed") and has_retryable
            ):
                if int(latest.get("input_version") or 1) == input_version:
                    if not confirm:
                        return (
                            {
                                "code": "CONFIRM_RETRY_REQUIRED",
                                "detail": (
                                    "存在失败或中断的章节，重试可能产生额外费用，"
                                    "请确认后重试（confirm_retry=true）"
                                ),
                                "task": task_out(latest, steps=steps),
                            },
                            409,
                        )
                    retry_step_ids: list[str] = []
                    for step in steps:
                        if step["status"] in ("failed", "interrupted"):
                            retry_step_ids.append(str(step["id"]))
                            await db.execute(
                                text(
                                    "UPDATE task_steps SET status = 'pending', error = NULL, "
                                    "updated_at = :now WHERE id = :id"
                                ),
                                {"now": now, "id": step["id"]},
                            )
                            if step.get("document_id"):
                                await db.execute(
                                    text(
                                        "UPDATE documents SET status = 'pending', "
                                        "error = NULL, updated_at = :now WHERE id = :id"
                                    ),
                                    {"now": now, "id": step["document_id"]},
                                )
                    await db.execute(
                        text(
                            "UPDATE generation_tasks SET status = 'pending', error = NULL, "
                            "finished_at = NULL, updated_at = :now WHERE id = :id"
                        ),
                        {"now": now, "id": latest["id"]},
                    )
                    await db.execute(
                        text(
                            "UPDATE courses SET status = 'generating', updated_at = :now "
                            "WHERE id = :id"
                        ),
                        {"now": now, "id": course_id},
                    )
                    event = await emit_event(
                        db,
                        latest["id"],
                        "task_resumed",
                        {
                            "status": "pending",
                            "course_id": course_id,
                            "retried_chapters": len(retry_step_ids),
                        },
                    )
                    updated_course = await fetch_course(db, course_id)
                    updated_steps = await fetch_steps(db, latest["id"])
                    updated_task = await fetch_task(db, latest["id"])
                    payload = {
                        **course_out(updated_course),
                        "task": task_out(updated_task, steps=updated_steps),
                    }

                    def _post() -> None:
                        publish_event(workspace.workspace_id, event)
                        generation_scheduler.schedule(
                            workspace.workspace_id,
                            str(latest["id"]),
                            workspace.session_gen,
                        )

                    return payload, 200, None, _post
            if (
                task_status == "done"
                and not has_retryable
                and int(latest.get("input_version") or 1) == input_version
            ):
                current_docs = await fetch_documents(db, course_id)
                if (
                    current_docs
                    and _outline_matches_docs(current_docs, outline)
                    and all(str(d.get("status") or "") == "done" for d in current_docs)
                ):
                    return (
                        {**course_out(course), "task": task_out(latest, steps=steps)},
                        200,
                    )

        # 2) 新建任务：必要时按新大纲重建章节行
        docs = await fetch_documents(db, course_id)
        if docs and not _outline_matches_docs(docs, outline):
            for doc in docs:
                if doc.get("id"):
                    try:
                        shutil.rmtree(
                            workspace.resolve_file(f"courses/{course_id}/{doc['id']}"),
                            ignore_errors=True,
                        )
                    except Exception:  # noqa: BLE001
                        pass
            await db.execute(
                text("DELETE FROM documents WHERE course_id = :cid"), {"cid": course_id}
            )
            docs = []
        if not docs:
            # 纯 AI 建课首次生成：为每章预建 pending 文档（version=0）
            for pos, item in enumerate(outline):
                doc_id = new_id()
                chapter_index = int(item.get("index") or (pos + 1))
                await db.execute(
                    text(
                        "INSERT INTO documents "
                        "(id, course_id, chapter_index, title, version, file_path, "
                        " summary, status, source, updated_at, error) "
                        "VALUES (:id, :course_id, :chapter_index, :title, 0, NULL, "
                        "        NULL, 'pending', 'generated', :updated_at, NULL)"
                    ),
                    {
                        "id": doc_id,
                        "course_id": course_id,
                        "chapter_index": chapter_index,
                        "title": str(item.get("title") or f"第 {chapter_index} 章"),
                        "updated_at": now,
                    },
                )
            docs = await fetch_documents(db, course_id)
        pending_docs = [d for d in docs if (d.get("status") or "") != "done"]
        if not pending_docs:
            return {**course_out(course), "task": None}, 200
        # 复用文档上仍存在的失败章节：需要明确确认
        failed_docs = [d for d in docs if (d.get("status") or "") == "failed"]
        if failed_docs and not confirm:
            return (
                {
                    "code": "CONFIRM_RETRY_REQUIRED",
                    "detail": (
                        "存在失败章节，重试可能产生额外费用，请确认后重试"
                        "（confirm_retry=true）"
                    ),
                    "failed_document_ids": [d["id"] for d in failed_docs],
                },
                409,
            )
        if failed_docs:
            for doc in failed_docs:
                await db.execute(
                    text(
                        "UPDATE documents SET status = 'pending', error = NULL, "
                        "updated_at = :now WHERE id = :id"
                    ),
                    {"now": now, "id": doc["id"]},
                )
            docs = await fetch_documents(db, course_id)
            pending_docs = [d for d in docs if (d.get("status") or "") != "done"]

        task_id = await create_task(
            db,
            kind="course_generate",
            course_id=course_id,
            input_version=input_version,
            dedupe_key=f"{course_id}:v{input_version}",
            session_gen=workspace.session_gen,
            status="pending",
            request_json={"auto_highlight": body.auto_highlight},
        )
        for doc in pending_docs:
            await create_step(
                db,
                task_id=task_id,
                course_id=course_id,
                document_id=str(doc["id"]),
                chapter_index=int(doc.get("chapter_index") or 0),
                operation="chapter",
                input_version=input_version,
                round=1,
                status="pending",
            )
        await db.execute(
            text(
                "UPDATE courses SET status = 'generating', chapter_count = :count, "
                "updated_at = :now WHERE id = :id"
            ),
            {"count": len(outline), "now": now, "id": course_id},
        )
        updated_course = await fetch_course(db, course_id)
        new_steps = await fetch_steps(db, task_id)
        new_task = await fetch_task(db, task_id)
        payload = {
            **course_out(updated_course),
            "task": task_out(new_task, steps=new_steps),
        }

        def _post_new() -> None:
            generation_scheduler.schedule(
                workspace.workspace_id, task_id, workspace.session_gen
            )

        return payload, 200, None, _post_new

    return await _execute_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


# ----------------------------------------------------
# POST /api/documents/{id}/regenerate：失败确认重试 / 主动重新生成
# ----------------------------------------------------
@router.post("/api/documents/{document_id}/regenerate")
async def regenerate_document(
    document_id: str,
    request: Request,
    body: Optional[RegenerateIn] = None,
):
    body = body or RegenerateIn()
    confirm = _confirm_flag(body)
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "document_id": document_id,
            "instruction": body.instruction,
            "auto_highlight": body.auto_highlight,
            "confirm_retry": confirm,
        }
    )
    operation = "documents.regenerate"
    cached = await _peek_cached_idempotent(workspace, operation, request_id, digest)
    if cached is not None:
        return cached
    try:
        await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)

    async def action(db):
        doc = await fetch_document(db, document_id)
        if doc is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        course = await fetch_course(db, str(doc["course_id"]))
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        course_id = str(course["id"])
        active = await fetch_active_task_for_course(db, course_id)
        if active is not None:
            raise HTTPException(status_code=409, detail="该课程的生成任务正在进行中")
        now = now_iso()
        input_version = int(course.get("outline_version") or 1)
        doc_status = str(doc.get("status") or "done")
        latest = await fetch_latest_task_for_course(
            db, course_id, kinds=("course_generate", "chapter_regenerate")
        )
        steps = await fetch_steps(db, latest["id"]) if latest is not None else []
        failed_step = next(
            (
                s
                for s in steps
                if s.get("document_id") == document_id
                and s["status"] in ("failed", "interrupted")
            ),
            None,
        )
        needs_retry = doc_status in ("failed", "interrupted") or failed_step is not None

        if needs_retry:
            if not confirm:
                return (
                    {
                        "code": "CONFIRM_RETRY_REQUIRED",
                        "detail": (
                            "该章节上次生成失败或中断，重试可能产生额外费用，"
                            "请确认后重试（confirm_retry=true）"
                        ),
                        "document_id": document_id,
                        "task": task_out(latest, steps=steps) if latest else None,
                    },
                    409,
                )
            # Only reuse a task if the scheduler cannot pick up another chapter.
            if latest is not None and latest["status"] in ("interrupted", "failed", "done") and not any(
                s["status"] in ("pending", "staged", "running") for s in steps
            ):
                retry_steps: list[Any] = []
                for step in steps:
                    should_reset = (
                        step["status"] in ("failed", "interrupted")
                        and step.get("document_id") == document_id
                    )
                    if not should_reset:
                        continue
                    retry_steps.append(step)
                if retry_steps:
                    for step in retry_steps:
                        await db.execute(
                            text(
                                "UPDATE task_steps SET status = 'pending', error = NULL, "
                                "updated_at = :now WHERE id = :id"
                            ),
                            {"now": now, "id": step["id"]},
                        )
                        if step.get("document_id"):
                            await db.execute(
                                text(
                                    "UPDATE documents SET status = 'pending', error = NULL, "
                                    "updated_at = :now WHERE id = :id"
                                ),
                                {"now": now, "id": step["document_id"]},
                            )
                    await db.execute(
                        text(
                            "UPDATE generation_tasks SET status = 'pending', error = NULL, "
                            "finished_at = NULL, updated_at = :now WHERE id = :id"
                        ),
                        {"now": now, "id": latest["id"]},
                    )
                    await db.execute(
                        text(
                            "UPDATE courses SET status = 'generating', updated_at = :now "
                            "WHERE id = :id"
                        ),
                        {"now": now, "id": course_id},
                    )
                    event = await emit_event(
                        db,
                        latest["id"],
                        "task_resumed",
                        {
                            "status": "pending",
                            "course_id": course_id,
                            "document_id": document_id,
                            "retried_chapters": len(retry_steps),
                        },
                    )
                    updated_task = await fetch_task(db, latest["id"])
                    updated_steps = await fetch_steps(db, latest["id"])
                    payload = {
                        "ok": True,
                        "task_id": latest["id"],
                        "status": "pending",
                        "task": task_out(updated_task, steps=updated_steps),
                    }

                    def _post_resume() -> None:
                        publish_event(workspace.workspace_id, event)
                        generation_scheduler.schedule(
                            workspace.workspace_id,
                            str(latest["id"]),
                            workspace.session_gen,
                        )

                    return payload, 200, None, _post_resume

            # 其余步骤仍待处理时，单独调度本章，避免额外模型调用。
            task_id = await create_task(
                db,
                kind="chapter_regenerate",
                course_id=course_id,
                input_version=input_version,
                dedupe_key=f"{course_id}:{document_id}:retry",
                session_gen=workspace.session_gen,
                status="pending",
                request_json={
                    "instruction": body.instruction,
                    "auto_highlight": body.auto_highlight,
                },
            )
            await create_step(
                db,
                task_id=task_id,
                course_id=course_id,
                document_id=document_id,
                chapter_index=int(doc.get("chapter_index") or 0),
                operation="regenerate",
                input_version=input_version,
                round=1,
                status="pending",
            )
            await db.execute(
                text(
                    "UPDATE documents SET status = 'pending', error = NULL, "
                    "updated_at = :now WHERE id = :id"
                ),
                {"now": now, "id": document_id},
            )
            await db.execute(
                text(
                    "UPDATE courses SET status = 'generating', updated_at = :now "
                    "WHERE id = :id"
                ),
                {"now": now, "id": course_id},
            )
            new_task = await fetch_task(db, task_id)
            new_steps = await fetch_steps(db, task_id)
            payload = {
                "ok": True,
                "task_id": task_id,
                "status": "pending",
                "task": task_out(new_task, steps=new_steps),
            }

            def _post_new_retry() -> None:
                generation_scheduler.schedule(
                    workspace.workspace_id, task_id, workspace.session_gen
                )

            return payload, 200, None, _post_new_retry

        # 已完成章节：用户主动重新生成（新任务、新轮次，独立记录）
        max_round = (
            await db.execute(
                text(
                    "SELECT COALESCE(MAX(round), 0) FROM task_steps "
                    "WHERE document_id = :doc_id"
                ),
                {"doc_id": document_id},
            )
        ).scalar_one()
        next_round = int(max_round or 0) + 1
        task_id = await create_task(
            db,
            kind="chapter_regenerate",
            course_id=course_id,
            input_version=input_version,
            dedupe_key=f"{course_id}:{document_id}:r{next_round}",
            session_gen=workspace.session_gen,
            status="pending",
            request_json={
                "instruction": body.instruction,
                "auto_highlight": body.auto_highlight,
            },
        )
        await create_step(
            db,
            task_id=task_id,
            course_id=course_id,
            document_id=document_id,
            chapter_index=int(doc.get("chapter_index") or 0),
            operation="regenerate",
            input_version=input_version,
            round=next_round,
            status="pending",
        )
        await db.execute(
            text(
                "UPDATE documents SET status = 'pending', error = NULL, "
                "updated_at = :now WHERE id = :id"
            ),
            {"now": now, "id": document_id},
        )
        await db.execute(
            text(
                "UPDATE courses SET status = 'generating', updated_at = :now "
                "WHERE id = :id"
            ),
            {"now": now, "id": course_id},
        )
        new_task = await fetch_task(db, task_id)
        new_steps = await fetch_steps(db, task_id)
        payload = {
            "ok": True,
            "task_id": task_id,
            "status": "pending",
            "task": task_out(new_task, steps=new_steps),
        }

        def _post_regen() -> None:
            generation_scheduler.schedule(
                workspace.workspace_id, task_id, workspace.session_gen
            )

        return payload, 200, None, _post_regen

    return await _execute_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


# ----------------------------------------------------
# GET /api/courses/{id}/task：当前任务与用量
# ----------------------------------------------------
@router.get("/api/courses/{course_id}/task")
async def get_course_task(course_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        task = await fetch_latest_task_for_course(db, course_id, kinds=("course_generate",))
        if task is None or task.get("status") not in ("pending", "running", "interrupted"):
            latest_any = await fetch_latest_task_for_course(db, course_id)
            if latest_any is not None and (
                task is None
                or str(latest_any.get("created_at") or "") >= str(task.get("created_at") or "")
            ):
                task = latest_any
        if task is None:
            return {"task": None, "steps": [], "attempts": [], "usage": {}}
        steps = await fetch_steps(db, task["id"])
        attempts = await fetch_attempts(db, task_id=task["id"])
    usage = {
        "attempts": len(attempts),
        "prompt_tokens": sum(int(a.get("prompt_tokens") or 0) for a in attempts),
        "completion_tokens": sum(int(a.get("completion_tokens") or 0) for a in attempts),
        "total_tokens": sum(int(a.get("total_tokens") or 0) for a in attempts),
        "estimated_attempts": sum(1 for a in attempts if a.get("usage_estimated")),
    }
    return {
        "task": task_out(task, steps=steps),
        "steps": [step_out(s) for s in steps],
        "attempts": [attempt_out(a) for a in attempts],
        "usage": usage,
    }


# ----------------------------------------------------
# GET /api/courses/{id}/progress：SSE（先订阅后快照，序号只进不退）
# ----------------------------------------------------
@router.get("/api/courses/{course_id}/progress")
async def course_progress(course_id: str):
    workspace = get_current_server_workspace()
    user_id = workspace.workspace_id
    async with workspace.session() as db:
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        task = await fetch_latest_task_for_course(db, course_id)

    if task is None:
        async with workspace.session() as db:
            docs = await fetch_documents(db, course_id)
            snapshot = {
                "type": "snapshot",
                "task_id": None,
                "course_id": course_id,
                "seq": 0,
                "status": "done",
                "documents": [chapter_progress_dict(d) for d in docs],
                "steps": [],
            }
        task_id = None
    else:
        task_id = str(task["id"])

    queue: Optional[asyncio.Queue] = None
    if task_id:
        queue = task_event_bus.subscribe(user_id, task_id)

    async def _load_snapshot() -> dict[str, Any]:
        async with workspace.session() as db:
            if task_id:
                current = await fetch_task(db, task_id)
                if current is None:
                    docs = await fetch_documents(db, course_id)
                    return {
                        "type": "snapshot",
                        "task_id": task_id,
                        "course_id": course_id,
                        "seq": 0,
                        "status": "cancelled",
                        "documents": [chapter_progress_dict(d) for d in docs],
                        "steps": [],
                    }
                return await snapshot_for_task(db, current)
            docs = await fetch_documents(db, course_id)
            return {
                "type": "snapshot",
                "task_id": None,
                "course_id": course_id,
                "seq": 0,
                "status": "done",
                "documents": [chapter_progress_dict(d) for d in docs],
                "steps": [],
            }

    def _terminal_event(snapshot: dict[str, Any]) -> Optional[dict[str, Any]]:
        status = str(snapshot.get("status") or "")
        if status == "interrupted":
            return {
                "type": "task_interrupted",
                "task_id": snapshot.get("task_id"),
                "seq": int(snapshot.get("seq") or 0),
                "status": "interrupted",
                "detail": INTERRUPTED_DETAIL,
            }
        if status in TERMINAL_TASK_STATUSES or snapshot.get("task_id") is None:
            return {
                "type": "course_done",
                "task_id": snapshot.get("task_id"),
                "seq": int(snapshot.get("seq") or 0),
                "status": "ready" if status == "done" else status,
                "task_status": status,
                "failed_count": sum(d.get("status") == "failed" for d in snapshot.get("documents", [])),
            }
        return None

    async def gen():
        try:
            snapshot = await _load_snapshot()
            last_seq = int(snapshot.get("seq") or 0)
            yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
            terminal = _terminal_event(snapshot)
            if terminal is not None:
                yield f"data: {json.dumps(terminal, ensure_ascii=False)}\n\n"
                return
            if queue is None:
                return
            while True:
                try:
                    if queue is not None:
                        evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                    else:
                        evt = await asyncio.sleep(15.0)  # type: ignore[assignment]
                except asyncio.TimeoutError:
                    # 长时间无事件或通知丢失：回查持久化事件/快照，终态不可回退
                    snapshot = await _load_snapshot()
                    new_seq = int(snapshot.get("seq") or 0)
                    if new_seq > last_seq:
                        async with workspace.session() as db:
                            missed = await events_after(db, task_id or "", last_seq)
                        for evt in missed:
                            seq = int(evt.get("seq") or 0)
                            if seq <= last_seq:
                                continue
                            if seq != last_seq + 1:
                                snapshot = await _load_snapshot()
                                last_seq = int(snapshot.get("seq") or 0)
                                yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                                terminal = _terminal_event(snapshot)
                                if terminal is not None:
                                    yield f"data: {json.dumps(terminal, ensure_ascii=False)}\n\n"
                                    return
                                break
                            yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                            last_seq = seq
                            if evt.get("type") in (
                                "course_done",
                                "task_interrupted",
                                "task_cancelled",
                            ):
                                return
                        continue
                    terminal = _terminal_event(snapshot)
                    if terminal is not None:
                        yield f"data: {json.dumps(terminal, ensure_ascii=False)}\n\n"
                        return
                    yield ": ping\n\n"
                    continue

                if not isinstance(evt, dict):
                    continue
                if evt.get("type") == "account_closed":
                    yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                    return
                if evt.get("type") == "resync":
                    snapshot = await _load_snapshot()
                    last_seq = int(snapshot.get("seq") or 0)
                    yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                    terminal = _terminal_event(snapshot)
                    if terminal is not None:
                        yield f"data: {json.dumps(terminal, ensure_ascii=False)}\n\n"
                        return
                    continue
                seq = int(evt.get("seq") or 0)
                if seq <= last_seq:
                    continue
                if seq != last_seq + 1:
                    # 序号缺口：重新查快照，只消费更高序号
                    snapshot = await _load_snapshot()
                    last_seq = int(snapshot.get("seq") or 0)
                    yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                    terminal = _terminal_event(snapshot)
                    if terminal is not None:
                        yield f"data: {json.dumps(terminal, ensure_ascii=False)}\n\n"
                        return
                    if seq <= last_seq:
                        continue
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
                last_seq = seq
                if evt.get("type") in (
                    "course_done",
                    "task_interrupted",
                    "task_cancelled",
                ):
                    return
        finally:
            if task_id and queue is not None:
                task_event_bus.unsubscribe(user_id, task_id, queue)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


def chapter_progress_dict(doc: Any) -> dict[str, Any]:
    return {
        "document_id": doc["id"],
        "chapter_index": int(doc["chapter_index"]),
        "title": doc["title"],
        "status": doc.get("status") or "done",
        "version": int(doc.get("version") or 0),
        "error": doc.get("error"),
        "source": doc.get("source") or "generated",
    }


__all__ = ["router"]
