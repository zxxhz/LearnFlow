"""Agent 工具调度执行器：多轮 Tool Calling 闭环与流式生成。"""
import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.agent_tools.registry import (
    AGENT_TOOLS_SCHEMA,
    DESTRUCTIVE_TOOLS,
    SENSITIVE_TOOLS,
    TOOL_LABELS,
    execute_tool,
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


async def stream_agent_with_tools(
    adapter: OpenAICompatAdapter,
    messages: list[dict],
    *,
    db: AsyncSession | None = None,
    tools: list[dict] | None = None,
    max_tool_steps: int = 2,
    context: dict[str, Any] | None = None,
    confirm_sensitive: Callable[[str, dict, int], Awaitable[bool]] | None = None,
    is_auto_approved: Callable[[str], bool] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """支持工具调用的 Agent 执行器。

    事件类型：
    - {"type": "tool_call", "name": str, "args": dict, "needs_confirm"?: bool, "confirm_seq"?: int}
    - {"type": "tool_result", "name": str, "result": dict}
    - {"type": "delta", "text": str}
    - {"type": "done"}
    context：服务层注入的调用现场（如当前文档 ID），透传给 execute_tool。
    confirm_sensitive：敏感工具（SENSITIVE_TOOLS）执行前的授权回调——返回 True 放行、False 跳过；
    实现方负责（经 SSE 事件 + 等待用户响应）拿到授权，未提供时按既有行为直接执行。
    """
    tools_to_use = tools or AGENT_TOOLS_SCHEMA
    history = list(messages)
    final_content: str | None = None
    tool_seq = 0

    for step in range(max_tool_steps):
        try:
            msg = await adapter.chat_raw(history, tools=tools_to_use)
        except (LLMAuthError, LLMRateLimitError, LLMConnectionError):
            raise
        except Exception as e:
            if step == 0:
                logger.warning("Tool Calling 评估失败，降级到纯文本流式: %s", e)
                break
            raise

        tool_calls = getattr(msg, "tool_calls", None)
        if not tool_calls:
            # 模型未触发工具，已在当前轮次获得完整回答内容
            final_content = msg.content or ""
            break

        # 存在模型触发的工具调用
        tc_dicts = []
        for tc in tool_calls:
            tc_dicts.append({
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                },
            })

        history.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": tc_dicts,
        })

        for tc in tool_calls:
            fn_name = tc.function.name
            raw_args = tc.function.arguments
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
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
                        "tool_call_id": tc.id,
                        "content": json.dumps(skipped, ensure_ascii=False),
                    })
                    continue
            else:
                yield {"type": "tool_call", "name": fn_name, "args": args}

            # P3-10（v0.5.8 全量体检）：execute_tool 无统一超时（仅绘图工具自带 10s），
            # 上游卡死会让 SSE 永久无帧。15 分钟兜底上限——create_course 含 LLM
            # 重试链路（3 次 × 180s）加生成落库的最坏时长仍在限内
            try:
                result = await asyncio.wait_for(
                    execute_tool(fn_name, args, db=db, context=context),
                    timeout=_TOOL_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning("工具执行超时中止: %s", fn_name)
                # A9（v0.5.10 体检）：被取消工具的半截 ORM 变更必须回滚隔离——
                # 否则会被后续写工具的 commit 顺带落库，残留写事务也会持锁到流结束
                with contextlib.suppress(Exception):
                    await db.rollback()
                result = {
                    "status": "error",
                    "message": "工具执行超时（15 分钟上限），已中止；请把任务拆小后重试。",
                }
            yield {"type": "tool_result", "name": fn_name, "result": result}

            # 大体积二进制产物（如 SVG 图像）只走前端事件，不进 LLM 历史，防止撑爆上下文
            history_result = {k: v for k, v in result.items() if k != "svg"}
            if "svg" in result:
                history_result["note"] = "函数图像已生成并实时展示给学生，请基于该图像继续讲解"
            history.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(history_result, ensure_ascii=False),
            })

    # 若已有完整的生成文本，以平滑打字机分块推送，避免二次调用 LLM 产生双倍费用和额外等待
    if final_content:
        chunk_size = 12
        for i in range(0, len(final_content), chunk_size):
            yield {"type": "delta", "text": final_content[i:i + chunk_size]}
            if len(final_content) > chunk_size:
                await asyncio.sleep(0.01)
        yield {"type": "done"}
        return

    # 工具交互完成或未获得预生成文本时，进行流式回答
    has_tool_history = any(m.get("role") == "tool" for m in history)
    chat_kwargs: dict[str, Any] = {"stream": True}
    if has_tool_history:
        chat_kwargs["tools"] = tools_to_use
    deltas = await adapter.chat(history, **chat_kwargs)
    yielded_any = False
    try:
        try:
            async for delta in deltas:
                yielded_any = True
                yield {"type": "delta", "text": delta}
        except LLMServiceError:
            if not has_tool_history or yielded_any:
                raise
            # 某些兼容网关不支持携带 tool_calls/tool 历史的流式请求或拒绝 tools 参数：
            # 折叠为纯文本上下文后重流一次
            await deltas.aclose()
            deltas = await adapter.chat(_flatten_tool_history(history), stream=True)
            async for delta in deltas:
                yield {"type": "delta", "text": delta}
    finally:
        try:
            await deltas.aclose()
        except Exception:
            pass
    yield {"type": "done"}
