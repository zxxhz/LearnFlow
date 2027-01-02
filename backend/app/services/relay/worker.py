"""桌面专用推理 worker（批次 5 首轮）。

只接收云端经专用推理协议下发的 ``infer_request``：用本机配置的模型流式生成，
回传增量文本、最终内容/工具调用（仅作为数据回传，不在桌面执行）、用量或错误/取消。
绝不向本地 FastAPI 业务接口发起 HTTP 请求，也不访问桌面系统、文件或代码执行能力。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

from learnflow_core.generation import estimate_prompt_tokens, estimate_tokens
from learnflow_core.relay_protocol import validate_inference_payload

logger = logging.getLogger(__name__)

# 测试注入：async (messages, options) -> AsyncIterator[dict]（无真实外部模型）
_stream_override: Callable[[list[dict], dict[str, Any]], AsyncIterator[dict[str, Any]]] | None = None


def set_local_inference_stream_override(
    fn: Callable[[list[dict], dict[str, Any]], AsyncIterator[dict[str, Any]]] | None,
) -> None:
    global _stream_override
    _stream_override = fn


def _error_code_from_exception(exc: Exception) -> str:
    name = type(exc).__name__
    mapping = {
        "LLMNotConfiguredError": "LLM_NOT_CONFIGURED",
        "LLMAuthError": "LLM_AUTH_ERROR",
        "LLMRateLimitError": "LLM_RATE_LIMIT",
        "LLMConnectionError": "LLM_CONNECTION_ERROR",
        "LLMServiceError": "LLM_SERVICE_ERROR",
        "LLMParseError": "LLM_PARSE_ERROR",
    }
    return mapping.get(name, "LLM_SERVICE_ERROR")


async def _default_stream(
    messages: list[dict], options: dict[str, Any]
) -> AsyncIterator[dict[str, Any]]:
    """从本机 app_settings 读取模型配置并流式调用本地适配器。"""
    from app.core.db import async_session_factory
    from app.services.llm import create_adapter_from_settings

    scene = str(options.get("scene") or "chat")
    async with async_session_factory() as db:
        adapter = await create_adapter_from_settings(db, scene=scene)
    tools = options.get("tools")
    if tools:
        async for ev in adapter.stream_chat_with_tools(
            messages,
            tools=tools,
            tool_choice=options.get("tool_choice"),
            max_tokens=options.get("max_tokens"),
        ):
            if isinstance(ev, dict) and ev.get("type") in ("delta", "message_end"):
                yield ev
        return
    stream = await adapter.chat(
        messages,
        stream=True,
        max_tokens=options.get("max_tokens"),
        json_mode=bool(options.get("json_mode")),
        temperature=options.get("temperature"),
    )
    content_parts: list[str] = []
    if hasattr(stream, "__aiter__"):
        async for chunk in stream:
            text = str(chunk or "")
            if text:
                content_parts.append(text)
                yield {"type": "delta", "text": text}
    else:
        text = str(stream or "")
        if text:
            content_parts.append(text)
            yield {"type": "delta", "text": text}
    yield {"type": "message_end", "content": "".join(content_parts), "tool_calls": []}


async def _iter_model_events(
    messages: list[dict], options: dict[str, Any]
) -> AsyncIterator[dict[str, Any]]:
    if _stream_override is not None:
        async for ev in _stream_override(messages, options):
            yield ev
        return
    async for ev in _default_stream(messages, options):
        yield ev


async def handle_inference_request(
    send_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]],
    message: dict[str, Any],
    *,
    authorized: bool = True,
) -> None:
    """处理单条云端推理请求；仅接受白名单生成参数，拒绝旧 HTTP 隧道帧。"""
    request_id = str(message.get("request_id") or "")
    if not request_id:
        logger.warning("收到缺少 request_id 的消息: %s", message.get("type"))
        return
    msg_type = str(message.get("type") or "")
    if msg_type != "infer_request":
        logger.warning("桌面仅接受专用推理协议，拒绝帧类型: %s", msg_type)
        await send_fn(
            {
                "type": "infer_error",
                "request_id": request_id,
                "code": "UNSUPPORTED_FRAME",
                "message": "桌面节点仅接受专用推理协议，禁止 HTTP 业务/系统/代码执行请求",
            }
        )
        return

    if not authorized:
        await send_fn(
            {
                "type": "infer_error",
                "request_id": request_id,
                "code": "INFERENCE_NOT_AUTHORIZED",
                "message": "本设备尚未获得推理授权或节点协议未协商",
            }
        )
        return

    payload = message.get("payload")
    ok, detail = validate_inference_payload(payload)
    if not ok:
        await send_fn(
            {
                "type": "infer_error",
                "request_id": request_id,
                "code": "INVALID_INFERENCE_PAYLOAD",
                "message": detail,
            }
        )
        return
    assert isinstance(payload, dict)
    messages = payload["messages"]
    options = {
        "temperature": payload.get("temperature"),
        "max_tokens": payload.get("max_tokens"),
        "json_mode": bool(payload.get("json_mode")),
        "tools": payload.get("tools"),
        "tool_choice": payload.get("tool_choice"),
        "scene": payload.get("scene") or "chat",
    }
    prompt_estimate = estimate_prompt_tokens(messages)
    content_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    saw_end = False
    await send_fn({"type": "infer_start", "request_id": request_id})

    def _usage() -> dict[str, int]:
        completion_source = "".join(content_parts)
        if tool_calls:
            import json

            completion_source += json.dumps(tool_calls, ensure_ascii=False)
        return {
            "prompt_tokens": int(prompt_estimate),
            "completion_tokens": int(estimate_tokens(completion_source)),
        }

    try:
        async for ev in _iter_model_events(messages, options):
            if not isinstance(ev, dict):
                continue
            etype = ev.get("type")
            if etype == "delta":
                text = str(ev.get("text") or "")
                if text:
                    content_parts.append(text)
                    await send_fn(
                        {"type": "infer_delta", "request_id": request_id, "text": text}
                    )
            elif etype == "message_end":
                saw_end = True
                final_content = ev.get("content")
                if isinstance(final_content, str) and final_content and not content_parts:
                    content_parts.append(final_content)
                    await send_fn(
                        {"type": "infer_delta", "request_id": request_id, "text": final_content}
                    )
                if isinstance(ev.get("tool_calls"), list):
                    tool_calls = [tc for tc in ev["tool_calls"] if isinstance(tc, dict)]
        if not saw_end or (not "".join(content_parts).strip() and not tool_calls):
            await send_fn(
                {
                    "type": "infer_error",
                    "request_id": request_id,
                    "code": "INCOMPLETE_STREAM",
                    "message": "本地模型流意外结束或输出为空",
                    "detail": "INCOMPLETE_STREAM",
                }
            )
            return
        await send_fn(
            {
                "type": "infer_end",
                "request_id": request_id,
                "status": "ok",
                "content": "".join(content_parts),
                "tool_calls": tool_calls,
                "usage": _usage(),
                "usage_estimated": True,
            }
        )
    except asyncio.CancelledError:
        await send_fn(
            {
                "type": "infer_end",
                "request_id": request_id,
                "status": "cancelled",
                "content": "".join(content_parts),
                "tool_calls": tool_calls,
                "usage": _usage(),
                "usage_estimated": True,
            }
        )
        raise
    except Exception as exc:  # noqa: BLE001
        code = _error_code_from_exception(exc)
        logger.warning("本地推理失败: id=%s code=%s err=%s", request_id, code, type(exc).__name__)
        # 对外只返回受控错误类别，避免泄露本机配置/密钥
        await send_fn(
            {
                "type": "infer_error",
                "request_id": request_id,
                "code": code,
                "message": str(exc)[:300] if code == "LLM_NOT_CONFIGURED" else "本地模型推理失败",
                "detail": code,
            }
        )


async def handle_relay_request(
    send_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]],
    message: dict[str, Any],
) -> None:
    """兼容旧调用名：不再执行任何 HTTP 代理，统一拒绝为仅支持专用推理协议。"""
    await handle_inference_request(send_fn, message, authorized=False)
