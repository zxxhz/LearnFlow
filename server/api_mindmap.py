"""云端思维导图路由（批次 4 第二轮）：CRUD/导入/生成/导出/节点问答/Agent 确认。"""
from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from learnflow_core.mindmap import (
    MINDMAP_SOURCES,
    create_default_tree,
    export_tree_to_markdown,
    parse_import_content,
)
from learnflow_core.workspace import WorkspaceError

from server.api_assistant import _with_idle_ping
from server.api_generation import _error_json, _model_error_response
from server.course_store import fetch_course
from server.mindmap_service import (
    generate_mindmap_from_course,
    generate_mindmap_tree,
    stream_mindmap_agent,
    stream_node_detail,
    stream_node_qa,
)
from server.mindmap_store import (
    MindmapVersionConflictError,
    confirm_mindmap_tool_call,
    create_mindmap,
    delete_mindmap_in_tx,
    expire_pending_mindmap_turn,
    fetch_mindmap,
    list_mindmaps,
    mindmap_detail_out,
    mindmap_summary_out,
    update_mindmap_in_tx,
)
from server.model_client import ModelError
from server.tenant_config import ModelConfigError, load_llm_runtime_config
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_mindmap")

router = APIRouter(tags=["mindmap"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class MindMapCreateIn(BaseModel):
    title: str = Field(default="新建思维导图", max_length=255)
    topic: str = Field(default="", max_length=255)
    root: Optional[dict[str, Any]] = None
    settings: dict[str, Any] = Field(default_factory=dict)
    source: Literal["manual", "import", "generate", "course"] = "manual"
    course_id: Optional[str] = Field(default=None, max_length=32)


class MindMapUpdateIn(BaseModel):
    title: Optional[str] = Field(default=None, max_length=255)
    topic: Optional[str] = Field(default=None, max_length=255)
    root: Optional[dict[str, Any]] = None
    settings: Optional[dict[str, Any]] = None
    base_version: Optional[int] = Field(default=None, ge=1)
    base_updated_at: Optional[str] = None


class MindMapImportIn(BaseModel):
    title: str = Field(default="", max_length=255)
    content: str = Field(min_length=1, max_length=2_000_000)
    format: Literal["auto", "markdown", "json"] = "auto"


class MindMapGenerateIn(BaseModel):
    prompt: str = Field(default="", max_length=2000)
    depth: int = Field(default=3, ge=2, le=5)
    import_content: str = Field(default="", max_length=2_000_000)
    course_id: Optional[str] = Field(default=None, max_length=32)
    include_details: bool = True


class MindMapAgentChatIn(BaseModel):
    message: str = Field(max_length=8000)
    selected_node_id: Optional[str] = Field(default=None, max_length=100)
    history: list[dict[str, Any]] = Field(default_factory=list)


class MindMapNodeDetailIn(BaseModel):
    instruction: str = Field(default="", max_length=2000)


class MindMapNodeQAIn(BaseModel):
    question: str = Field(max_length=8000)
    history: list[dict[str, Any]] = Field(default_factory=list)


class MindMapAgentConfirmIn(BaseModel):
    approve: bool
    confirm_seq: int = Field(gt=0, le=2**53 - 1)


async def _validate_course_id(workspace: Any, course_id: Optional[str]) -> None:
    cid = (course_id or "").strip()
    if not cid:
        return
    try:
        async with workspace.session() as db:
            if await fetch_course(db, cid) is None:
                raise HTTPException(status_code=404, detail="课程不存在")
    except HTTPException:
        raise
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@router.get("/api/mindmaps")
async def list_mindmaps_route():
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            rows = await list_mindmaps(db)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return [mindmap_summary_out(r) for r in rows]


@router.post("/api/mindmaps")
async def create_mindmap_route(body: MindMapCreateIn):
    workspace = get_current_server_workspace()
    await _validate_course_id(workspace, body.course_id)
    title = body.title.strip() or "新建思维导图"
    root = body.root if body.root is not None else create_default_tree(title)
    try:
        async with workspace.session() as db:
            row = await create_mindmap(
                db,
                title=title,
                topic=body.topic,
                root=root,
                settings=body.settings,
                source=body.source if body.source in MINDMAP_SOURCES else "manual",
                course_id=body.course_id,
            )
            await db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return mindmap_detail_out(row)


@router.post("/api/mindmaps/import")
async def import_mindmap_route(body: MindMapImportIn):
    workspace = get_current_server_workspace()
    raw = body.content.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="导入内容不可为空")
    try:
        tree, final_title, imported_settings = parse_import_content(
            raw, body.format, body.title.strip()
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        async with workspace.session() as db:
            row = await create_mindmap(
                db,
                title=final_title,
                topic="导入知识体系",
                root=tree,
                settings=imported_settings,
                source="import",
            )
            await db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return mindmap_detail_out(row)


@router.post("/api/mindmaps/generate")
async def generate_mindmap_route(body: MindMapGenerateIn):
    workspace = get_current_server_workspace()
    try:
        if body.course_id:
            try:
                async with workspace.session() as db:
                    res = await generate_mindmap_from_course(
                        workspace,
                        db,
                        course_id=body.course_id,
                        depth=body.depth,
                        include_details=body.include_details,
                    )
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            course = res.get("course") or {}
            title = str(res.get("title") or course.get("title") or "课程导图")
            topic = str(course.get("title") or "")[:40]
            source = "course"
            course_id = str(course.get("id") or body.course_id)
        else:
            if not body.prompt.strip():
                raise HTTPException(status_code=400, detail="生成主题提示不可为空")
            try:
                async with workspace.session() as db:
                    res = await generate_mindmap_tree(
                        workspace,
                        db,
                        prompt=body.prompt,
                        depth=body.depth,
                        import_content=body.import_content,
                        discipline="general",
                    )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            title = str(res.get("title") or body.prompt.strip()[:50] or "思维导图")
            topic = body.prompt.strip()[:40]
            source = "generate"
            course_id = None
        async with workspace.session() as db:
            row = await create_mindmap(
                db,
                title=title,
                topic=topic,
                root=res["root"],
                source=source,
                course_id=course_id,
            )
            await db.commit()
    except HTTPException:
        raise
    except ModelConfigError as exc:
        return _model_error_response(exc)
    except ModelError as exc:
        return _error_json(exc.http_status, exc.code, exc.message)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001
        logger.exception("云端思维导图生成失败")
        raise HTTPException(status_code=500, detail="AI 生成思维导图失败，请稍后重试")
    return mindmap_detail_out(row)


@router.get("/api/mindmaps/{mindmap_id}")
async def get_mindmap_route(mindmap_id: str):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            row = await fetch_mindmap(db, mindmap_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="思维导图不存在")
    return mindmap_detail_out(row)


@router.put("/api/mindmaps/{mindmap_id}")
async def update_mindmap_route(mindmap_id: str, body: MindMapUpdateIn):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            try:
                row = await update_mindmap_in_tx(
                    db,
                    mindmap_id,
                    title=body.title,
                    topic=body.topic,
                    root=body.root,
                    settings=body.settings,
                    base_version=body.base_version,
                    base_updated_at=body.base_updated_at,
                )
            except MindmapVersionConflictError as exc:
                await db.rollback()
                return JSONResponse(
                    status_code=409,
                    content={
                        "code": "VERSION_CONFLICT",
                        "detail": str(exc),
                        "current_version": exc.current_version,
                        "updated_at": exc.updated_at,
                    },
                )
            except ValueError:
                await db.rollback()
                raise
            if row is None:
                await db.rollback()
                raise HTTPException(status_code=404, detail="思维导图不存在")
            await db.commit()
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return mindmap_detail_out(row)


@router.delete("/api/mindmaps/{mindmap_id}")
async def delete_mindmap_route(mindmap_id: str):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            ok = await delete_mindmap_in_tx(db, mindmap_id)
            if not ok:
                await db.rollback()
                raise HTTPException(status_code=404, detail="思维导图不存在")
            await db.commit()
    except HTTPException:
        raise
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/api/mindmaps/{mindmap_id}/export.json")
async def export_mindmap_json_route(mindmap_id: str):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            row = await fetch_mindmap(db, mindmap_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="思维导图不存在")
    detail = mindmap_detail_out(row)
    payload = json.dumps(
        {
            "title": detail["title"],
            "topic": detail["topic"],
            "root": detail["root"],
            "settings": detail["settings"],
        },
        ensure_ascii=False,
        indent=2,
    )
    safe_title = re.sub(r'[\\/:*?"<>|]+', "_", detail["title"] or "思维导图").strip() or "思维导图"
    return Response(
        content=payload,
        media_type="application/json",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(f'{safe_title} mindmap.json')}"
        },
    )


@router.get("/api/mindmaps/{mindmap_id}/export")
async def export_mindmap_markdown_route(mindmap_id: str):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            row = await fetch_mindmap(db, mindmap_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="思维导图不存在")
    detail = mindmap_detail_out(row)
    return {
        "title": detail["title"],
        "markdown": export_tree_to_markdown(detail["root"]),
    }


@router.post("/api/mindmaps/{mindmap_id}/agent/confirm")
async def confirm_mindmap_agent_tool_route(
    mindmap_id: str, body: MindMapAgentConfirmIn
):
    workspace = get_current_server_workspace()
    try:
        return await confirm_mindmap_tool_call(
            workspace,
            mindmap_id,
            approve=body.approve,
            confirm_seq=body.confirm_seq,
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@router.post("/api/mindmaps/{mindmap_id}/agent")
async def mindmap_agent_route(mindmap_id: str, body: MindMapAgentChatIn):
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="指令不能为空")
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            mm = await fetch_mindmap(db, mindmap_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if mm is None:
        raise HTTPException(status_code=404, detail="思维导图不存在")
    try:
        config = await load_llm_runtime_config(workspace, scene="chat")
    except ModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    turn_id = uuid.uuid4().hex

    async def gen():
        agent_stream = stream_mindmap_agent(
            workspace,
            config,
            mm,
            user_message=message,
            selected_node_id=body.selected_node_id,
            history=body.history,
            turn_id=turn_id,
        )
        pinged = _with_idle_ping(agent_stream)
        try:
            async for ev in pinged:
                if isinstance(ev, str):
                    yield ev
                    continue
                yield _sse(ev)
        except Exception:  # noqa: BLE001
            logger.exception("导图 Agent SSE 转发异常")
            yield _sse({"type": "error", "detail": "服务异常，请稍后重试"})
        finally:
            try:
                await pinged.aclose()
            except Exception:  # noqa: BLE001
                pass
            try:
                async with workspace.session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    await expire_pending_mindmap_turn(db, mindmap_id, turn_id)
                    await db.commit()
            except Exception:  # noqa: BLE001
                logger.debug("收口导图待确认记录失败（忽略）", exc_info=True)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/api/mindmaps/{mindmap_id}/nodes/{node_id}/detail")
async def mindmap_node_detail_route(
    mindmap_id: str, node_id: str, body: MindMapNodeDetailIn
):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            mm = await fetch_mindmap(db, mindmap_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if mm is None:
        raise HTTPException(status_code=404, detail="思维导图不存在")
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def gen():
        agent_stream = stream_node_detail(
            workspace,
            config,
            mm,
            node_id=node_id,
            instruction=body.instruction,
        )
        pinged = _with_idle_ping(agent_stream)
        try:
            async for ev in pinged:
                if isinstance(ev, str):
                    yield ev
                    continue
                yield _sse(ev)
        except Exception:  # noqa: BLE001
            logger.exception("节点详情 SSE 转发异常")
            yield _sse({"type": "error", "detail": "服务异常，请稍后重试"})
        finally:
            try:
                await pinged.aclose()
            except Exception:  # noqa: BLE001
                pass

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/api/mindmaps/{mindmap_id}/nodes/{node_id}/qa")
async def mindmap_node_qa_route(
    mindmap_id: str, node_id: str, body: MindMapNodeQAIn
):
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            mm = await fetch_mindmap(db, mindmap_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if mm is None:
        raise HTTPException(status_code=404, detail="思维导图不存在")
    try:
        config = await load_llm_runtime_config(workspace, scene="chat")
    except ModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def gen():
        agent_stream = stream_node_qa(
            workspace,
            config,
            mm,
            node_id=node_id,
            question=question,
            history=body.history,
        )
        pinged = _with_idle_ping(agent_stream)
        try:
            async for ev in pinged:
                if isinstance(ev, str):
                    yield ev
                    continue
                yield _sse(ev)
        except Exception:  # noqa: BLE001
            logger.exception("节点问答 SSE 转发异常")
            yield _sse({"type": "error", "detail": "服务异常，请稍后重试"})
        finally:
            try:
                await pinged.aclose()
            except Exception:  # noqa: BLE001
                pass

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


__all__ = ["router"]
