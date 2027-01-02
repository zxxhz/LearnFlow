"""云端课程读写与 Markdown 导入路由（批次 1 首轮，无模型、无隧道、无 relay.db）。

只使用认证租户的 ``learnflow.db`` 与受管 ``files_root``；新路由必须在
``server.main`` 的 ``_legacy`` 兜底注册之前挂载。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from learnflow_core.imports import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MD_EXTENSIONS,
    decode_text,
    parse_import_spec,
    safe_filename,
    slice_import_chapters,
)

from server.course_store import (
    ImportExpiredError,
    ImportInvalidError,
    ImportNotFoundError,
    VersionConflictError,
    add_document,
    build_document_content,
    canonical_digest,
    cleanup_course_dir,
    cleanup_expired_imports_in,
    cleanup_preview,
    course_detail_out,
    course_list_item_out,
    course_out,
    create_course_with_chapters,
    document_out,
    fetch_course,
    fetch_courses,
    fetch_document,
    fetch_documents,
    get_idempotency,
    get_import_record,
    insert_idempotency_placeholder,
    insert_import_placeholder,
    load_import_preview,
    save_document_content,
    search_documents,
    store_import_preview,
    update_idempotency,
    update_import_record,
)
from server.admin_db import now_iso
from server.course_lifecycle import delete_course_lifecycle
from server.highlight_compare import compare_document_highlights
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_courses")

router = APIRouter(tags=["courses"])


# ----------------------------------------------------
# 请求模型
# ----------------------------------------------------
class ManualChapterIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    markdown: str = ""

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("章节标题不能为空")
        return v


class ManualCourseIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    topic: Optional[str] = Field(default=None, max_length=200)
    level: Optional[str] = Field(default=None, max_length=100)
    scope: Optional[str] = None
    chapters: list[ManualChapterIn] = Field(min_length=1, max_length=200)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("课程标题不能为空")
        return v


class AddDocumentIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    markdown: str = ""

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("章节标题不能为空")
        return v


class UpdateContentIn(BaseModel):
    markdown: str
    base_revision: int = Field(ge=1)


class ImportConfirmIn(BaseModel):
    import_id: str = Field(min_length=1, max_length=128)
    spec: dict[str, Any] | str


class CourseUpdateIn(BaseModel):
    title: Optional[str] = None
    auto_create_cards: Optional[bool] = None

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("课程名称不能为空")
        return v[:200]


class AskCourseIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)


SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}


# ----------------------------------------------------
# 公共辅助
# ----------------------------------------------------
def _request_id(request: Request) -> Optional[str]:
    raw = (
        request.headers.get("idempotency-key")
        or request.headers.get("x-request-id")
        or ""
    ).strip()
    if not raw:
        return None
    if len(raw) > 200 or any(ord(ch) < 32 for ch in raw):
        raise HTTPException(status_code=400, detail="请求 ID 无效")
    return raw


async def _read_upload_bytes(f: UploadFile, name: str) -> bytes:
    if f.size is not None and f.size > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail=f"文件过大（上限 5MB）：{name}")
    chunks: list[bytes] = []
    total = 0
    while chunk := await f.read(256 * 1024):
        total += len(chunk)
        if total > MAX_FILE_BYTES:
            raise HTTPException(status_code=400, detail=f"文件过大（上限 5MB）：{name}")
        chunks.append(chunk)
    return b"".join(chunks)


def _cached_idempotent_response(existing: Any, input_digest: str) -> JSONResponse:
    if existing["input_digest"] != input_digest:
        raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
    if not existing["response_json"]:
        raise HTTPException(status_code=409, detail="相同请求 ID 正在处理中，请稍后重试")
    return JSONResponse(
        json.loads(existing["response_json"]),
        status_code=int(existing["status_code"] or 200),
    )


ActionFn = Callable[
    [Any],
    Awaitable[tuple[dict[str, Any], int] | tuple[dict[str, Any], int, Callable[[], None]]],
]


async def _execute_write(
    workspace: Any,
    *,
    operation: str,
    request_id: Optional[str],
    input_digest: str,
    action: ActionFn,
) -> JSONResponse:
    """在租户会话内执行写操作，并按 (operation, request_id) 保存/复用结果。"""
    attempts = 0
    while True:
        attempts += 1
        rollback_cleanup: Optional[Callable[[], None]] = None
        try:
            async with workspace.session() as db:
                # 在读取 revision、分配文件名之前串行化同租户写入，避免并发写坏同一版本。
                await db.execute(text("BEGIN IMMEDIATE"))
                if request_id:
                    existing = await get_idempotency(db, operation, request_id)
                    if existing is not None:
                        return _cached_idempotent_response(existing, input_digest)
                    existing = await insert_idempotency_placeholder(
                        db, operation, request_id, input_digest
                    )
                    if existing is not None:
                        return _cached_idempotent_response(existing, input_digest)
                try:
                    result = await action(db)
                    if len(result) == 3:
                        payload, status_code, rollback_cleanup = result
                    else:
                        payload, status_code = result
                    if request_id:
                        await update_idempotency(
                            db,
                            operation,
                            request_id,
                            status_code=status_code,
                            response_json=json.dumps(payload, ensure_ascii=False),
                        )
                    await db.commit()
                    return JSONResponse(payload, status_code=status_code)
                except HTTPException:
                    await db.rollback()
                    raise
                except Exception:
                    await db.rollback()
                    raise
        except HTTPException:
            raise
        except OperationalError as e:
            if rollback_cleanup is not None:
                try:
                    rollback_cleanup()
                except Exception:  # noqa: BLE001
                    pass
            msg = str(e).lower()
            if attempts < 3 and ("locked" in msg or "busy" in msg):
                await asyncio.sleep(0.05 * attempts)
                continue
            logger.warning("租户写操作失败：%s", operation, exc_info=True)
            raise HTTPException(status_code=503, detail="学习库暂时繁忙，请稍后重试") from e
        except Exception:
            if rollback_cleanup is not None:
                try:
                    rollback_cleanup()
                except Exception:  # noqa: BLE001
                    pass
            raise


# ----------------------------------------------------
# 手工建课 / 增章 / 版本编辑
# ----------------------------------------------------
@router.post("/api/courses/manual")
async def create_manual_course(body: ManualCourseIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "title": body.title,
            "topic": body.topic,
            "level": body.level,
            "scope": body.scope,
            "chapters": [
                {"title": c.title, "markdown": c.markdown} for c in body.chapters
            ],
        }
    )

    async def action(db):
        title = body.title.strip()
        topic = (body.topic or "").strip() or title
        chapters = [(c.title, c.markdown) for c in body.chapters]
        course_row, docs = await create_course_with_chapters(
            db,
            workspace,
            title=title,
            topic=topic,
            level=body.level,
            scope=body.scope,
            chapters=chapters,
            source="generated",
        )
        course_id = course_row["id"]
        return (
            course_detail_out(course_row, docs),
            200,
            lambda: cleanup_course_dir(workspace, course_id),
        )

    return await _execute_write(
        workspace,
        operation="courses.manual.create",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.post("/api/courses/{course_id}/documents")
async def add_course_document(course_id: str, body: AddDocumentIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {"course_id": course_id, "title": body.title, "markdown": body.markdown}
    )

    async def action(db):
        course_row = await fetch_course(db, course_id)
        if course_row is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        doc_row = await add_document(
            db,
            workspace,
            course_row,
            title=body.title.strip(),
            markdown=body.markdown,
            source="generated",
        )
        doc_id = doc_row["id"]
        rel_path = doc_row.get("file_path") or ""

        def _rollback() -> None:
            if rel_path:
                try:
                    workspace.resolve_file(rel_path).unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass

        return document_out(doc_row), 200, _rollback

    return await _execute_write(
        workspace,
        operation="documents.add",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.put("/api/documents/{document_id}/content")
async def update_document_content(
    document_id: str, body: UpdateContentIn, request: Request
):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "document_id": document_id,
            "base_revision": body.base_revision,
            "markdown": body.markdown,
        }
    )

    async def action(db):
        doc_row = await fetch_document(db, document_id)
        if doc_row is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        try:
            updated = await save_document_content(
                db,
                workspace,
                doc_row,
                markdown=body.markdown,
                base_revision=body.base_revision,
            )
        except VersionConflictError as e:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"正文版本冲突：当前版本为 {e.current_version}，"
                    "请基于最新版本重新编辑保存（当前编辑稿未被覆盖）"
                ),
            ) from e
        payload = await build_document_content(workspace, db, updated)
        new_version = int(updated["version"])
        course_id = updated["course_id"]
        doc_id = updated["id"]

        def _rollback() -> None:
            try:
                workspace.resolve_file(
                    f"courses/{course_id}/{doc_id}/v{new_version}.md"
                ).unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass

        return payload, 200, _rollback

    return await _execute_write(
        workspace,
        operation="documents.content.update",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


# ----------------------------------------------------
# 读取：列表 / 详情 / 正文 / 搜索
# ----------------------------------------------------
@router.get("/api/courses")
async def list_courses():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        courses = await fetch_courses(db)
        docs_rows = (
            await db.execute(
                text("SELECT * FROM documents ORDER BY course_id, chapter_index, id")
            )
        ).mappings().all()
    by_course: dict[str, list[Any]] = {}
    for d in docs_rows:
        by_course.setdefault(d["course_id"], []).append(d)
    return [course_list_item_out(c, by_course.get(c["id"], [])) for c in courses]


@router.get("/api/courses/{course_id}")
async def get_course_detail(course_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        course_row = await fetch_course(db, course_id)
        if course_row is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        docs = await fetch_documents(db, course_id)
        return course_detail_out(course_row, docs)


@router.get("/api/documents/{document_id}/content")
async def get_document_content(document_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        doc_row = await fetch_document(db, document_id)
        if doc_row is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        return await build_document_content(workspace, db, doc_row)


@router.get("/api/search")
async def search_content(
    q: str = Query(min_length=1, max_length=100),
    kind: Optional[str] = Query(default=None),
    course_id: Optional[str] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
):
    workspace = get_current_server_workspace()
    from server.insights_store import search_all

    async with workspace.session() as db:
        results = await search_all(
            db, q, limit=limit, course_id=course_id, kind=kind
        )
    return {"query": q, "results": results}


# ----------------------------------------------------
# Markdown 导入：预览（租户临时区）与确认（import_id + spec）
# ----------------------------------------------------
@router.post("/api/courses/import/analyze")
async def import_analyze(files: list[UploadFile] = File(...)):
    workspace = get_current_server_workspace()
    if not files:
        raise HTTPException(status_code=400, detail="请选择至少一个 Markdown 文件")
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"一次最多导入 {MAX_FILES} 个文件")
    names: list[str] = []
    texts: list[str] = []
    for f in files:
        name = safe_filename(f.filename or "document.md")
        if not name.lower().endswith(MD_EXTENSIONS):
            raise HTTPException(
                status_code=400, detail=f"仅支持 Markdown 文件（.md 等），收到：{name}"
            )
        data = await _read_upload_bytes(f, name)
        texts.append(decode_text(data))
        names.append(name)
    try:
        # 上传途中可能发生删号。重新校验代次并在发布预览前持有租户会话。
        async with workspace.session():
            cleanup_expired_imports_in(workspace.files_root)
            return store_import_preview(workspace, names=names, texts=texts)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/api/courses/import")
async def import_confirm(body: ImportConfirmIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    try:
        spec = parse_import_spec(body.spec)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    spec_dict = spec.as_dict()
    spec_digest = canonical_digest(spec_dict)
    input_digest = canonical_digest(
        {"import_id": body.import_id, "spec": spec_dict}
    )

    async def action(db):
        existing = await get_import_record(db, body.import_id)
        if existing is not None:
            if existing["spec_digest"] != spec_digest:
                raise HTTPException(status_code=409, detail="该导入已确认且参数不同")
            if not existing["response_json"]:
                raise HTTPException(status_code=409, detail="该导入正在确认中，请稍后重试")
            return json.loads(existing["response_json"]), 200

        try:
            meta, texts = load_import_preview(workspace, body.import_id)
        except ImportNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ImportExpiredError as e:
            raise HTTPException(status_code=410, detail=str(e)) from e
        except ImportInvalidError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        try:
            chapters = slice_import_chapters(texts, spec)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        existing = await insert_import_placeholder(db, body.import_id, spec_digest)
        if existing is not None:
            if existing["spec_digest"] != spec_digest:
                raise HTTPException(status_code=409, detail="该导入已确认且参数不同")
            if not existing["response_json"]:
                raise HTTPException(status_code=409, detail="该导入正在确认中，请稍后重试")
            return json.loads(existing["response_json"]), 200

        file_entries = meta.get("files") or []
        names = [str(f.get("name") or "document.md") for f in file_entries]
        topic = f"导入自：{'、'.join(names)}"
        course_row, _docs = await create_course_with_chapters(
            db,
            workspace,
            title=spec.title,
            topic=topic,
            level=None,
            scope=None,
            chapters=chapters,
            source="imported",
            originals=list(zip(names, texts)),
        )
        payload = course_out(course_row)
        await update_import_record(
            db,
            body.import_id,
            course_id=course_row["id"],
            response_json=json.dumps(payload, ensure_ascii=False),
        )
        course_id = course_row["id"]
        return (
            payload,
            200,
            lambda: cleanup_course_dir(workspace, course_id),
        )

    response = await _execute_write(
        workspace,
        operation="courses.import.confirm",
        request_id=request_id,
        input_digest=input_digest,
        action=action,
    )
    # 确认成功提交后清理租户临时预览（已确认记录仍保留在 course_imports）
    cleanup_preview(workspace, body.import_id)
    return response


# ----------------------------------------------------
# 课程重命名 / 设置更新 / 删除（Web 普通课程）
# ----------------------------------------------------
@router.patch("/api/courses/{course_id}")
async def update_course(course_id: str, body: CourseUpdateIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "course_id": course_id,
            "title": body.title,
            "auto_create_cards": body.auto_create_cards,
        }
    )

    async def action(db):
        row = await fetch_course(db, course_id)
        if row is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        settings = row.get("course_settings")
        if isinstance(settings, str):
            try:
                settings = json.loads(settings) if settings else {}
            except Exception:  # noqa: BLE001
                settings = {}
        if not isinstance(settings, dict):
            settings = {}
        if body.auto_create_cards is not None:
            settings["auto_create_cards"] = body.auto_create_cards
        title = body.title if body.title is not None else str(row.get("title") or "")
        now = now_iso()
        await db.execute(
            text(
                "UPDATE courses SET title = :title, course_settings = :settings, "
                "updated_at = :now WHERE id = :id"
            ),
            {
                "title": title,
                "settings": json.dumps(settings, ensure_ascii=False),
                "now": now,
                "id": course_id,
            },
        )
        updated = await fetch_course(db, course_id)
        if updated is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        return course_out(updated), 200

    return await _execute_write(
        workspace,
        operation="courses.update",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.delete("/api/courses/{course_id}")
async def delete_course(course_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"course_id": course_id})
    if request_id:
        async with workspace.session() as db:
            existing = await get_idempotency(db, "courses.delete", request_id)
        if existing is not None:
            return _cached_idempotent_response(existing, digest)
    deleted = await delete_course_lifecycle(workspace, course_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="课程不存在")
    payload = {"ok": True}
    if request_id:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            existing = await insert_idempotency_placeholder(
                db, "courses.delete", request_id, digest
            )
            if existing is not None:
                await db.rollback()
                return _cached_idempotent_response(existing, digest)
            await update_idempotency(
                db,
                "courses.delete",
                request_id,
                status_code=200,
                response_json=json.dumps(payload, ensure_ascii=False),
            )
            await db.commit()
    return payload


# ----------------------------------------------------
# 章节高亮对比：复用云端生成模型 highlights + 正文兜底提炼
# ----------------------------------------------------
@router.get("/api/documents/{document_id}/compare-highlights")
async def compare_highlights(document_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        doc = await fetch_document(db, document_id)
        if doc is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        from server.course_store import read_document_markdown

        markdown = await read_document_markdown(workspace, db, doc)
        return await compare_document_highlights(db, document_id, markdown)


# ----------------------------------------------------
# 整课问答：复用云端模型调用链（ModelCaller + 租户模型配置）
# ----------------------------------------------------
@router.post("/api/courses/{course_id}/ask")
async def ask_course(course_id: str, body: AskCourseIn):
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        docs = await fetch_documents(db, course_id)
        done_docs = [d for d in docs if (d.get("status") or "") == "done"]
        context_parts = [
            f"第 {d['chapter_index']} 章 {d['title']}：{(d.get('summary') or '').strip()}"
            for d in done_docs
        ]
        hits = await search_documents(db, question, limit=12, course_id=course_id)
        if hits:
            context_parts.append(
                "\n\n与问题最相关的原文片段：\n"
                + "\n\n".join(
                    f"【{h['document_title']}｜{h['heading']}】{h['snippet']}"
                    for h in hits[:6]
                )
            )
        context_str = "\n".join(context_parts)
        course_title = str(course.get("title") or "")
        course_topic = str(course.get("topic") or "")

    from learnflow_core.prompt import render_prompt

    from server.tenant_config import ModelConfigError, load_llm_runtime_config

    try:
        config = await load_llm_runtime_config(workspace, scene="chat")
    except ModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    system = render_prompt(
        "course_ask",
        COURSE_TITLE=course_title,
        COURSE_TOPIC=course_topic,
        CONTEXT=context_str,
    )

    def _sse(payload: dict[str, Any]) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    async def gen():
        from server.model_client import ModelCaller, ModelError
        from server.sync_model_tasks import finish_sync_model_task, start_sync_model_task

        task_id = ""
        step_id = ""
        task_finished = False
        try:
            task_id, step_id = await start_sync_model_task(
                workspace,
                kind="course_ask",
                operation="course_ask",
                request_json={"course_id": course_id, "question": question},
            )
            caller = ModelCaller(
                user_id=workspace.workspace_id,
                session_gen=workspace.session_gen,
                task_id=task_id,
                step_id=step_id,
                config=config,
                chapter_index=0,
                operation="course_ask",
                round=1,
            )
            async for ev in caller.stream_chat(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": question},
                ]
            ):
                if ev.get("type") == "delta":
                    yield _sse({"type": "delta", "text": str(ev.get("text") or "")})
            await finish_sync_model_task(workspace, task_id, step_id)
            task_finished = True
            yield _sse({"type": "done"})
        except asyncio.CancelledError:
            if task_id and not task_finished:
                await finish_sync_model_task(
                    workspace, task_id, step_id, error="整课问答请求已取消"
                )
            raise
        except ModelError as exc:
            if task_id and not task_finished:
                await finish_sync_model_task(
                    workspace, task_id, step_id, error=exc.message
                )
            yield _sse({"type": "error", "detail": exc.message})
        except Exception:  # noqa: BLE001
            logger.exception("整课问答失败：%s", course_id)
            if task_id and not task_finished:
                await finish_sync_model_task(
                    workspace, task_id, step_id, error="整课问答失败"
                )
            yield _sse({"type": "error", "detail": "服务异常，请稍后重试"})

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)
