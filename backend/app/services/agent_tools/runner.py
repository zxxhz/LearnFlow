"""Agent 工具调度执行器：原生流式 Tool Calling 闭环与短事务工具执行。"""
import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any, AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.agent_tools.registry import (
    AGENT_TOOLS_SCHEMA,
    DESTRUCTIVE_TOOLS,
    SENSITIVE_TOOLS,
    TOOL_LABELS,
    execute_tool,
    get_invalidation_keys,
)
from app.services.llm.errors import (
    LLMAuthError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMServiceError,
)
from app.services.llm.openai_compat import OpenAICompatAdapter

logger = logging.getLogger(__name__)

# 工具执行统一兜底超时（v0.5.8 全量体检 P3-10）：个别工具（绘图）自带 10s 短超时，
# 其余无界——create_course 含 LLM 重试链路（3 次 × 180s）加生成落库的最坏时长
# 仍在限内，上游卡死时由 wait_for 中止并回错误事件，SSE 不再永久无帧
_TOOL_TIMEOUT_SECONDS = 900.0


def _summarize_args(args: dict[str, Any]) -> str:
    """确认卡用的参数摘要：取前几个非空参数值截断拼接，避免整段内容上卡。"""
    parts: list[str] = []
    for key, value in args.items():
        if value is None or value == "" or key.startswith("_"):
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if key in ("code", "markdown", "text", "source_text", "prompt"):
            text = f"{len(str(value))} 字内容"
        parts.append(f"{key}={text[:60]}")
        if len(parts) >= 3:
            break
    return "；".join(parts) or "（无参数）"


def _flatten_tool_history(history: list[dict]) -> list[dict]:
    """当后续流式接口不支持 tool_calls / role=tool 消息时，将其折叠为纯文本上下文。"""
    flattened: list[dict] = []
    tool_summaries: list[str] = []
    for msg in history:
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            calls = [
                f"{tc.get('function', {}).get('name', '')}({tc.get('function', {}).get('arguments', '')})"
                for tc in (msg.get("tool_calls") or [])
            ]
            content = (msg.get("content") or "").strip()
            note = f"{content}\n[已调用工具：{'; '.join(calls)}]".strip()
            tool_summaries.append(note)
        elif role == "tool":
            tool_summaries.append(f"[工具返回结果] {msg.get('content', '')}")
        else:
            if tool_summaries:
                flattened.append({"role": "assistant", "content": "\n".join(tool_summaries)})
                tool_summaries.clear()
            flattened.append(msg)
    if tool_summaries:
        flattened.append({"role": "assistant", "content": "\n".join(tool_summaries)})
        flattened.append({"role": "user", "content": "请基于以上工具执行结果继续回答。"})
    return flattened


async def _run_tool_call(
    fn_name: str,
    args: dict[str, Any],
    *,
    db: AsyncSession | None,
    db_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None,
    context: dict[str, Any] | None,
) -> dict[str, Any]:
    """执行单个工具：传入 db_factory 时使用独立短会话，避免长 SSE 流持锁。"""
    if db_factory is not None:
        async with db_factory() as tool_db:
            try:
                return await asyncio.wait_for(
                    execute_tool(fn_name, args, db=tool_db, context=context),
                    timeout=_TOOL_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning("工具执行超时中止: %s", fn_name)
                with contextlib.suppress(Exception):
                    await tool_db.rollback()
                return {
                    "status": "error",
                    "message": "工具执行超时（15 分钟上限），已中止；请把任务拆小后重试。",
                }
    try:
        return await asyncio.wait_for(
            execute_tool(fn_name, args, db=db, context=context),
            timeout=_TOOL_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("工具执行超时中止: %s", fn_name)
        if db is not None:
            with contextlib.suppress(Exception):
                await db.rollback()
        return {
            "status": "error",
            "message": "工具执行超时（15 分钟上限），已中止；请把任务拆小后重试。",
        }


async def stream_agent_with_tools(
    adapter: OpenAICompatAdapter,
    messages: list[dict],
    *,
    db: AsyncSession | None = None,
    db_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
    tools: list[dict] | None = None,
    max_tool_steps: int = 6,
    context: dict[str, Any] | None = None,
    confirm_sensitive: Callable[[str, dict, int], Awaitable[bool]] | None = None,
    is_auto_approved: Callable[[str], bool] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """支持原生流式工具调用的 Agent 执行器。

    事件类型：
    - {"type": "tool_call", "name": str, "args": dict, "needs_confirm"?: bool, "confirm_seq"?: int, "allow_remember"?: bool}
    - {"type": "tool_result", "name": str, "result": dict, "invalidate"?: list[str]}
    - {"type": "delta", "text": str}
    - {"type": "done"}
    """
    tools_to_use = tools if tools is not None else AGENT_TOOLS_SCHEMA
    history = list(messages)
    tool_seq = 0

    for step in range(max_tool_steps):
        step_content = ""
        step_tool_calls: list[dict[str, Any]] = []
        step_emitted_delta = False

        try:
            event_stream = adapter.stream_chat_with_tools(history, tools=tools_to_use)
            try:
                async for ev in event_stream:
                    if ev.get("type") == "delta" and ev.get("text"):
                        step_emitted_delta = True
                        yield ev
                    elif ev.get("type") == "message_end":
                        step_content = str(ev.get("content") or "")
                        step_tool_calls = list(ev.get("tool_calls") or [])
            finally:
                with contextlib.suppress(Exception):
                    await event_stream.aclose()
        except (LLMAuthError, LLMRateLimitError, LLMConnectionError):
            raise
        except Exception as e:
            if step == 0 and not step_emitted_delta:
                logger.warning("流式 Tool Calling 失败，降级到纯文本流式: %s", e)
                deltas = await adapter.chat(history, stream=True)
                try:
                    async for delta in deltas:
                        if delta:
                            yield {"type": "delta", "text": delta}
                finally:
                    with contextlib.suppress(Exception):
                        await deltas.aclose()
                yield {"type": "done"}
                return
            raise

        if not step_tool_calls:
            # 本步未触发工具：回答已通过原生流式推送完成
            yield {"type": "done"}
            return

        history.append({
            "role": "assistant",
            "content": step_content,
            "tool_calls": step_tool_calls,
        })

        for tc in step_tool_calls:
            fn_info = tc.get("function") or {}
            fn_name = str(fn_info.get("name") or "")
            raw_args = fn_info.get("arguments")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}

            need_confirm = (
                bool(confirm_sensitive)
                and fn_name in SENSITIVE_TOOLS
                and not (is_auto_approved is not None and is_auto_approved(fn_name))
            )
            if need_confirm:
                tool_seq += 1
                yield {
                    "type": "tool_call",
                    "name": fn_name,
                    "label": TOOL_LABELS.get(fn_name, fn_name),
                    "summary": _summarize_args(args),
                    "destructive": fn_name in DESTRUCTIVE_TOOLS,
                    "allow_remember": fn_name == "run_sandbox_code",
                    "args": args,
                    "needs_confirm": True,
                    "confirm_seq": tool_seq,
                }
                allowed = await confirm_sensitive(fn_name, args, tool_seq)
                if not allowed:
                    skipped = {
                        "status": "skipped",
                        "message": "学员未授权本次操作，已跳过；请改用讲解说明，或提示学员到对应页面手动执行。",
                    }
                    yield {"type": "tool_result", "name": fn_name, "result": skipped}
                    history.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id") or "",
                        "content": json.dumps(skipped, ensure_ascii=False),
                    })
                    continue
            else:
                yield {"type": "tool_call", "name": fn_name, "label": TOOL_LABELS.get(fn_name, fn_name), "args": args}

            result = await _run_tool_call(
                fn_name,
                args,
                db=db,
                db_factory=db_factory,
                context=context,
            )
            evt_payload: dict[str, Any] = {
                "type": "tool_result",
                "name": fn_name,
                "result": result,
            }
            if (
                isinstance(result, dict)
                and "error" not in result
                and result.get("status") not in ("skipped", "error")
            ):
                inv = get_invalidation_keys(fn_name, args)
                if inv:
                    evt_payload["invalidate"] = inv
            yield evt_payload

            # 大体积二进制产物（如 SVG 图像）只走前端事件，不进 LLM 历史，防止撑爆上下文
            history_result = {k: v for k, v in result.items() if k != "svg"} if isinstance(result, dict) else result
            if isinstance(history_result, dict) and isinstance(result, dict) and "svg" in result:
                history_result["note"] = "函数图像已生成并实时展示给学生，请基于该图像继续讲解"
            history.append({
                "role": "tool",
                "tool_call_id": tc.get("id") or "",
                "content": json.dumps(history_result, ensure_ascii=False),
            })

    # 工具步数耗尽后强制收束最终回答：显式 tool_choice="none" 防止网关继续吐 tool_calls 导致静默空回复
    yielded_any = False
    try:
        final_stream = adapter.stream_chat_with_tools(
            history, tools=tools_to_use, tool_choice="none"
        )
        try:
            async for ev in final_stream:
                if ev.get("type") == "delta" and ev.get("text"):
                    yielded_any = True
                    yield ev
        finally:
            with contextlib.suppress(Exception):
                await final_stream.aclose()
    except LLMServiceError:
        if yielded_any:
            raise
    except Exception:
        if yielded_any:
            raise

    if not yielded_any:
        # 某些兼容网关忽略 tool_choice="none" 或不支持带 tool 历史的流式请求：折叠为纯文本上下文再流一次
        deltas = await adapter.chat(_flatten_tool_history(history), stream=True)
        try:
            async for delta in deltas:
                if delta:
                    yield {"type": "delta", "text": delta}
        finally:
            with contextlib.suppress(Exception):
                await deltas.aclose()
    yield {"type": "done"}
