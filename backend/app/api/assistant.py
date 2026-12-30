"""统一「AI 助教」API（v0.5.0+）：全站唯一的答疑会话入口。

- POST /assistant/session：按归属域（document / bank_question / global）幂等取回会话 ID；
- POST /conversations/{id}/messages/stream：统一流式答疑（短会话、Message.meta 持久化、工具调用与缓存失效事件）；
- DELETE /conversations/{id}/messages：清空助教会话消息；
- POST /conversations/{id}/tool-confirm：落学员对敏感工具的授权决定（支持 confirm_seq 精确匹配）。

划线答疑（kind=annotation）的旧端点保持不变，历史兼容由 conversations.py 承担。
"""
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import async_session_factory, get_db
from app.core.sse import with_idle_ping
from app.models import Conversation, Message
from app.models.conversation import CONVERSATION_KIND_ASSISTANT
from app.schemas.conversation import MessageOut
from app.services.agent_tools.registry import (
    TOOL_LABELS,
    extract_tool_key_ids,
    select_tool_schemas,
)
from app.services.agent_tools.runner import _summarize_args
from app.services.assistant import (
    ASSISTANT_CONTEXT_TYPES,
    build_assistant_messages,
    build_evolution_interaction,
    clear_assistant_messages,
    get_or_create_assistant_session,
    resolve_tool_confirm,
    should_evolve_profile,
    stream_assistant_reply,
)
from app.services.llm import create_adapter_from_settings
from app.services.profile import (
    MISCONCEPTION_SOURCE_CONVERSATION,
    trigger_profile_evolution,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["assistant"])

_MAX_META_PLOTS = 4
_MAX_META_PLOT_CHARS = 120_000


class AssistantSessionRequest(BaseModel):
    context_type: str  # document / bank_question / global
    context_id: str = ""


class AssistantMessageRequest(BaseModel):
    # 与 MessageCreate(max_length=8000) 对齐：原始未限长消息全文落库会持久膨胀
    content: str = Field(max_length=8000)
    # 每条消息附带的现场上下文（阅读划选 / 练习代码与判题 / 题库作答），场景护栏按此切换
    scene: dict = Field(default_factory=dict)


class ToolConfirmRequest(BaseModel):
    approve: bool
    # 仅 run_sandbox_code 生效：勾选「本会话自动执行」后同一会话内不再逐次询问
    remember: bool = False
    # 精确匹配当前确认卡序号，防止并发确认误落到别的工具请求
    confirm_seq: int | None = None


@router.post("/assistant/session")
async def assistant_session(
    body: AssistantSessionRequest, db: AsyncSession = Depends(get_db)
):
    if body.context_type not in ASSISTANT_CONTEXT_TYPES:
        raise HTTPException(status_code=400, detail="不支持的会话归属域")
    try:
        conv = await get_or_create_assistant_session(
            db, body.context_type, body.context_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {
        "conversation_id": conv.id,
        "context_type": conv.context_type,
        "context_id": conv.context_id,
    }


@router.delete("/conversations/{conversation_id}/messages")
async def assistant_clear_messages(
    conversation_id: str, db: AsyncSession = Depends(get_db)
):
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.kind != CONVERSATION_KIND_ASSISTANT:
        raise HTTPException(status_code=404, detail="AI 助教会话不存在")
    deleted = await clear_assistant_messages(db, conversation_id)
    return {"ok": True, "deleted": deleted}


@router.post("/conversations/{conversation_id}/tool-confirm")
async def assistant_tool_confirm(
    conversation_id: str, body: ToolConfirmRequest, db: AsyncSession = Depends(get_db)
):
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.kind != CONVERSATION_KIND_ASSISTANT:
        raise HTTPException(status_code=404, detail="AI 助教会话不存在")
    ok = resolve_tool_confirm(
        conversation_id, body.approve, body.remember, confirm_seq=body.confirm_seq
    )
    if not ok:
        raise HTTPException(status_code=409, detail="当前没有等待确认的工具执行请求")
    return {"ok": True, "remember": body.remember and body.approve}


@router.post("/conversations/{conversation_id}/messages/stream")
async def assistant_message_stream(
    conversation_id: str,
    body: AssistantMessageRequest,
    db: AsyncSession = Depends(get_db),
):
    conv = await db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="对话不存在")
    if conv.kind != CONVERSATION_KIND_ASSISTANT:
        raise HTTPException(status_code=400, detail="该会话不是 AI 助教会话，请使用原消息接口")
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="消息内容为空")

    # LLM 配置校验先于任何持久化：未配置时快速 400，不留下没有回应的孤儿提问
    adapter = await create_adapter_from_settings(db, scene="chat")

    user_msg = Message(conversation_id=conv.id, role="user", content=body.content)
    db.add(user_msg)
    await db.commit()
    await db.refresh(user_msg)
    user_msg_dict = MessageOut.model_validate(user_msg).model_dump()

    conv_id = conv.id
    conv_context_type = str(conv.context_type or "global")
    scene = body.scene if isinstance(body.scene, dict) else {}

    # 在进入长 SSE 流之前完成上下文组装、学科域解析与工具路由；生成器内不再持有请求级 db
    try:
        messages, evolve_scope, exclude_doc, guardrail_mode = await build_assistant_messages(
            db, conv, scene
        )
    except Exception as e:  # noqa: BLE001
        logger.exception("助教上下文组装失败")
        raise HTTPException(status_code=500, detail="助教上下文组装失败，请稍后重试") from e

    recent_users = [
        str(m.get("content") or "") for m in messages if m.get("role") == "user"
    ]
    selected_tools = select_tool_schemas(
        conv_context_type,
        body.content,
        recent_users[:-1],
    )
    prepared = (messages, exclude_doc, guardrail_mode, selected_tools)

    async def gen():
        yield f"data: {json.dumps({'type': 'user_ack', 'message': user_msg_dict}, ensure_ascii=False)}\n\n"
        buffer: list[str] = []
        stream_finished = False
        saved_msg_id: list[str | None] = [None]

        # 本轮需持久化到 Message.meta 的结构化附加信息
        meta_refs: list[dict[str, Any]] = []
        seen_refs: set[tuple[str, str]] = set()
        meta_plots: list[str] = []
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

        agent_stream = with_idle_ping(
            stream_assistant_reply(None, conv, scene, adapter, prepared=prepared)
        )

        async def persist_reply() -> str | None:
            """已生成的回复（含断连/异常时的半截与元数据）落库，保证 user/assistant 成对。"""
            if saved_msg_id[0] is not None:
                return saved_msg_id[0]
            full_content = "".join(buffer)
            if not full_content.strip() and not meta_tool_calls and not meta_plots:
                return None
            meta_obj = build_meta(partial=not stream_finished)
            async with async_session_factory() as s:
                saved = Message(
                    conversation_id=conv_id,
                    role="assistant",
                    content=full_content,
                    meta=json.dumps(meta_obj, ensure_ascii=False),
                )
                s.add(saved)
                await s.commit()
                saved_msg_id[0] = saved.id
                return saved.id

        try:
            async for evt in agent_stream:
                if isinstance(evt, str):
                    yield evt
                    continue
                etype = evt.get("type")
                if etype == "delta":
                    buffer.append(evt.get("text", ""))
                elif etype == "tool_call" and evt.get("name"):
                    tname = str(evt["name"])
                    targs = evt.get("args") if isinstance(evt.get("args"), dict) else {}
                    pending_args_by_name.setdefault(tname, []).append(targs)
                elif etype == "tool_result" and evt.get("name"):
                    tname = str(evt["name"])
                    result = evt.get("result") if isinstance(evt.get("result"), dict) else {}
                    queue = pending_args_by_name.get(tname) or []
                    targs = queue.pop(0) if queue else {}
                    status = (
                        "error"
                        if "error" in result
                        else str(result.get("status") or "success")
                    )
                    trace: dict[str, Any] = {
                        "name": tname,
                        "label": TOOL_LABELS.get(tname, tname),
                        "summary": _summarize_args(targs),
                        "status": status,
                    }
                    key_ids = extract_tool_key_ids(targs, result)
                    if key_ids:
                        trace["key_ids"] = key_ids
                    meta_tool_calls.append(trace)
                    if (
                        tname == "render_math_plot"
                        and isinstance(result.get("svg"), str)
                        and result["svg"]
                        and len(meta_plots) < _MAX_META_PLOTS
                        and len(result["svg"]) <= _MAX_META_PLOT_CHARS
                    ):
                        meta_plots.append(result["svg"])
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
                        if key[0] and key not in seen_refs:
                            seen_refs.add(key)
                            meta_refs.append({"label": key[0], "href": key[1]})
                elif etype == "done":
                    stream_finished = True
                    break
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
        except Exception:  # noqa: BLE001
            logger.exception("助教 SSE 事件转发异常")
            yield f"data: {json.dumps({'type': 'error', 'detail': '服务异常，请稍后重试'}, ensure_ascii=False)}\n\n"
            return
        finally:
            try:
                await agent_stream.aclose()
            except Exception:
                pass
            try:
                await persist_reply()
            except Exception:  # noqa: BLE001
                logger.exception("半截回复落库失败（忽略，不影响流已发内容）")

        msg_id = saved_msg_id[0] or await persist_reply()
        full_content = "".join(buffer)
        meta_obj = build_meta(partial=False)

        # 画像演进：经门控（长度/纯运维过滤/60s 冷却）后触发后台演进
        tools_used = [t["name"] for t in meta_tool_calls if t.get("name")]
        if full_content.strip() and should_evolve_profile(
            conv_id, body.content, full_content, tools_used
        ):
            try:
                context_text, interaction_text = build_evolution_interaction(
                    body.content, full_content, scene
                )
                trigger_profile_evolution(
                    context=context_text,
                    interaction=interaction_text,
                    scope=evolve_scope,
                    source_type=MISCONCEPTION_SOURCE_CONVERSATION,
                    source_id=conv_id,
                )
            except Exception:  # noqa: BLE001
                logger.exception("助教画像演进失败（不影响会话）")

        done_evt: dict[str, Any] = {
            "type": "done",
            "message_id": msg_id,
            "content": full_content,
            "meta": meta_obj,
        }
        if invalidate_scopes:
            done_evt["invalidate"] = invalidate_scopes
        yield f"data: {json.dumps(done_evt, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Content-Type": "text/event-stream; charset=utf-8",
        },
    )
