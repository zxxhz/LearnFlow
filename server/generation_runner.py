"""云端课程生成任务执行器、恢复与调度（批次 2 首轮）。

- 任务/步骤/attempt 用量/进度事件全部持久化到租户 learnflow.db；
- 模型调用期间不持有写事务，调用前落意图，调用后落实际或估算用量；
- staged 输出重启后直接补提交，残留 running 标 interrupted 并等待用户确认；
- 后台任务每次打开库/调用模型/提交前重新校验账号存在、启用与 session_gen。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from typing import Any, Mapping, Optional

from sqlalchemy import text

from learnflow_core.generation import (
    parse_chapter_output,
    parse_outline_payload,
)
from learnflow_core.imports import sha256_hex
from learnflow_core.prompt import render_prompt
from learnflow_core.workspace import WorkspaceError

from server.admin_db import admin_db, now_iso
from server.course_store import (
    fetch_course,
    fetch_document,
    fetch_documents,
    index_document,
)
from server.generation_store import (
    cleanup_orphan_generation_files,
    create_step,
    create_task,
    delete_staged_file,
    emit_event,
    fetch_attempts,
    fetch_latest_task_for_course,
    fetch_step,
    fetch_steps,
    fetch_task,
    new_id,
    publish_event,
    snapshot_for_task,
    staged_rel_path,
    step_out,
    task_out,
    write_staged_file,
)
from server.model_client import ModelCaller, ModelError
from server.tenant_config import (
    DEFAULT_PREFERENCES,
    ModelConfigError,
    load_llm_runtime_config,
)
from server.tenant_db import tenant_engine_pool
from server.workspace import ServerLearningWorkspace

logger = logging.getLogger("server.generation_runner")

INTERRUPTED_DETAIL = (
    "生成被中断（服务重启或进程退出），该章模型调用结果未知，可能已产生额外费用；"
    "请确认后重试"
)


class AccountInvalidError(RuntimeError):
    """账号已禁用/删除或会话代次失效，迟到任务必须停止。"""


class TaskAbortedError(RuntimeError):
    """任务已取消或资源已删除。"""


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
    except Exception:  # noqa: BLE001
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _task_session_gen(task: Mapping[str, Any], fallback: int) -> int:
    try:
        value = int(task.get("session_gen") or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else int(fallback)


def _account_valid(user_id: str, session_gen: int) -> bool:
    user = admin_db.get_api_user_by_id(user_id)
    if not user or not user.get("enabled") or user.get("deleting"):
        return False
    try:
        current_gen = int(user.get("session_gen") or 1)
    except (TypeError, ValueError):
        return False
    if session_gen > 0 and current_gen != int(session_gen):
        return False
    return True


def _require_account(user_id: str, session_gen: int) -> None:
    if not _account_valid(user_id, session_gen):
        raise AccountInvalidError("账号已禁用、删除或会话代次失效")


def _workspace(user_id: str, session_gen: int) -> ServerLearningWorkspace:
    return ServerLearningWorkspace(user_id, session_gen=int(session_gen))


def _validate_outline_payload(data: Any) -> tuple[str, list[dict[str, Any]]]:
    return parse_outline_payload(data)


# ----------------------------------------------------
# 大纲生成（同步模型调用，但意图与用量仍落租户库）
# ----------------------------------------------------
async def create_outline_task(
    workspace: ServerLearningWorkspace, request_json: dict[str, Any]
) -> tuple[str, str]:
    now = now_iso()
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        task_id = await create_task(
            db,
            kind="course_outline",
            course_id="",
            input_version=1,
            dedupe_key="",
            session_gen=workspace.session_gen,
            status="running",
            request_json=request_json,
            started_at=now,
        )
        step_id = await create_step(
            db,
            task_id=task_id,
            course_id="",
            document_id="",
            chapter_index=0,
            operation="outline",
            input_version=1,
            round=1,
            status="running",
        )
        await db.commit()
    return task_id, step_id


async def fail_outline_task(
    workspace: ServerLearningWorkspace,
    task_id: str,
    step_id: str,
    error: str,
) -> None:
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            now = now_iso()
            await db.execute(
                text(
                    "UPDATE task_steps SET status = 'failed', error = :error, "
                    "updated_at = :now WHERE id = :id"
                ),
                {"error": error, "now": now, "id": step_id},
            )
            await db.execute(
                text(
                    "UPDATE generation_tasks SET status = 'failed', error = :error, "
                    "updated_at = :now, finished_at = :now WHERE id = :id"
                ),
                {"error": error, "now": now, "id": task_id},
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("标记大纲任务失败时出错：%s", task_id, exc_info=True)


async def run_outline_call(
    workspace: ServerLearningWorkspace,
    task_id: str,
    step_id: str,
    req: Mapping[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    """执行大纲模型调用（每个上游请求写 attempt；异常向上抛由 API 映射）。"""
    config = await load_llm_runtime_config(workspace, scene=None)
    topic = str(req.get("topic") or "").strip()
    level = str(req.get("level") or "").strip()
    scope = str(req.get("scope") or "").strip()
    chapter_count = req.get("chapter_count")
    count_text = (
        f"{int(chapter_count)} 章左右"
        if chapter_count
        else "根据主题规模自定（一般 5-12 章）"
    )
    prompt = render_prompt(
        "outline",
        TOPIC=topic or "（未填写）",
        LEVEL=level or "（未填写）",
        LEARNER_PROFILE="（暂无学习画像）",
        SCOPE=scope or "（未填写）",
        CHAPTER_COUNT=count_text,
    )
    caller = ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=task_id,
        step_id=step_id,
        config=config,
        chapter_index=0,
        operation="outline",
        round=1,
    )
    title, chapters = await caller.call_json(
        [{"role": "user", "content": prompt}],
        _validate_outline_payload,
        max_retries=2,
        temperature=0.2,
    )
    return (title.strip() or topic), chapters


# ----------------------------------------------------
# 章节生成步骤执行
# ----------------------------------------------------
def _chapter_prompt(
    *,
    course: Mapping[str, Any],
    doc: Mapping[str, Any],
    prev_summaries: str,
    prefs: Mapping[str, Any],
    instruction: Optional[str] = None,
) -> str:
    outline = _parse_json(course.get("outline"), [])
    item = next(
        (
            o
            for o in outline
            if isinstance(o, dict)
            and int(o.get("index") or 0) == int(doc.get("chapter_index") or 0)
        ),
        None,
    )
    points = item.get("points", []) if isinstance(item, dict) else []
    points_text = (
        "\n".join(f"- {p}" for p in points if str(p).strip())
        if points
        else "（围绕章标题展开）"
    )
    length = int(prefs.get("chapter_length", DEFAULT_PREFERENCES["chapter_length"]) or 3000)
    prompt = render_prompt(
        "chapter_doc",
        INDEX=str(doc.get("chapter_index") or 0),
        COURSE_TITLE=str(course.get("title") or ""),
        COURSE_TOPIC=str(course.get("topic") or ""),
        CHAPTER_TITLE=str(doc.get("title") or ""),
        CHAPTER_POINTS=points_text,
        PREV_SUMMARIES=prev_summaries or "（这是第一章）",
        LEARNER_PROFILE="（暂无学习画像）",
        LENGTH=str(length),
    )
    if instruction:
        prompt += (
            f"\n\n## 本次重新生成的额外要求\n{instruction}\n"
            "请在保持上述输出格式的前提下满足该要求。"
        )
    return prompt


def _norm_heading_title(title: str) -> str:
    import re

    value = re.sub(r"^[\d一二三四五六七八九十]+(?:\.\d+)*[.、\s]+", "", str(title or "").strip())
    return re.sub(r"\s+", "", value).lower()


def _resolve_heading_section(
    heading: str, by_heading: dict[str, str]
) -> Optional[str]:
    """与桌面 pipeline 同口径：精确标题 → 去编号归一化 → 双向包含取最短命中。"""
    if not heading:
        return None
    if heading in by_heading:
        return by_heading[heading]
    target = _norm_heading_title(heading)
    if not target:
        return None
    for title, sec_id in by_heading.items():
        if _norm_heading_title(title) == target:
            return sec_id
    candidates = [
        (len(title), sec_id)
        for title, sec_id in by_heading.items()
        if target and (_norm_heading_title(title) and (
            target in _norm_heading_title(title)
            or _norm_heading_title(title) in target
        ))
    ]
    return min(candidates)[1] if candidates else None


async def _replace_knowledge_points(
    db: Any, document_id: str, meta_raw: Any, now: str
) -> None:
    """章节提交时按最新元数据替换该文档知识点（与桌面 run_chapter 同事务语义）。"""
    await db.execute(
        text("DELETE FROM knowledge_points WHERE document_id = :doc_id"),
        {"doc_id": document_id},
    )
    meta = _parse_json(meta_raw, {})
    kps = meta.get("knowledge_points") if isinstance(meta, dict) else None
    if not isinstance(kps, list) or not kps:
        return
    section_rows = list(
        (
            await db.execute(
                text(
                    "SELECT id, heading_path FROM sections "
                    "WHERE document_id = :doc_id ORDER BY order_index ASC"
                ),
                {"doc_id": document_id},
            )
        ).mappings().all()
    )
    by_heading: dict[str, str] = {}
    for row in section_rows:
        path = _parse_json(row.get("heading_path"), [])
        if isinstance(path, list) and path:
            by_heading.setdefault(str(path[-1]), str(row["id"]))
    for item in kps:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        summary = str(item.get("summary") or "").strip()
        heading = str(item.get("heading") or "").strip()
        sec_id = _resolve_heading_section(heading, by_heading) if heading else None
        await db.execute(
            text(
                "INSERT INTO knowledge_points "
                "(id, document_id, title, summary, section_ids, tags, created_at) "
                "VALUES (:id, :doc_id, :title, :summary, :section_ids, '[]', :created_at)"
            ),
            {
                "id": new_id(),
                "doc_id": document_id,
                "title": title,
                "summary": summary,
                "section_ids": json.dumps([sec_id] if sec_id else [], ensure_ascii=False),
                "created_at": now,
            },
        )


async def _mark_step_failed(
    user_id: str,
    session_gen: int,
    task_id: str,
    step_id: str,
    error: str,
) -> None:
    try:
        _require_account(user_id, session_gen)
    except AccountInvalidError:
        return
    workspace = _workspace(user_id, session_gen)
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            task = await fetch_task(db, task_id)
            step = await fetch_step(db, step_id)
            if task is None or step is None:
                await db.rollback()
                return
            if task["status"] not in ("pending", "running"):
                await db.rollback()
                return
            if step["status"] not in ("pending", "running", "staged"):
                await db.rollback()
                return
            now = now_iso()
            await db.execute(
                text(
                    "UPDATE task_steps SET status = 'failed', error = :error, "
                    "updated_at = :now WHERE id = :id"
                ),
                {"error": error, "now": now, "id": step_id},
            )
            if step["document_id"]:
                await db.execute(
                    text(
                        "UPDATE documents SET status = 'failed', error = :error, "
                        "updated_at = :now WHERE id = :id"
                    ),
                    {"error": error, "now": now, "id": step["document_id"]},
                )
            event = await emit_event(
                db,
                task_id,
                "chapter_failed",
                {
                    "index": int(step["chapter_index"] or 0),
                    "document_id": step["document_id"],
                    "error": error,
                },
            )
            await db.commit()
        publish_event(user_id, event)
    except Exception:  # noqa: BLE001
        logger.warning("标记章节失败状态失败：%s", step_id, exc_info=True)


async def _commit_staged_step(
    user_id: str, session_gen: int, task_id: str, step_id: str
) -> str:
    """把 staged 完整输出在短事务内提交为章节版本并推进检查点至 done。"""
    _require_account(user_id, session_gen)
    workspace = _workspace(user_id, session_gen)
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            task = await fetch_task(db, task_id)
            step = await fetch_step(db, step_id)
            if task is None or step is None:
                await db.rollback()
                return "aborted"
            if task["status"] not in ("pending", "running"):
                await db.rollback()
                return "aborted"
            if step["status"] != "staged":
                await db.rollback()
                return "skipped"
            rel_staged = str(step.get("output_file_path") or "")
            if not rel_staged:
                await db.rollback()
                await _mark_step_failed(
                    user_id, session_gen, task_id, step_id, "暂存输出路径缺失，请重试本章"
                )
                return "failed"
            try:
                staged_path = workspace.resolve_file(rel_staged)
                body = staged_path.read_text(encoding="utf-8")
            except Exception:  # noqa: BLE001
                body = ""
            expected_hash = str(step.get("output_content_hash") or "")
            if not body.strip() or (expected_hash and sha256_hex(body) != expected_hash):
                await db.rollback()
                delete_staged_file(workspace, rel_staged)
                await _mark_step_failed(
                    user_id, session_gen, task_id, step_id, "暂存输出缺失或已损坏，请重试本章"
                )
                return "failed"
            doc = await fetch_document(db, str(step.get("document_id") or ""))
            course = (
                await fetch_course(db, str(step.get("course_id") or ""))
                if step.get("course_id")
                else None
            )
            if doc is None or course is None:
                await db.rollback()
                delete_staged_file(workspace, rel_staged)
                return "aborted"
            now = now_iso()
            new_version = int(doc.get("version") or 0) + 1
            rel_version = f"courses/{course['id']}/{doc['id']}/v{new_version}.md"
            target = workspace.resolve_file(rel_version)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            wrote_file = False
            try:
                tmp.write_text(body, encoding="utf-8")
                os.replace(tmp, target)
                wrote_file = True
                await db.execute(
                    text(
                        "INSERT INTO document_versions "
                        "(document_id, version, file_path, content_hash, created_at) "
                        "VALUES (:doc_id, :version, :file_path, :content_hash, :created_at)"
                    ),
                    {
                        "doc_id": doc["id"],
                        "version": new_version,
                        "file_path": rel_version,
                        "content_hash": sha256_hex(body),
                        "created_at": now,
                    },
                )
                await db.execute(
                    text(
                        "UPDATE documents SET version = :version, file_path = :file_path, "
                        "summary = :summary, status = 'done', error = NULL, "
                        "updated_at = :now WHERE id = :id"
                    ),
                    {
                        "version": new_version,
                        "file_path": rel_version,
                        "summary": step.get("summary"),
                        "now": now,
                        "id": doc["id"],
                    },
                )
                await db.execute(
                    text("UPDATE courses SET updated_at = :now WHERE id = :id"),
                    {"now": now, "id": course["id"]},
                )
                await index_document(db, doc["id"], new_version, body)
                await _replace_knowledge_points(
                    db, doc["id"], step.get("meta_json"), now
                )
                await db.execute(
                    text(
                        "UPDATE task_steps SET status = 'done', error = NULL, "
                        "output_file_path = NULL, updated_at = :now WHERE id = :id"
                    ),
                    {"now": now, "id": step_id},
                )
                event = await emit_event(
                    db,
                    task_id,
                    "chapter_done",
                    {
                        "index": int(step["chapter_index"] or 0),
                        "title": doc["title"],
                        "document_id": doc["id"],
                        "version": new_version,
                    },
                )
                await db.commit()
            except Exception:
                await db.rollback()
                if wrote_file:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        delete_staged_file(workspace, rel_staged)
        publish_event(user_id, event)
        return "done"
    except AccountInvalidError:
        raise
    except WorkspaceError:
        raise AccountInvalidError("租户不可用或会话代次失效")


async def _process_pending_step(
    user_id: str, session_gen: int, task_id: str, step_id: str
) -> str:
    _require_account(user_id, session_gen)
    workspace = _workspace(user_id, session_gen)
    # 1) 短事务：pending -> running，并持久化 chapter_start 事件
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        task = await fetch_task(db, task_id)
        step = await fetch_step(db, step_id)
        if task is None or step is None:
            await db.rollback()
            return "aborted"
        if task["status"] not in ("pending", "running"):
            await db.rollback()
            return "aborted"
        if step["status"] == "staged":
            await db.rollback()
            return await _commit_staged_step(user_id, session_gen, task_id, step_id)
        if step["status"] != "pending":
            await db.rollback()
            return "skipped"
        now = now_iso()
        await db.execute(
            text(
                "UPDATE task_steps SET status = 'running', attempt_count = attempt_count + 1, "
                "error = NULL, updated_at = :now WHERE id = :id"
            ),
            {"now": now, "id": step_id},
        )
        if step["document_id"]:
            await db.execute(
                text(
                    "UPDATE documents SET status = 'generating', error = NULL, "
                    "updated_at = :now WHERE id = :id"
                ),
                {"now": now, "id": step["document_id"]},
            )
        if task["status"] == "pending":
            await db.execute(
                text(
                    "UPDATE generation_tasks SET status = 'running', "
                    "started_at = COALESCE(started_at, :now), updated_at = :now WHERE id = :id"
                ),
                {"now": now, "id": task_id},
            )
        start_event = await emit_event(
            db,
            task_id,
            "chapter_start",
            {
                "index": int(step["chapter_index"] or 0),
                "title": "",
                "document_id": step["document_id"],
            },
        )
        await db.commit()
    publish_event(user_id, start_event)

    # 2) 读取提示词上下文（短会话）
    try:
        async with workspace.session() as db:
            task = await fetch_task(db, task_id)
            step = await fetch_step(db, step_id)
            if task is None or step is None:
                return "aborted"
            course = await fetch_course(db, str(task.get("course_id") or ""))
            doc = await fetch_document(db, str(step.get("document_id") or ""))
            if course is None or doc is None:
                return "aborted"
            prev_docs = [
                d
                for d in await fetch_documents(db, course["id"])
                if int(d.get("chapter_index") or 0) < int(doc.get("chapter_index") or 0)
                and (d.get("status") or "") == "done"
            ]
            prev_summaries = "\n".join(
                f"第{d['chapter_index']}章 {d['title']}：{d.get('summary') or '（无摘要）'}"
                for d in prev_docs
            )
            pref_row = (
                await db.execute(
                    text("SELECT value FROM tenant_settings WHERE key = 'preferences'")
                )
            ).first()
            prefs = dict(DEFAULT_PREFERENCES)
            if pref_row is not None:
                prefs.update(_parse_json(pref_row[0], {}))
            request = _parse_json(task.get("request_json"), {})
            instruction = request.get("instruction") if isinstance(request, dict) else None
            prompt = _chapter_prompt(
                course=course,
                doc=doc,
                prev_summaries=prev_summaries,
                prefs=prefs,
                instruction=str(instruction) if instruction else None,
            )
            doc_title = str(doc.get("title") or "")
    except AccountInvalidError:
        raise
    except WorkspaceError:
        raise AccountInvalidError("租户不可用或会话代次失效")

    # 3) 模型调用（不持有数据库事务；每次上游调用写 attempt）
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        await _mark_step_failed(user_id, session_gen, task_id, step_id, str(exc))
        return "failed"
    caller = ModelCaller(
        user_id=user_id,
        session_gen=session_gen,
        task_id=task_id,
        step_id=step_id,
        config=config,
        chapter_index=int(step.get("chapter_index") or 0),
        operation=str(step.get("operation") or "chapter"),
        round=int(step.get("round") or 1),
    )
    try:
        raw = await caller.call(
            [{"role": "user", "content": prompt}],
            json_mode=False,
            temperature=0.7,
        )
    except asyncio.CancelledError:
        raise
    except WorkspaceError as exc:
        raise AccountInvalidError("租户不可用或会话代次失效") from exc
    except ModelError as exc:
        await _mark_step_failed(
            user_id, session_gen, task_id, step_id, exc.message
        )
        return "failed"
    except Exception as exc:  # noqa: BLE001
        logger.warning("章节生成模型调用异常：%s", step_id, exc_info=True)
        await _mark_step_failed(
            user_id, session_gen, task_id, step_id, f"模型调用失败：{exc}"
        )
        return "failed"

    # 4) 解析输出、写暂存文件并记录 staged 检查点（不持有长事务）
    body, meta = parse_chapter_output(raw)
    if not body.strip():
        await _mark_step_failed(
            user_id, session_gen, task_id, step_id, "模型未返回正文内容"
        )
        return "failed"
    summary = str((meta or {}).get("summary") or "").strip() or None
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    rel_staged = staged_rel_path(
        str(step.get("course_id") or ""),
        str(step.get("document_id") or ""),
        task_id,
        step_id,
    )
    try:
        content_hash = write_staged_file(workspace, rel_staged, body)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入暂存文件失败：%s", rel_staged, exc_info=True)
        await _mark_step_failed(
            user_id, session_gen, task_id, step_id, f"写入暂存文件失败：{exc}"
        )
        return "failed"

    try:
        _require_account(user_id, session_gen)
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            task = await fetch_task(db, task_id)
            step = await fetch_step(db, step_id)
            if task is None or step is None or task["status"] not in ("pending", "running"):
                await db.rollback()
                delete_staged_file(workspace, rel_staged)
                return "aborted"
            if step["status"] != "running":
                await db.rollback()
                delete_staged_file(workspace, rel_staged)
                return "aborted"
            now = now_iso()
            await db.execute(
                text(
                    "UPDATE task_steps SET status = 'staged', output_file_path = :path, "
                    "output_content_hash = :hash, summary = :summary, meta_json = :meta_json, "
                    "error = NULL, updated_at = :now WHERE id = :id"
                ),
                {
                    "path": rel_staged,
                    "hash": content_hash,
                    "summary": summary,
                    "meta_json": meta_json,
                    "now": now,
                    "id": step_id,
                },
            )
            await db.commit()
    except AccountInvalidError:
        delete_staged_file(workspace, rel_staged)
        raise
    except WorkspaceError as exc:
        delete_staged_file(workspace, rel_staged)
        raise AccountInvalidError("租户不可用或会话代次失效") from exc
    except Exception:
        delete_staged_file(workspace, rel_staged)
        raise

    # 5) 短事务提交章节版本、索引与 done 检查点
    return await _commit_staged_step(user_id, session_gen, task_id, step_id)


def _compute_course_status(docs: list[Any]) -> str:
    failed_docs = sum(str(d.get("status") or "") == "failed" for d in docs)
    return "failed" if docs and failed_docs == len(docs) else "ready"


async def _finalize_task(user_id: str, session_gen: int, task_id: str) -> None:
    try:
        _require_account(user_id, session_gen)
    except AccountInvalidError:
        return
    workspace = _workspace(user_id, session_gen)
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            task = await fetch_task(db, task_id)
            if task is None or task["status"] not in ("pending", "running"):
                await db.rollback()
                return
            steps = await fetch_steps(db, task_id)
            any_interrupted = any(s["status"] == "interrupted" for s in steps)
            failed = sum(s["status"] == "failed" for s in steps)
            final_status = "interrupted" if any_interrupted else ("failed" if failed else "done")
            docs = await fetch_documents(db, task["course_id"]) if task.get("course_id") else []
            failed_docs = sum(str(d.get("status") or "") == "failed" for d in docs)
            course_status = _compute_course_status(docs)
            now = now_iso()
            await db.execute(
                text(
                    "UPDATE generation_tasks SET status = :status, error = :error, "
                    "updated_at = :now, finished_at = :now WHERE id = :id"
                ),
                {
                    "status": final_status,
                    "error": INTERRUPTED_DETAIL if any_interrupted else (f"{failed} 个步骤失败" if failed else None),
                    "now": now,
                    "id": task_id,
                },
            )
            if task.get("course_id"):
                await db.execute(
                    text(
                        "UPDATE courses SET status = :course_status, updated_at = :now "
                        "WHERE id = :id AND status != 'archived'"
                    ),
                    {"now": now, "id": task["course_id"], "course_status": course_status},
                )
            if any_interrupted:
                event = await emit_event(
                    db,
                    task_id,
                    "task_interrupted",
                    {
                        "status": "interrupted",
                        "course_id": task.get("course_id") or "",
                        "detail": INTERRUPTED_DETAIL,
                    },
                )
            else:
                event = await emit_event(
                    db,
                    task_id,
                    "course_done",
                    {
                        "status": "ready" if final_status == "done" else final_status,
                        "task_status": final_status,
                        "failed_count": failed_docs,
                        "course_id": task.get("course_id") or "",
                    },
                )
            await db.commit()
        publish_event(user_id, event)
    except AccountInvalidError:
        raise
    except WorkspaceError:
        return
    except Exception:  # noqa: BLE001
        logger.warning("收尾生成任务失败：%s", task_id, exc_info=True)


async def run_task(user_id: str, task_id: str, session_gen: int) -> None:
    """顺序执行任务中待处理步骤；失败章节不影响后续章节，中断/取消立即停止。"""
    try:
        _require_account(user_id, session_gen)
        workspace = _workspace(user_id, session_gen)
        async with workspace.session() as db:
            task = await fetch_task(db, task_id)
            if task is None or task["status"] not in ("pending", "running"):
                return
            steps = await fetch_steps(db, task_id)
        step_ids = [str(s["id"]) for s in steps]
        for step_id in step_ids:
            _require_account(user_id, session_gen)
            workspace = _workspace(user_id, session_gen)
            async with workspace.session() as db:
                task = await fetch_task(db, task_id)
                step = await fetch_step(db, step_id)
            if task is None or step is None:
                return
            if task["status"] not in ("pending", "running"):
                return
            status = step["status"]
            if status == "staged":
                await _commit_staged_step(user_id, session_gen, task_id, step_id)
                continue
            if status == "running":
                # 非恢复路径不应遇到残留 running；保守标 interrupted 等待确认
                await _mark_step_failed(
                    user_id, session_gen, task_id, step_id, INTERRUPTED_DETAIL
                )
                return
            if status != "pending":
                continue
            result = await _process_pending_step(
                user_id, session_gen, task_id, step_id
            )
            if result == "aborted":
                return
        await _finalize_task(user_id, session_gen, task_id)
    except asyncio.CancelledError:
        raise
    except AccountInvalidError:
        return
    except TaskAbortedError:
        return
    except WorkspaceError:
        return
    except Exception:  # noqa: BLE001
        logger.exception("生成任务异常退出：%s", task_id)
        try:
            _require_account(user_id, session_gen)
            workspace = _workspace(user_id, session_gen)
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                task = await fetch_task(db, task_id)
                if task is None or task["status"] not in ("pending", "running"):
                    await db.rollback()
                    return
                now = now_iso()
                await db.execute(
                    text(
                        "UPDATE generation_tasks SET status = 'failed', error = :error, "
                        "updated_at = :now, finished_at = :now WHERE id = :id"
                    ),
                    {"error": "生成任务异常中止，请重试", "now": now, "id": task_id},
                )
                if task.get("course_id"):
                    docs = await fetch_documents(db, task["course_id"])
                    await db.execute(
                        text(
                            "UPDATE courses SET status = :course_status, updated_at = :now "
                            "WHERE id = :id AND status != 'archived'"
                        ),
                        {"now": now, "id": task["course_id"], "course_status": _compute_course_status(docs)},
                    )
                event = await emit_event(
                    db,
                    task_id,
                    "course_done",
                    {
                        "status": "failed",
                        "task_status": "failed",
                        "course_id": task.get("course_id") or "",
                    },
                )
                await db.commit()
            publish_event(user_id, event)
        except Exception:  # noqa: BLE001
            logger.warning("标记生成任务异常失败：%s", task_id, exc_info=True)


# ----------------------------------------------------
# 启动恢复
# ----------------------------------------------------
async def recover_tenant_tasks(
    user_id: str, expected_session_gen: Optional[int] = None
) -> list[str]:
    """恢复单租户任务：先补提交 staged，再把残留 running 标 interrupted。

    返回需要调度器继续执行的 pending 任务 ID 列表。
    """
    user = admin_db.get_api_user_by_id(user_id)
    if not user or not user.get("enabled") or user.get("deleting"):
        return []
    if not tenant_engine_pool.db_path_for(str(user_id)).is_file():
        return []
    current_gen = int(user.get("session_gen") or 1)
    if expected_session_gen is not None and int(expected_session_gen) != current_gen:
        return []
    session_gen = current_gen
    workspace = _workspace(user_id, session_gen)

    # 阶段 1：处理会话代次失效任务与收集 staged/running 信息
    staged_steps: list[tuple[str, str]] = []
    async with workspace.session() as db:
        tasks = list(
            (
                await db.execute(
                    text(
                        "SELECT * FROM generation_tasks "
                        "WHERE status IN ('pending', 'running') "
                        "ORDER BY created_at ASC, rowid ASC"
                    )
                )
            ).mappings().all()
        )
        for task in tasks:
            steps = await fetch_steps(db, task["id"])
            stored_gen = _task_session_gen(task, session_gen)
            if stored_gen != session_gen:
                await db.commit()
                await db.execute(text("BEGIN IMMEDIATE"))
                now = now_iso()
                for step in steps:
                    if step["status"] in ("pending", "running", "staged"):
                        await db.execute(
                            text(
                                "UPDATE task_steps SET status = 'cancelled', "
                                "error = :error, updated_at = :now WHERE id = :id"
                            ),
                            {
                                "error": "会话代次已失效，任务已取消",
                                "now": now,
                                "id": step["id"],
                            },
                        )
                await db.execute(
                    text(
                        "UPDATE model_attempts SET status = 'cancelled', "
                        "finished_at = :now, error = '会话代次已失效' "
                        "WHERE task_id = :tid AND status = 'running'"
                    ),
                    {"now": now, "tid": task["id"]},
                )
                await db.execute(
                    text(
                        "UPDATE generation_tasks SET status = 'cancelled', "
                        "error = :error, updated_at = :now, finished_at = :now WHERE id = :id"
                    ),
                    {
                        "error": "会话代次已失效，任务已取消",
                        "now": now,
                        "id": task["id"],
                    },
                )
                if task.get("course_id"):
                    docs = await fetch_documents(db, task["course_id"])
                    await db.execute(
                        text(
                            "UPDATE courses SET status = :course_status, updated_at = :now "
                            "WHERE id = :id AND status != 'archived'"
                        ),
                        {"now": now, "id": task["course_id"], "course_status": _compute_course_status(docs)},
                    )
                await emit_event(
                    db,
                    task["id"],
                    "task_cancelled",
                    {
                        "status": "cancelled",
                        "detail": "会话代次已失效，任务已取消",
                    },
                )
                await db.commit()
                continue
            for step in steps:
                if step["status"] == "staged":
                    staged_steps.append((task["id"], str(step["id"])))
        await db.commit()

    # 阶段 2：staged 完整输出直接补提交（独立短事务，不重复调用模型）
    for task_id, step_id in staged_steps:
        try:
            await _commit_staged_step(user_id, session_gen, task_id, step_id)
        except AccountInvalidError:
            return []

    # 阶段 3：残留 running -> interrupted；其余 pending 交给调度器
    pending_to_schedule: list[str] = []
    events_to_publish: list[dict[str, Any]] = []
    async with workspace.session() as db:
        tasks = list(
            (
                await db.execute(
                    text(
                        "SELECT * FROM generation_tasks "
                        "WHERE status IN ('pending', 'running') "
                        "ORDER BY created_at ASC, rowid ASC"
                    )
                )
            ).mappings().all()
        )
        for task in tasks:
            steps = await fetch_steps(db, task["id"])
            if task["kind"] == "course_outline":
                await db.commit()
                await db.execute(text("BEGIN IMMEDIATE"))
                now = now_iso()
                for step in steps:
                    if step["status"] in ("pending", "running"):
                        await db.execute(
                            text(
                                "UPDATE task_steps SET status = 'interrupted', "
                                "error = :error, updated_at = :now WHERE id = :id"
                            ),
                            {"error": INTERRUPTED_DETAIL, "now": now, "id": step["id"]},
                        )
                await db.execute(
                    text(
                        "UPDATE model_attempts SET status = 'interrupted', "
                        "finished_at = :now, error = '进程中断，结果未知' "
                        "WHERE task_id = :tid AND status = 'running'"
                    ),
                    {"now": now, "tid": task["id"]},
                )
                await db.execute(
                    text(
                        "UPDATE generation_tasks SET status = 'interrupted', "
                        "error = :error, updated_at = :now, finished_at = :now WHERE id = :id"
                    ),
                    {"error": INTERRUPTED_DETAIL, "now": now, "id": task["id"]},
                )
                event = await emit_event(
                    db,
                    task["id"],
                    "task_interrupted",
                    {"status": "interrupted", "detail": INTERRUPTED_DETAIL},
                )
                await db.commit()
                events_to_publish.append(event)
                continue

            running_steps = [s for s in steps if s["status"] == "running"]
            if running_steps:
                await db.commit()
                await db.execute(text("BEGIN IMMEDIATE"))
                now = now_iso()
                first = running_steps[0]
                for step in running_steps:
                    await db.execute(
                        text(
                            "UPDATE task_steps SET status = 'interrupted', "
                            "error = :error, updated_at = :now WHERE id = :id"
                        ),
                        {"error": INTERRUPTED_DETAIL, "now": now, "id": step["id"]},
                    )
                    if step["document_id"]:
                        await db.execute(
                            text(
                                "UPDATE documents SET status = 'failed', error = :error, "
                                "updated_at = :now WHERE id = :id"
                            ),
                            {
                                "error": INTERRUPTED_DETAIL,
                                "now": now,
                                "id": step["document_id"],
                            },
                        )
                await db.execute(
                    text(
                        "UPDATE model_attempts SET status = 'interrupted', "
                        "finished_at = :now, error = '进程中断，结果未知' "
                        "WHERE task_id = :tid AND status = 'running'"
                    ),
                    {"now": now, "tid": task["id"]},
                )
                await db.execute(
                    text(
                        "UPDATE generation_tasks SET status = 'interrupted', "
                        "error = :error, updated_at = :now, finished_at = :now WHERE id = :id"
                    ),
                    {"error": INTERRUPTED_DETAIL, "now": now, "id": task["id"]},
                )
                if task.get("course_id"):
                    docs = await fetch_documents(db, task["course_id"])
                    await db.execute(
                        text(
                            "UPDATE courses SET status = :course_status, updated_at = :now "
                            "WHERE id = :id AND status != 'archived'"
                        ),
                        {"now": now, "id": task["course_id"], "course_status": _compute_course_status(docs)},
                    )
                event = await emit_event(
                    db,
                    task["id"],
                    "task_interrupted",
                    {
                        "status": "interrupted",
                        "course_id": task.get("course_id") or "",
                        "index": int(first.get("chapter_index") or 0),
                        "document_id": first.get("document_id") or "",
                        "detail": INTERRUPTED_DETAIL,
                    },
                )
                await db.commit()
                events_to_publish.append(event)
                continue

            # 无在途 running 步骤：全部步骤已 done/failed 则直接收尾，否则继续调度
            if all(s["status"] in ("done", "failed", "cancelled") for s in steps):
                await db.rollback()
                await _finalize_task(user_id, session_gen, task["id"])
                continue
            pending_to_schedule.append(task["id"])

    for event in events_to_publish:
        publish_event(user_id, event)

    try:
        async with workspace.session() as db:
            await cleanup_orphan_generation_files(workspace, db)
    except Exception:  # noqa: BLE001
        logger.warning("清理孤立暂存文件失败：%s", user_id, exc_info=True)
    return pending_to_schedule


# ----------------------------------------------------
# 调度器
# ----------------------------------------------------
def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return default


class GenerationScheduler:
    def __init__(self) -> None:
        self._tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._global_sem: Optional[asyncio.Semaphore] = None
        self._user_sems: dict[str, asyncio.Semaphore] = {}
        self._global_limit = _env_positive_int("SERVER_GENERATION_MAX_CONCURRENCY", 2)
        self._per_user_limit = _env_positive_int(
            "SERVER_GENERATION_PER_USER_CONCURRENCY", 1
        )

    def _ensure_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._global_sem is None:
            self._loop = loop
            self._global_sem = asyncio.Semaphore(self._global_limit)
            self._user_sems = {}

    def schedule(self, user_id: str, task_id: str, session_gen: int) -> None:
        key = (str(user_id), str(task_id))
        existing = self._tasks.get(key)
        if existing is not None and not existing.done():
            return
        self._ensure_loop()
        task = asyncio.create_task(
            self._run(str(user_id), str(task_id), int(session_gen)),
            name=f"learnflow-gen-{task_id}",
        )
        self._tasks[key] = task

        def _cleanup(done: asyncio.Task, k: tuple[str, str] = key) -> None:
            if self._tasks.get(k) is done:
                self._tasks.pop(k, None)

        task.add_done_callback(_cleanup)

    async def _run(self, user_id: str, task_id: str, session_gen: int) -> None:
        self._ensure_loop()
        assert self._global_sem is not None
        user_sem = self._user_sems.setdefault(
            user_id, asyncio.Semaphore(self._per_user_limit)
        )
        try:
            async with self._global_sem:
                async with user_sem:
                    await run_task(user_id, task_id, session_gen)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("调度任务异常：%s", task_id)

    async def startup(self) -> None:
        self._ensure_loop()
        try:
            users = admin_db.list_api_users()
        except Exception:  # noqa: BLE001
            logger.warning("启动发现租户失败", exc_info=True)
            return
        for user in users:
            if not user.get("enabled") or user.get("deleting"):
                continue
            user_id = str(user["id"])
            if not tenant_engine_pool.db_path_for(user_id).is_file():
                continue
            try:
                session_gen = int(user.get("session_gen") or 1)
                pending = await recover_tenant_tasks(
                    user_id, expected_session_gen=session_gen
                )
            except Exception:  # noqa: BLE001
                logger.warning("恢复租户任务失败：%s", user_id, exc_info=True)
                continue
            for task_id in pending:
                self.schedule(user_id, task_id, session_gen)

    async def wait_idle(self, timeout: Optional[float] = None) -> None:
        while True:
            tasks = [t for t in self._tasks.values() if not t.done()]
            if not tasks:
                return
            await asyncio.wait(tasks, timeout=timeout)

    async def drain_user(self, user_id: str, timeout: float = 5.0) -> None:
        uid = str(user_id)
        keys = [k for k in self._tasks if k[0] == uid]
        tasks = [self._tasks[k] for k in keys]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait(tasks, timeout=timeout)
            except Exception:  # noqa: BLE001
                pass
        for key in keys:
            self._tasks.pop(key, None)

    async def cancel_tasks(
        self, user_id: str, task_ids: list[str], timeout: float = 10.0
    ) -> None:
        """取消并等待指定任务退出（课程删除用，不触碰该租户其他课程任务）。"""
        uid = str(user_id)
        keys = [(uid, str(tid)) for tid in task_ids]
        tasks = [
            self._tasks[k]
            for k in keys
            if k in self._tasks and not self._tasks[k].done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait(tasks, timeout=timeout)
            except Exception:  # noqa: BLE001
                pass
        for key in keys:
            current = self._tasks.get(key)
            if current is None or current.done():
                self._tasks.pop(key, None)

    async def cancel_user_tasks(
        self, user_id: str, reason: str = "account disabled"
    ) -> None:
        """禁用账号：先持久化取消活动任务并清理暂存，再取消并等待在途协程。"""
        uid = str(user_id)
        user = admin_db.get_api_user_by_id(uid)
        if (
            user
            and user.get("enabled")
            and not user.get("deleting")
            and tenant_engine_pool.db_path_for(uid).is_file()
        ):
            try:
                session_gen = int(user.get("session_gen") or 1)
                workspace = _workspace(uid, session_gen)
                staged_paths: list[str] = []
                events: list[dict[str, Any]] = []
                async with workspace.session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    tasks = list(
                        (
                            await db.execute(
                                text(
                                    "SELECT * FROM generation_tasks "
                                    "WHERE status IN ('pending', 'running')"
                                )
                            )
                        ).mappings().all()
                    )
                    now = now_iso()
                    for task in tasks:
                        steps = await fetch_steps(db, task["id"])
                        for step in steps:
                            if step["status"] in ("pending", "running", "staged"):
                                if step.get("output_file_path"):
                                    staged_paths.append(str(step["output_file_path"]))
                                await db.execute(
                                    text(
                                        "UPDATE task_steps SET status = 'cancelled', "
                                        "error = :error, output_file_path = NULL, "
                                        "updated_at = :now WHERE id = :id"
                                    ),
                                    {"error": reason, "now": now, "id": step["id"]},
                                )
                        await db.execute(
                            text(
                                "UPDATE model_attempts SET status = 'cancelled', "
                                "finished_at = :now, error = :error "
                                "WHERE task_id = :tid AND status = 'running'"
                            ),
                            {"now": now, "error": reason, "tid": task["id"]},
                        )
                        await db.execute(
                            text(
                                "UPDATE generation_tasks SET status = 'cancelled', "
                                "error = :error, updated_at = :now, finished_at = :now "
                                "WHERE id = :id"
                            ),
                            {"error": reason, "now": now, "id": task["id"]},
                        )
                        if task.get("course_id"):
                            await db.execute(
                                text(
                                    "UPDATE courses SET status = 'ready', updated_at = :now "
                                    "WHERE id = :id AND status != 'archived'"
                                ),
                                {"now": now, "id": task["course_id"]},
                            )
                        events.append(
                            await emit_event(
                                db,
                                task["id"],
                                "task_cancelled",
                                {
                                    "status": "cancelled",
                                    "course_id": task.get("course_id") or "",
                                    "detail": reason,
                                },
                            )
                        )
                    await db.commit()
                for path in staged_paths:
                    delete_staged_file(workspace, path)
                for event in events:
                    publish_event(uid, event)
            except Exception:  # noqa: BLE001
                logger.warning("取消租户活动任务失败：%s", uid, exc_info=True)
        await self.drain_user(uid)

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            except Exception:  # noqa: BLE001
                pass
        self._tasks.clear()
        self._user_sems.clear()
        self._global_sem = None
        self._loop = None


generation_scheduler = GenerationScheduler()


__all__ = [
    "AccountInvalidError",
    "GenerationScheduler",
    "INTERRUPTED_DETAIL",
    "TaskAbortedError",
    "create_outline_task",
    "fail_outline_task",
    "generation_scheduler",
    "recover_tenant_tasks",
    "run_outline_call",
    "run_task",
]
