"""云端 AI 助教流式 Agent 循环：ModelCaller 用量、原生工具调用与待确认写工具。"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator

from sqlalchemy import text

from learnflow_core.assistant_tools import (
    CLOUD_DESTRUCTIVE_TOOLS,
    CLOUD_SENSITIVE_TOOLS,
    CLOUD_TOOL_LABELS,
    CLOUD_TOOL_NAMES,
    summarize_cloud_tool_args,
)
from learnflow_core.workspace import WorkspaceError

from server.assistant_store import (
    SKIPPED_TOOL_RESULT,
    create_tool_call,
    expire_tool_call,
    fetch_tool_call,
)
from server.assistant_tools import execute_cloud_read_tool, prepare_cloud_tool
from server.model_client import ModelCaller, ModelError

logger = logging.getLogger("server.assistant_agent")

CLOUD_MAX_TOOL_STEPS = 6
CONFIRM_TIMEOUT_SECONDS = 180


def _extract_refs(result: Any) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    if not isinstance(result, dict):
        return refs
    hits = result.get("hits")
    if isinstance(hits, list):
        for hit in hits:
            if isinstance(hit, dict):
                for r in hit.get("references") or []:
                    if isinstance(r, dict):
                        refs.append(r)
    own = result.get("references")
    if isinstance(own, list):
        for r in own:
            if isinstance(r, dict):
                refs.append(r)
    return refs


async def _wait_for_tool_call(
    workspace: Any,
    call_id: str,
    timeout_seconds: float,
) -> tuple[dict[str, Any], list[str]]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + float(timeout_seconds)
    while True:
        try:
            async with workspace.session() as db:
                row = await fetch_tool_call(db, call_id)
        except WorkspaceError as exc:
            return {"error": f"账号会话已失效：{exc}"}, []
        except Exception:  # noqa: BLE001
            logger.warning("查询待确认工具状态失败：%s", call_id, exc_info=True)
            await asyncio.sleep(0.1)
            continue
        if row is None:
            return {"error": "待确认的工具执行请求不存在"}, []
        status = str(row.get("status") or "")
        if status in ("denied", "expired", "cancelled"):
            return dict(SKIPPED_TOOL_RESULT), []
        if status in ("executed", "failed"):
            try:
                result = json.loads(row.get("result_json") or "{}")
            except Exception:  # noqa: BLE001
                result = {}
            if not isinstance(result, dict):
                result = {"result": result}
            if status == "failed" and "error" not in result:
                result = {"error": str(row.get("error") or "工具执行失败")}
            try:
                inv = json.loads(row.get("invalidate_json") or "[]")
            except Exception:  # noqa: BLE001
                inv = []
            return result, inv if isinstance(inv, list) else []
        if loop.time() >= deadline:
            try:
                async with workspace.session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    await expire_tool_call(db, call_id)
                    await db.commit()
            except Exception:  # noqa: BLE001
                logger.debug("标记工具确认超时失败：%s", call_id, exc_info=True)
            return dict(SKIPPED_TOOL_RESULT), []
        await asyncio.sleep(0.1)


async def stream_cloud_assistant_reply(
    workspace: Any,
    config: Any,
    conv_id: str,
    context_type: str,
    prepared: tuple[list[dict[str, Any]], list[dict[str, Any]]],
    user_message_id: str,
    exclude_doc: str,
    guardrail_mode: str,
) -> AsyncIterator[dict[str, Any]]:
    messages, tools = prepared
    history = list(messages)

    for step in range(CLOUD_MAX_TOOL_STEPS):
        caller = ModelCaller(
            user_id=workspace.workspace_id,
            session_gen=workspace.session_gen,
            task_id=conv_id,
            step_id=user_message_id,
            config=config,
            chapter_index=0,
            operation="assistant_chat",
            round=step + 1,
        )
        step_content = ""
        step_tool_calls: list[dict[str, Any]] = []
        try:
            async for ev in caller.stream_chat(history, tools=tools):
                if ev.get("type") == "delta":
                    yield ev
                elif ev.get("type") == "message_end":
                    step_content = str(ev.get("content") or "")
                    step_tool_calls = list(ev.get("tool_calls") or [])
        except ModelError as exc:
            yield {"type": "error", "detail": exc.message}
            return
        except Exception:  # noqa: BLE001
            logger.exception("云端助教模型流式调用异常")
            yield {"type": "error", "detail": "助教服务暂时不可用，请稍后再试"}
            return

        if not step_tool_calls:
            yield {"type": "done"}
            return

        history.append(
            {
                "role": "assistant",
                "content": step_content,
                "tool_calls": step_tool_calls,
            }
        )
        for tc in step_tool_calls:
            fn_info = tc.get("function") if isinstance(tc, dict) else {}
            fn_name = str((fn_info or {}).get("name") or "")
            raw_args = (fn_info or {}).get("arguments")
            try:
                args = (
                    json.loads(raw_args)
                    if isinstance(raw_args, str)
                    else (raw_args or {})
                )
                if not isinstance(args, dict):
                    args = {}
            except Exception:  # noqa: BLE001
                args = {}
            tc_id = str((tc or {}).get("id") or "")

            if fn_name not in CLOUD_TOOL_NAMES:
                yield {
                    "type": "tool_call",
                    "name": fn_name,
                    "label": CLOUD_TOOL_LABELS.get(fn_name, fn_name),
                    "args": args,
                }
                result = {"error": f"云端 AI 助教不支持该工具：{fn_name}"}
                yield {"type": "tool_result", "name": fn_name, "result": result}
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
                continue

            if fn_name in CLOUD_SENSITIVE_TOOLS:
                prep = await prepare_cloud_tool(workspace, fn_name, args)
                if prep.get("error"):
                    yield {
                        "type": "tool_call",
                        "name": fn_name,
                        "label": CLOUD_TOOL_LABELS.get(fn_name, fn_name),
                        "args": args,
                    }
                    result = {"error": str(prep["error"])}
                    yield {"type": "tool_result", "name": fn_name, "result": result}
                    history.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                    continue
                try:
                    async with workspace.session() as db:
                        pending = await create_tool_call(
                            db,
                            conversation_id=conv_id,
                            turn_id=user_message_id,
                            session_gen=workspace.session_gen,
                            tool_name=fn_name,
                            label=CLOUD_TOOL_LABELS.get(fn_name, fn_name),
                            summary=summarize_cloud_tool_args(args),
                            destructive=fn_name in CLOUD_DESTRUCTIVE_TOOLS,
                            args=args,
                            target_resource_type=str(prep.get("resource_type") or ""),
                            target_resource_id=str(prep.get("resource_id") or ""),
                            target_version=str(prep.get("version") or ""),
                            input_digest=str(prep.get("input_digest") or ""),
                            timeout_seconds=CONFIRM_TIMEOUT_SECONDS,
                        )
                        await db.commit()
                except WorkspaceError as exc:
                    yield {"type": "error", "detail": f"账号会话已失效：{exc}"}
                    return
                except Exception:  # noqa: BLE001
                    logger.exception("创建待确认工具记录失败：%s", fn_name)
                    result = {"error": "工具确认请求创建失败，请稍后重试"}
                    yield {
                        "type": "tool_call",
                        "name": fn_name,
                        "label": CLOUD_TOOL_LABELS.get(fn_name, fn_name),
                        "args": args,
                    }
                    yield {"type": "tool_result", "name": fn_name, "result": result}
                    history.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                    continue
                yield {
                    "type": "tool_call",
                    "name": fn_name,
                    "label": CLOUD_TOOL_LABELS.get(fn_name, fn_name),
                    "summary": summarize_cloud_tool_args(args),
                    "destructive": fn_name in CLOUD_DESTRUCTIVE_TOOLS,
                    "allow_remember": False,
                    "args": args,
                    "needs_confirm": True,
                    "confirm_seq": pending["confirm_seq"],
                }
                result, inv = await _wait_for_tool_call(
                    workspace, str(pending["id"]), CONFIRM_TIMEOUT_SECONDS
                )
                if str(result.get("error") or "").startswith("账号会话已失效"):
                    yield {"type": "error", "detail": str(result["error"])}
                    return
                refs = _extract_refs(result)
                if refs:
                    yield {"type": "reference", "references": refs}
                evt_payload: dict[str, Any] = {
                    "type": "tool_result",
                    "name": fn_name,
                    "result": result,
                }
                if inv and "error" not in result:
                    evt_payload["invalidate"] = inv
                yield evt_payload
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )
                continue

            # 读工具：免确认直接执行
            yield {
                "type": "tool_call",
                "name": fn_name,
                "label": CLOUD_TOOL_LABELS.get(fn_name, fn_name),
                "args": args,
            }
            result = await execute_cloud_read_tool(
                workspace,
                fn_name,
                args,
                {"exclude_document_id": exclude_doc, "guardrail": guardrail_mode},
            )
            refs = _extract_refs(result)
            if refs:
                yield {"type": "reference", "references": refs}
            plots = result.pop("plots", None) if isinstance(result, dict) else None
            if isinstance(plots, list):
                for p in plots:
                    if isinstance(p, dict) and isinstance(p.get("svg"), str) and p["svg"].strip():
                        yield {
                            "type": "plot",
                            "svg": p["svg"],
                            "expressions": str(p.get("expressions") or ""),
                        }
            yield {"type": "tool_result", "name": fn_name, "result": result}
            history.append(
                {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    # 工具步数耗尽后强制收束最终回答
    caller = ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=conv_id,
        step_id=user_message_id,
        config=config,
        chapter_index=0,
        operation="assistant_chat",
        round=CLOUD_MAX_TOOL_STEPS + 1,
    )
    try:
        async for ev in caller.stream_chat(history, tools=tools, tool_choice="none"):
            if ev.get("type") == "delta":
                yield ev
    except ModelError as exc:
        yield {"type": "error", "detail": exc.message}
        return
    except Exception:  # noqa: BLE001
        logger.exception("云端助教最终收束回答异常")
        yield {"type": "error", "detail": "助教服务暂时不可用，请稍后再试"}
        return
    yield {"type": "done"}


__all__ = [
    "CLOUD_MAX_TOOL_STEPS",
    "CONFIRM_TIMEOUT_SECONDS",
    "stream_cloud_assistant_reply",
]
