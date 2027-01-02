"""云端思维导图 AI 服务：生成、伴学 Agent、节点详情与问答（ModelCaller 用量）。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, AsyncIterator, Mapping, Optional

from sqlalchemy import text

from learnflow_core.generation import extract_json
from learnflow_core.mindmap import (
    MINDMAP_AGENT_TOOLS,
    apply_mindmap_agent_op,
    create_default_tree,
    find_node,
    format_tree_outline_for_agent,
    get_node_path,
    normalize_node,
)
from learnflow_core.prompt import render_prompt

from server.assistant_context import discipline_for_course, format_profile_for_prompt
from server.course_store import detect_course_discipline, fetch_course, fetch_documents
from server.mindmap_store import (
    CONFIRM_TIMEOUT_SECONDS,
    SKIPPED_DELETE_RESULT,
    create_mindmap_tool_call,
    expire_mindmap_tool_call,
    fetch_mindmap,
    fetch_mindmap_tool_call,
    update_node_detail,
)
from server.model_client import ModelCaller, ModelError
from server.sync_model_tasks import finish_sync_model_task, start_sync_model_task

logger = logging.getLogger("server.mindmap_service")

_COURSE_MATERIAL_MAX_CHARS = 16_000
_CHAPTER_SUMMARY_MAX = 300
_KP_SUMMARY_MAX = 120


def _assemble_course_material(
    outline: list[dict[str, Any]],
    chapters: list[dict[str, str]],
    kps_by_chapter: dict[int, list[dict[str, str]]],
    include_details: bool,
) -> str:
    lines: list[str] = ["【课程大纲】"]
    for item in outline:
        idx = item.get("index")
        title = str(item.get("title") or "").strip()
        lines.append(f"第{idx}章 {title}" if idx is not None else title)
        for p in item.get("points") or []:
            p = str(p).strip()
            if p:
                lines.append(f"  - {p}")
    if include_details:
        summary_lines: list[str] = []
        for ch in chapters:
            if not ch.get("done"):
                continue
            summary = (ch.get("summary") or "").strip()
            if summary:
                summary_lines.append(
                    f"第{ch['index']}章 {ch['title']}：{summary[:_CHAPTER_SUMMARY_MAX]}"
                )
        if summary_lines:
            lines.append("")
            lines.append("【各章内容摘要】")
            lines.extend(summary_lines)
        kp_lines: list[str] = []
        for idx in sorted(kps_by_chapter):
            items = kps_by_chapter[idx]
            if not items:
                continue
            kp_lines.append(f"第{idx}章知识点：")
            for kp in items:
                line = f"  • {kp['title']}"
                if kp.get("summary"):
                    line += f" —— {kp['summary'][:_KP_SUMMARY_MAX]}"
                kp_lines.append(line)
        if kp_lines:
            lines.append("")
            lines.append("【核心知识点】")
            lines.extend(kp_lines)
    material = "\n".join(lines)
    if len(material) > _COURSE_MATERIAL_MAX_CHARS:
        material = material[:_COURSE_MATERIAL_MAX_CHARS] + "\n…（材料过长已截断）"
    return material


def _flatten_tool_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flattened: list[dict[str, Any]] = []
    tool_summaries: list[str] = []
    for msg in history:
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            calls = [
                f"{tc.get('function', {}).get('name', '')}({tc.get('function', {}).get('arguments', '')})"
                for tc in (msg.get("tool_calls") or [])
            ]
            content = str(msg.get("content") or "").strip()
            tool_summaries.append(f"{content}\n[已调用工具：{'; '.join(calls)}]".strip())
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


async def generate_mindmap_tree(
    workspace: Any,
    db: Any,
    *,
    prompt: str,
    depth: int,
    import_content: str,
    discipline: str = "general",
    content_max_chars: int = 4000,
) -> dict[str, Any]:
    profile_snippet = await format_profile_for_prompt(db, scope=discipline or None)
    system_prompt = render_prompt("mindmap_gen", LEARNER_PROFILE=profile_snippet)
    user_content = f"请围绕以下主题与材料，构建层级深度为 {depth} 层的思维导图：\n\n【核心主题】\n{prompt.strip()}"
    if import_content.strip():
        user_content += (
            f"\n\n【参考材料与长文背景】\n{import_content.strip()[:content_max_chars]}"
        )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    config = await _load_config(workspace, "generation")
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="mindmap_generate",
        operation="mindmap_generate",
        request_json={"prompt": prompt.strip()[:200], "depth": int(depth)},
    )
    caller = ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=task_id,
        step_id=step_id,
        config=config,
        operation="mindmap_generate",
        round=1,
    )
    try:
        raw = await caller.call(messages, json_mode=True, temperature=None)
    except asyncio.CancelledError:
        await finish_sync_model_task(workspace, task_id, step_id, error="导图生成请求已取消")
        raise
    except ModelError as exc:
        await finish_sync_model_task(workspace, task_id, step_id, error=exc.message)
        raise
    except Exception:  # noqa: BLE001
        await finish_sync_model_task(workspace, task_id, step_id, error="导图生成模型调用失败")
        raise
    try:
        parsed = extract_json(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mindmap LLM 输出无法解析为 JSON（%s），使用默认树", exc)
        parsed = None
    title = prompt.strip()[:50]
    if isinstance(parsed, dict):
        if parsed.get("title"):
            title = str(parsed["title"]).strip()
        root_data = parsed.get("root") if isinstance(parsed.get("root"), dict) else parsed
        try:
            root = normalize_node(root_data, title)
        except ValueError:
            root = create_default_tree(title)
    else:
        root = create_default_tree(title)
    await finish_sync_model_task(workspace, task_id, step_id)
    return {"title": title, "root": root}


async def _load_config(workspace: Any, scene: str) -> Any:
    from server.tenant_config import load_llm_runtime_config

    return await load_llm_runtime_config(workspace, scene=scene)


async def generate_mindmap_from_course(
    workspace: Any,
    db: Any,
    *,
    course_id: str,
    depth: int,
    include_details: bool = True,
) -> dict[str, Any]:
    course = await fetch_course(db, course_id)
    if course is None:
        raise LookupError("课程不存在")
    try:
        parsed_outline = json.loads(course.get("outline") or "[]")
        outline = [o for o in parsed_outline if isinstance(o, dict)] if isinstance(parsed_outline, list) else []
    except Exception:  # noqa: BLE001
        outline = []
    docs = await fetch_documents(db, course_id)
    chapters = [
        {
            "index": int(d.get("chapter_index") or 0),
            "title": str(d.get("title") or ""),
            "summary": str(d.get("summary") or ""),
            "done": str(d.get("status") or "") == "done",
        }
        for d in docs
    ]
    done_docs = [d for d in docs if str(d.get("status") or "") == "done"]
    kps_by_chapter: dict[int, list[dict[str, str]]] = {}
    if include_details and done_docs:
        doc_idx = {str(d["id"]): int(d.get("chapter_index") or 0) for d in done_docs}
        params = {f"d{i}": str(d["id"]) for i, d in enumerate(done_docs)}
        ph = ",".join(f":d{i}" for i in range(len(done_docs)))
        kp_rows = (
            await db.execute(
                text(
                    f"SELECT document_id, title, summary FROM knowledge_points "
                    f"WHERE document_id IN ({ph}) ORDER BY created_at ASC, id ASC"
                ),
                params,
            )
        ).mappings().all()
        for kp in kp_rows:
            kps_by_chapter.setdefault(doc_idx.get(str(kp["document_id"]), 0), []).append(
                {"title": str(kp.get("title") or ""), "summary": str(kp.get("summary") or "")}
            )
    material = _assemble_course_material(outline, chapters, kps_by_chapter, include_details)
    clean_mat = material.strip()
    if not clean_mat or clean_mat == "【课程大纲】":
        raise ValueError("课程大纲为空且无可用的章节内容，暂无法生成思维导图")
    prompt = str(course.get("title") or "") + (
        f"（{str(course.get('topic') or '')[:80]}）" if str(course.get("topic") or "").strip() else ""
    )
    discipline = detect_course_discipline(
        str(course.get("topic") or ""), str(course.get("title") or "")
    )
    res = await generate_mindmap_tree(
        workspace,
        db,
        prompt=prompt,
        depth=depth,
        import_content=material,
        discipline=discipline,
        content_max_chars=_COURSE_MATERIAL_MAX_CHARS,
    )
    res["course"] = dict(course)
    return res


async def _wait_mindmap_tool_call(
    workspace: Any, call_id: str, timeout_seconds: float
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + float(timeout_seconds)
    while True:
        try:
            async with workspace.session() as db:
                row = await fetch_mindmap_tool_call(db, call_id)
        except Exception as exc:  # noqa: BLE001
            return {
                "name": "delete_nodes",
                "success": False,
                "detail": f"账号会话已失效：{exc}",
            }
        if row is None:
            return {"name": "delete_nodes", "success": False, "detail": "待确认记录不存在"}
        status = str(row.get("status") or "")
        if status in ("denied", "expired", "cancelled"):
            return dict(SKIPPED_DELETE_RESULT)
        if status in ("executed", "failed"):
            try:
                result = json.loads(row.get("result_json") or "{}")
            except Exception:  # noqa: BLE001
                result = {}
            if not isinstance(result, dict):
                result = {}
            result.setdefault("name", "delete_nodes")
            result.setdefault("success", status == "executed")
            return result
        if loop.time() >= deadline:
            try:
                async with workspace.session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    await expire_mindmap_tool_call(db, call_id)
                    await db.commit()
            except Exception:  # noqa: BLE001
                pass
            return dict(SKIPPED_DELETE_RESULT)
        await asyncio.sleep(0.1)


async def _mindmap_profile_snippet(
    workspace: Any, mindmap_row: Mapping[str, Any]
) -> str:
    discipline = "general"
    course_id = str(mindmap_row.get("course_id") or "").strip()
    if course_id:
        try:
            async with workspace.session() as db:
                course = await fetch_course(db, course_id)
                discipline = discipline_for_course(course)
                return await format_profile_for_prompt(db, scope=discipline)
        except Exception:  # noqa: BLE001
            pass
    try:
        async with workspace.session() as db:
            return await format_profile_for_prompt(db, scope=discipline)
    except Exception:  # noqa: BLE001
        return ""


async def stream_mindmap_agent(
    workspace: Any,
    config: Any,
    mindmap_row: Mapping[str, Any],
    *,
    user_message: str,
    selected_node_id: Optional[str],
    history: list[dict[str, Any]] | None,
    turn_id: str,
) -> AsyncIterator[dict[str, Any]]:
    mindmap_id = str(mindmap_row["id"])
    title = str(mindmap_row.get("title") or "思维导图")
    root = json.loads(mindmap_row.get("root") or "{}") if isinstance(mindmap_row.get("root"), str) else (mindmap_row.get("root") or {})
    if not isinstance(root, dict):
        root = {}
    current_version = int(mindmap_row.get("version") or 1)
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="mindmap_agent",
        operation="mindmap_agent",
        request_json={"mindmap_id": mindmap_id, "message_len": len(user_message)},
    )
    error_text: Optional[str] = None
    try:
        profile_snippet = await _mindmap_profile_snippet(workspace, mindmap_row)
        outline = format_tree_outline_for_agent(root)
        focus_hint = ""
        if selected_node_id:
            target = find_node(root, selected_node_id)
            if target:
                focus_hint = (
                    f"\n当前用户在画布上选中的焦点节点为：[{selected_node_id}] {target.get('title')}"
                )
        system_prompt = render_prompt(
            "mindmap_agent",
            MAP_TITLE=title,
            OUTLINE=outline,
            FOCUS_HINT=focus_hint,
            LEARNER_PROFILE=profile_snippet,
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        if history:
            budget = 8000
            picked: list[dict[str, str]] = []
            for h in reversed(history):
                if len(picked) >= 20 or budget <= 0:
                    break
                role = h.get("role")
                content = h.get("content")
                if role not in ("user", "assistant") or not content:
                    continue
                text_value = str(content).strip()
                if not text_value:
                    continue
                if len(text_value) > budget:
                    text_value = text_value[:budget]
                budget -= len(text_value)
                picked.append({"role": str(role), "content": text_value})
            picked.reverse()
            messages.extend(picked)
        messages.append({"role": "user", "content": user_message})

        tree_changed = False
        for step in range(3):
            caller = ModelCaller(
                user_id=workspace.workspace_id,
                session_gen=workspace.session_gen,
                task_id=task_id,
                step_id=step_id,
                config=config,
                operation="mindmap_agent",
                round=step + 1,
            )
            step_content = ""
            step_tool_calls: list[dict[str, Any]] = []
            try:
                async for ev in caller.stream_chat(messages, tools=MINDMAP_AGENT_TOOLS):
                    if ev.get("type") == "delta":
                        yield ev
                    elif ev.get("type") == "message_end":
                        step_content = str(ev.get("content") or "")
                        step_tool_calls = list(ev.get("tool_calls") or [])
            except ModelError as exc:
                error_text = exc.message
                yield {"type": "error", "detail": exc.message}
                return
            except Exception:  # noqa: BLE001
                logger.exception("导图 Agent 模型流异常")
                error_text = "导图 Agent 服务暂时不可用"
                yield {"type": "error", "detail": "服务异常，请稍后重试"}
                return
            if not step_tool_calls:
                yield {
                    "type": "done",
                    "tree": root if tree_changed else None,
                    "version": current_version,
                }
                return
            messages.append(
                {
                    "role": "assistant",
                    "content": step_content,
                    "tool_calls": step_tool_calls,
                }
            )
            for tc in step_tool_calls:
                fn_info = tc.get("function") if isinstance(tc, dict) else {}
                fname = str((fn_info or {}).get("name") or "")
                raw_args = (fn_info or {}).get("arguments")
                try:
                    fargs = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    if not isinstance(fargs, dict):
                        fargs = {}
                except Exception:  # noqa: BLE001
                    fargs = {}
                tc_id = str((tc or {}).get("id") or "")
                if fname in ("delete_nodes", "add_nodes", "update_node", "expand_branch"):
                    if fname == "delete_nodes":
                        node_ids = fargs.get("node_ids") if isinstance(fargs.get("node_ids"), list) else []
                        titles = [str((find_node(root, str(nid)) or {}).get("title", nid)) for nid in node_ids[:6]]
                        summary = f"将删除 {len(node_ids)} 个节点及其子分支：" + "、".join(titles)
                    else:
                        label = {"add_nodes": "新增节点", "update_node": "修改节点", "expand_branch": "扩展分支"}[fname]
                        summary = label + "：" + json.dumps(fargs, ensure_ascii=False)[:600]
                    stored_args = {**fargs, "_selected": selected_node_id}
                    try:
                        async with workspace.session() as db:
                            pending = await create_mindmap_tool_call(
                                db,
                                mindmap_id=mindmap_id,
                                turn_id=turn_id,
                                session_gen=workspace.session_gen,
                                tool_name=fname,
                                args=stored_args,
                                summary=summary,
                                target_version=current_version,
                                timeout_seconds=CONFIRM_TIMEOUT_SECONDS,
                            )
                            await db.commit()
                    except Exception:  # noqa: BLE001
                        logger.exception("创建导图待确认记录失败")
                        outcome = {
                            "name": fname,
                            "success": False,
                            "detail": "导图确认请求创建失败，请稍后重试",
                        }
                        yield {"type": "tool_call", "name": fname, "args": fargs}
                        yield {"type": "tool_result", **outcome}
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "content": json.dumps(outcome, ensure_ascii=False),
                            }
                        )
                        continue
                    yield {
                        "type": "tool_call",
                        "name": fname,
                        "args": fargs,
                        "needs_confirm": True,
                        "confirm_seq": int(pending["confirm_seq"]),
                        "summary": summary,
                    }
                    result = await _wait_mindmap_tool_call(
                        workspace, str(pending["id"]), CONFIRM_TIMEOUT_SECONDS
                    )
                    if str(result.get("detail") or "").startswith("账号会话已失效"):
                        error_text = str(result.get("detail") or "账号会话已失效")
                        yield {"type": "error", "detail": error_text}
                        return
                    yield {"type": "tool_result", **result}
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                    if result.get("success"):
                        try:
                            async with workspace.session() as db:
                                fresh = await fetch_mindmap(db, mindmap_id)
                        except Exception:  # noqa: BLE001
                            fresh = None
                        if fresh is not None:
                            new_root = json.loads(fresh.get("root") or "{}")
                            if isinstance(new_root, dict):
                                root = new_root
                            current_version = int(fresh.get("version") or current_version)
                            tree_changed = True
                            yield {
                                "type": "tree_update",
                                "tree": root,
                                "version": current_version,
                            }
                    continue

                outcome = {"name": fname, "success": False, "detail": f"未注册的工具：{fname}"}
                yield {"type": "tool_result", **outcome}
                messages.append({"role": "tool", "tool_call_id": tc_id, "content": json.dumps(outcome, ensure_ascii=False)})

        # 步数耗尽后强制收束最终说明
        caller = ModelCaller(
            user_id=workspace.workspace_id,
            session_gen=workspace.session_gen,
            task_id=task_id,
            step_id=step_id,
            config=config,
            operation="mindmap_agent",
            round=4,
        )
        yielded_any = False
        try:
            async for ev in caller.stream_chat(
                messages, tools=MINDMAP_AGENT_TOOLS, tool_choice="none"
            ):
                if ev.get("type") == "delta" and ev.get("text"):
                    yielded_any = True
                    yield ev
        except ModelError as exc:
            error_text = exc.message
            yield {"type": "error", "detail": exc.message}
            return
        except Exception:  # noqa: BLE001
            logger.warning("导图 Agent 收束流异常", exc_info=True)
            if yielded_any:
                error_text = "导图 Agent 响应中断"
                yield {"type": "error", "detail": "响应中断，请稍后重试"}
                return
        if not yielded_any:
            try:
                async for ev in caller.stream_chat(_flatten_tool_history(messages)):
                    if ev.get("type") == "delta" and ev.get("text"):
                        yield ev
            except ModelError as exc:
                error_text = exc.message
                yield {"type": "error", "detail": exc.message}
                return
            except Exception:  # noqa: BLE001
                logger.exception("导图 Agent 折叠历史流异常")
                error_text = "导图 Agent 服务暂时不可用"
                yield {"type": "error", "detail": "服务异常，请稍后重试"}
                return
        yield {
            "type": "done",
            "tree": root if tree_changed else None,
            "version": current_version,
        }
    except asyncio.CancelledError:
        error_text = "导图 Agent 请求已取消"
        raise
    finally:
        await finish_sync_model_task(workspace, task_id, step_id, error=error_text)


async def stream_node_detail(
    workspace: Any,
    config: Any,
    mindmap_row: Mapping[str, Any],
    *,
    node_id: str,
    instruction: str,
) -> AsyncIterator[dict[str, Any]]:
    mindmap_id = str(mindmap_row["id"])
    root = json.loads(mindmap_row.get("root") or "{}") if isinstance(mindmap_row.get("root"), str) else (mindmap_row.get("root") or {})
    node = find_node(root if isinstance(root, dict) else {}, node_id)
    if not node:
        yield {"type": "error", "detail": "节点不存在"}
        return
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="mindmap_node_detail",
        operation="mindmap_node_detail",
        request_json={"mindmap_id": mindmap_id, "node_id": node_id},
    )
    error_text: Optional[str] = None
    finished = False
    try:
        path = get_node_path(root, node_id) or [str(node.get("title") or "")]
        path_str = " > ".join(path)
        profile_snippet = await _mindmap_profile_snippet(workspace, mindmap_row)
        instruction_line = f"- 特别要求：{instruction.strip()}" if instruction.strip() else ""
        prompt = render_prompt(
            "mindmap_node_detail",
            NODE_TITLE=str(node.get("title") or ""),
            NODE_PATH=path_str,
            NODE_SUMMARY=str(node.get("summary") or "（暂无）"),
            EXTRA_INSTRUCTION=instruction_line,
            LEARNER_PROFILE=profile_snippet,
        )
        messages = [
            {"role": "system", "content": "你是一个善于深入剖析概念本质的高级伴学导师。"},
            {"role": "user", "content": prompt},
        ]
        caller = ModelCaller(
            user_id=workspace.workspace_id,
            session_gen=workspace.session_gen,
            task_id=task_id,
            step_id=step_id,
            config=config,
            operation="mindmap_node_detail",
            round=1,
        )
        full_parts: list[str] = []
        try:
            async for ev in caller.stream_chat(messages):
                if ev.get("type") == "delta" and ev.get("text"):
                    text_chunk = str(ev["text"])
                    full_parts.append(text_chunk)
                    yield {"type": "delta", "text": text_chunk}
        except ModelError as exc:
            error_text = exc.message
            yield {"type": "error", "detail": exc.message}
            return
        except Exception:  # noqa: BLE001
            logger.exception("节点详情模型流异常")
            error_text = "节点详情生成失败"
            yield {"type": "error", "detail": "节点详情生成失败，请稍后重试"}
            return
        full_text = "".join(full_parts).strip()
        write_res = await update_node_detail(workspace, mindmap_id, node_id, full_text)
        finished = True
        yield {
            "type": "done",
            "detail": full_text,
            "node_id": node_id,
            "persisted": bool(write_res.get("persisted")),
            "version": write_res.get("version"),
        }
    except asyncio.CancelledError:
        error_text = "节点详情请求已取消"
        raise
    finally:
        if not finished and error_text is None:
            error_text = "节点详情请求已中断"
        await finish_sync_model_task(workspace, task_id, step_id, error=error_text)


async def stream_node_qa(
    workspace: Any,
    config: Any,
    mindmap_row: Mapping[str, Any],
    *,
    node_id: str,
    question: str,
    history: list[dict[str, Any]] | None,
) -> AsyncIterator[dict[str, Any]]:
    mindmap_id = str(mindmap_row["id"])
    root = json.loads(mindmap_row.get("root") or "{}") if isinstance(mindmap_row.get("root"), str) else (mindmap_row.get("root") or {})
    node = find_node(root if isinstance(root, dict) else {}, node_id)
    if not node:
        yield {"type": "error", "detail": "节点不存在"}
        return
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="mindmap_node_qa",
        operation="mindmap_node_qa",
        request_json={"mindmap_id": mindmap_id, "node_id": node_id},
    )
    error_text: Optional[str] = None
    finished = False
    try:
        path = get_node_path(root, node_id) or [str(node.get("title") or "")]
        path_str = " > ".join(path)
        profile_snippet = await _mindmap_profile_snippet(workspace, mindmap_row)
        system_prompt = render_prompt(
            "mindmap_node_qa",
            MAP_TITLE=str(mindmap_row.get("title") or "思维导图"),
            NODE_TITLE=str(node.get("title") or ""),
            NODE_PATH=path_str,
            NODE_SUMMARY=str(node.get("summary") or "（无）"),
            NODE_DETAIL=str(node.get("detail") or "（暂无详细解析）"),
            LEARNER_PROFILE=profile_snippet,
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for h in (history or [])[-8:]:
            if not isinstance(h, dict):
                continue
            role = h.get("role")
            content = h.get("content")
            if role in ("user", "assistant") and content:
                messages.append({"role": str(role), "content": str(content)[:4000]})
        messages.append({"role": "user", "content": question.strip()})
        caller = ModelCaller(
            user_id=workspace.workspace_id,
            session_gen=workspace.session_gen,
            task_id=task_id,
            step_id=step_id,
            config=config,
            operation="mindmap_node_qa",
            round=1,
        )
        try:
            async for ev in caller.stream_chat(messages):
                if ev.get("type") == "delta" and ev.get("text"):
                    yield {"type": "delta", "text": str(ev["text"])}
        except ModelError as exc:
            error_text = exc.message
            yield {"type": "error", "detail": exc.message}
            return
        except Exception:  # noqa: BLE001
            logger.exception("节点问答模型流异常")
            error_text = "节点问答失败"
            yield {"type": "error", "detail": "节点问答失败，请稍后重试"}
            return
        finished = True
        yield {"type": "done"}
    except asyncio.CancelledError:
        error_text = "节点问答请求已取消"
        raise
    finally:
        if not finished and error_text is None:
            error_text = "节点问答请求已中断"
        await finish_sync_model_task(workspace, task_id, step_id, error=error_text)


__all__ = [
    "generate_mindmap_from_course",
    "generate_mindmap_tree",
    "stream_mindmap_agent",
    "stream_node_detail",
    "stream_node_qa",
]
