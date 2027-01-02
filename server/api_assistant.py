"""云端 AI 助教会话路由（批次 4 第一轮）。

对齐桌面前端主要助教会话场景（document / bank_question / global 与
reading / exercise / bank / global 现场），保留前端 DTO 与 SSE 事件协议；
消息持久化到租户 learnflow.db，模型调用经 ModelCaller 记录用量，
写工具经确认卡放行并在确认时重校验账号、资源与版本。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, AsyncIterator

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from learnflow_core.assistant_tools import (
    CLOUD_TOOL_LABELS,
    extract_cloud_tool_key_ids,
    select_cloud_tool_schemas,
    summarize_cloud_tool_args,
)
from learnflow_core.workspace import WorkspaceError

from server.assistant_agent import stream_cloud_assistant_reply
from server.assistant_context import build_assistant_messages
from server.assistant_store import (
    ASSISTANT_CONTEXT_TYPES,
    CONVERSATION_KIND_ASSISTANT,
    add_message,
    clear_messages,
    expire_pending_for_turn,
    fetch_conversation,
    get_or_create_assistant_session,
    list_messages,
    message_out,
)
from server.assistant_tools import confirm_tool_call
from server.bank_store import fetch_question
from server.course_store import fetch_document
from server.tenant_config import ModelConfigError, load_llm_runtime_config
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_assistant")

router = APIRouter(tags=["assistant"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}

_MAX_META_REFS = 12


class AssistantSessionRequest(BaseModel):
    context_type: str
    context_id: str = ""


class AssistantMessageRequest(BaseModel):
    content: str = Field(max_length=8000)
    scene: dict[str, Any] = Field(default_factory=dict)


class ToolConfirmRequest(BaseModel):
    approve: bool
    remember: bool = False
    confirm_seq: int = Field(gt=0, le=2**53 - 1)


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _with_idle_ping(
    source: AsyncIterator[Any], interval: float = 15.0
) -> AsyncIterator[Any]:
    """空闲心跳：等待慢模型/工具确认期间发 SSE 注释帧，不取消上游任务。"""
    aiter = source.__aiter__()
    next_task: "asyncio.Task[Any] | None" = None
    try:
        while True:
            if next_task is None or next_task.done():
                next_task = asyncio.ensure_future(aiter.__anext__())
            ping_task = asyncio.ensure_future(asyncio.sleep(interval))
            try:
                done, _ = await asyncio.wait(
                    {next_task, ping_task}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                ping_task.cancel()
            if next_task not in done:
                yield ": ping\n\n"
                continue
            try:
                evt = next_task.result()
            except StopAsyncIteration:
                next_task = None
                return
            next_task = None
            yield evt
    finally:
        if next_task is not None and not next_task.done():
            next_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                await next_task
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()


@router.post("/api/assistant/session")
async def assistant_session(body: AssistantSessionRequest):
    context_type = str(body.context_type or "").strip()
    if context_type not in ASSISTANT_CONTEXT_TYPES:
        raise HTTPException(status_code=400, detail="不支持的会话归属域")
    context_id = str(body.context_id or "").strip()
    workspace = get_current_server_workspace()
    if context_type == "global":
        context_id = context_id or "global"
    else:
        if not context_id:
            raise HTTPException(
                status_code=400,
                detail="缺少文档 ID" if context_type == "document" else "缺少题目 ID",
            )
        try:
            async with workspace.session() as db:
                if context_type == "document":
                    if await fetch_document(db, context_id) is None:
                        raise HTTPException(status_code=404, detail="文档不存在")
                elif await fetch_question(db, context_id) is None:
                    raise HTTPException(status_code=404, detail="题目不存在")
        except HTTPException:
            raise
        except WorkspaceError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
    try:
        async with workspace.session() as db:
            conv = await get_or_create_assistant_session(db, context_type, context_id)
            await db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return {
        "conversation_id": str(conv["id"]),
        "context_type": str(conv["context_type"]),
        "context_id": str(conv["context_id"]),
    }


@router.get("/api/conversations/{conversation_id}/messages")
async def get_conversation_messages(conversation_id: str):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            conv = await fetch_conversation(db, conversation_id)
            if conv is None:
                raise HTTPException(status_code=404, detail="对话不存在")
            rows = await list_messages(db, conversation_id)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return [message_out(r) for r in rows]


@router.delete("/api/conversations/{conversation_id}/messages")
async def clear_conversation_messages(conversation_id: str):
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            conv = await fetch_conversation(db, conversation_id)
            if conv is None or str(conv.get("kind") or "") != CONVERSATION_KIND_ASSISTANT:
                raise HTTPException(status_code=404, detail="AI 助教会话不存在")
            deleted = await clear_messages(db, conversation_id)
            await db.commit()
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return {"ok": True, "deleted": deleted}


@router.post("/api/conversations/{conversation_id}/tool-confirm")
async def assistant_tool_confirm(conversation_id: str, body: ToolConfirmRequest):
    workspace = get_current_server_workspace()
    try:
        return await confirm_tool_call(
            workspace,
            conversation_id,
            approve=bool(body.approve),
            confirm_seq=body.confirm_seq,
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@router.post("/api/conversations/{conversation_id}/messages/stream")
async def assistant_message_stream(conversation_id: str, body: AssistantMessageRequest):
    content = str(body.content or "")
    if not content.strip():
        raise HTTPException(status_code=400, detail="消息内容为空")
    scene = body.scene if isinstance(body.scene, dict) else {}
    workspace = get_current_server_workspace()
    try:
        async with workspace.session() as db:
            conv = await fetch_conversation(db, conversation_id)
            if conv is None:
                raise HTTPException(status_code=404, detail="对话不存在")
            if str(conv.get("kind") or "") != CONVERSATION_KIND_ASSISTANT:
                raise HTTPException(
                    status_code=400,
                    detail="该会话不是 AI 助教会话，请使用原消息接口",
                )
            conv_id = str(conv["id"])
            conv_context_type = str(conv.get("context_type") or "global")
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    # 模型配置校验先于持久化：未配置时快速 400，不留下孤儿提问
    try:
        config = await load_llm_runtime_config(workspace, scene="chat")
    except ModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        async with workspace.session() as db:
            user_row = await add_message(db, conv_id, "user", content)
            await db.commit()
        user_msg_dict = message_out(user_row)
    except WorkspaceError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    try:
        async with workspace.session() as db:
            conv = await fetch_conversation(db, conv_id)
            if conv is None:
                raise HTTPException(status_code=404, detail="对话不存在")
            messages, _evolve_scope, exclude_doc, guardrail_mode = (
                await build_assistant_messages(workspace, db, conv, scene)
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("助教上下文组装失败")
        raise HTTPException(
            status_code=500, detail="助教上下文组装失败，请稍后重试"
        ) from exc

    recent_users = [
        str(m.get("content") or "") for m in messages if m.get("role") == "user"
    ]
    tools = select_cloud_tool_schemas(
        conv_context_type, content, recent_users[:-1]
    )
    prepared = (messages, tools)
    user_msg_id = str(user_msg_dict["id"])

    async def gen():
        yield _sse({"type": "user_ack", "message": user_msg_dict})
        buffer: list[str] = []
        stream_finished = False
        saved_msg_id: list[str | None] = [None]
        error_detail: str | None = None

        meta_refs: list[dict[str, str]] = []
        seen_refs: set[tuple[str, str]] = set()
        meta_plots: list[dict[str, Any]] = []
        meta_tool_calls: list[dict[str, Any]] = []
        pending_args_by_name: dict[str, list[dict[str, Any]]] = {}
        invalidate_scopes: list[str] = []
        seen_inv: set[str] = set()

        def build_meta(*, partial: bool = False) -> dict[str, Any]:
            meta: dict[str, Any] = {}
            if partial:
                meta["partial"] = True
            if meta_tool_calls:
                meta["tool_calls"] = meta_tool_calls
            if meta_refs:
                meta["references"] = meta_refs
            if meta_plots:
                meta["plots"] = meta_plots
            return meta

        async def persist_reply() -> str | None:
            if saved_msg_id[0] is not None:
                return saved_msg_id[0]
            full_content = "".join(buffer)
            if not full_content.strip() and not meta_tool_calls and not meta_refs and not meta_plots:
                return None
            meta_obj = build_meta(partial=not stream_finished)
            try:
                async with workspace.session() as s:
                    saved = await add_message(
                        s, conv_id, "assistant", full_content, meta_obj
                    )
                    await s.commit()
                    saved_msg_id[0] = str(saved["id"])
                    return saved_msg_id[0]
            except WorkspaceError:
                logger.debug("租户会话已失效，跳过助教回复落库")
                return None
            except Exception:  # noqa: BLE001
                logger.exception("助教回复落库失败（忽略，不影响流已发内容）")
                return None

        agent_stream = stream_cloud_assistant_reply(
            workspace,
            config,
            conv_id,
            conv_context_type,
            prepared,
            user_msg_id,
            exclude_doc,
            guardrail_mode,
        )
        pinged = _with_idle_ping(agent_stream)
        try:
            async for evt in pinged:
                if isinstance(evt, str):
                    yield evt
                    continue
                etype = evt.get("type")
                if etype == "delta":
                    buffer.append(str(evt.get("text") or ""))
                elif etype == "tool_call" and evt.get("name"):
                    tname = str(evt["name"])
                    targs = evt.get("args") if isinstance(evt.get("args"), dict) else {}
                    pending_args_by_name.setdefault(tname, []).append(targs)
                elif etype == "tool_result" and evt.get("name"):
                    tname = str(evt["name"])
                    result = (
                        evt.get("result")
                        if isinstance(evt.get("result"), dict)
                        else {}
                    )
                    queue = pending_args_by_name.get(tname) or []
                    targs = queue.pop(0) if queue else {}
                    status = (
                        "error"
                        if "error" in result
                        else str(result.get("status") or "success")
                    )
                    trace: dict[str, Any] = {
                        "name": tname,
                        "label": CLOUD_TOOL_LABELS.get(tname, tname),
                        "summary": summarize_cloud_tool_args(targs),
                        "status": status,
                    }
                    key_ids = extract_cloud_tool_key_ids(targs, result)
                    if key_ids:
                        trace["key_ids"] = key_ids
                    meta_tool_calls.append(trace)
                    inv_list = evt.get("invalidate")
                    if isinstance(inv_list, list):
                        for k in inv_list:
                            ks = str(k)
                            if ks and ks not in seen_inv:
                                seen_inv.add(ks)
                                invalidate_scopes.append(ks)
                elif etype == "reference" and isinstance(evt.get("references"), list):
                    for r in evt["references"]:
                        if not isinstance(r, dict):
                            continue
                        key = (str(r.get("label") or ""), str(r.get("href") or ""))
                        if key[0] and key not in seen_refs and len(meta_refs) < _MAX_META_REFS:
                            seen_refs.add(key)
                            meta_refs.append({"label": key[0], "href": key[1]})
                elif etype == "plot" and isinstance(evt.get("svg"), str) and evt["svg"].strip():
                    if len(meta_plots) < 6:
                        meta_plots.append(
                            {
                                "svg": evt["svg"],
                                "expressions": str(evt.get("expressions") or ""),
                            }
                        )
                elif etype == "done":
                    stream_finished = True
                    break
                elif etype == "error":
                    error_detail = str(evt.get("detail") or "生成失败，请重试")
                    yield _sse(evt)
                    break
                yield _sse(evt)
        except Exception:  # noqa: BLE001
            logger.exception("助教 SSE 事件转发异常")
            error_detail = "服务异常，请稍后重试"
            try:
                yield _sse({"type": "error", "detail": error_detail})
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                await pinged.aclose()
            except Exception:  # noqa: BLE001
                pass
            try:
                await persist_reply()
            except Exception:  # noqa: BLE001
                logger.exception("助教半截回复落库失败（忽略，不影响流已发内容）")
            try:
                async with workspace.session() as s:
                    await expire_pending_for_turn(s, conv_id, user_msg_id)
                    await s.commit()
            except Exception:  # noqa: BLE001
                logger.debug("收口本轮待确认工具失败（忽略）", exc_info=True)

        if error_detail:
            return
        msg_id = saved_msg_id[0] or await persist_reply()
        full_content = "".join(buffer)
        meta_obj = build_meta(partial=False)
        done_evt: dict[str, Any] = {
            "type": "done",
            "message_id": msg_id,
            "content": full_content,
            "meta": meta_obj,
        }
        if invalidate_scopes:
            done_evt["invalidate"] = invalidate_scopes
        yield _sse(done_evt)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


__all__ = ["router"]
