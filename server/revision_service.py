"""云端选段修订服务：预览审校（模型 attempt 持久化）与事务式应用（版本冲突检测）。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Mapping, Optional

from sqlalchemy import text

from learnflow_core.docparser import content_hash, parse_blocks
from learnflow_core.imports import sha256_hex
from learnflow_core.prompt import render_prompt

from server.admin_db import now_iso
from server.course_store import (
    fetch_course,
    fetch_document,
    index_document,
    read_document_markdown,
)
from server.knowledge_store import summarize_section_practice_impact
from server.model_client import ModelCaller, ModelError
from server.sync_model_tasks import finish_sync_model_task, start_sync_model_task
from server.tenant_config import load_llm_runtime_config
from server.workspace import ServerLearningWorkspace

logger = logging.getLogger("server.revision_service")

IMPORTED_REVISE_MESSAGE = "导入的文档保留原文，不支持 AI 修订重写。"


class RevisionNotFoundError(LookupError):
    pass


class RevisionImportedError(ValueError):
    pass


class RevisionConflictError(ValueError):
    pass


class RevisionInvalidError(ValueError):
    pass


def _validate_section_revise_payload(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ValueError("审校输出必须是 JSON 对象")
    status = str(data.get("verification_status") or "").strip()
    if status not in ("confirmed_error", "improved", "verified_correct"):
        raise ValueError("verification_status 取值无效")
    explanation = str(data.get("explanation") or "").strip()
    revised = str(data.get("revised_markdown") or "").strip()
    if not revised:
        raise ValueError("修订后的正文为空")
    return {
        "verification_status": status,
        "explanation": explanation,
        "revised_markdown": revised,
    }


async def _fetch_section(
    db: Any, document_id: str, section_id: str
) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text(
                "SELECT * FROM sections WHERE document_id = :doc_id AND id = :sec_id"
            ),
            {"doc_id": document_id, "sec_id": section_id},
        )
    ).mappings().first()
    return row


async def preview_section_revision(
    workspace: ServerLearningWorkspace,
    document_id: str,
    section_id: str,
    instruction: str,
) -> dict[str, Any]:
    instruction = (instruction or "").strip()
    if not instruction:
        raise RevisionInvalidError("质疑或调整要求不能为空")

    async with workspace.session() as db:
        doc = await fetch_document(db, document_id)
        if doc is None:
            raise RevisionNotFoundError("文档不存在")
        if (doc.get("source") or "") == "imported":
            raise RevisionImportedError(IMPORTED_REVISE_MESSAGE)
        sec = await _fetch_section(db, document_id, section_id)
        if sec is None:
            raise RevisionNotFoundError("指定的段落不存在")
        course = await fetch_course(db, str(doc.get("course_id") or ""))
        markdown = await read_document_markdown(workspace, db, doc)
        blocks = parse_blocks(markdown)
        idx = int(sec.get("order_index") or 0)
        if idx < 0 or idx >= len(blocks):
            raise RevisionInvalidError("段落索引超出当前文档范围，请刷新后重试")
        target = blocks[idx]
        original_raw = target.raw
        preview_version = int(doc.get("version") or 0)
        preview_hash = content_hash(target.text)
        prev_raw = (
            blocks[idx - 1].raw if idx > 0 else "（无前序内容，此为首段）"
        )
        next_raw = (
            blocks[idx + 1].raw
            if idx + 1 < len(blocks)
            else "（无后续内容，此为末段）"
        )
        surrounding = f"【前序段落】\n{prev_raw}\n\n【后续段落】\n{next_raw}"
        course_title = str((course or {}).get("title") or "未命名课程")
        doc_title = str(doc.get("title") or "")
        chapter_index = int(doc.get("chapter_index") or 0)

    config = await load_llm_runtime_config(workspace, scene="generation")
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="section_revise",
        operation="section_revise",
        request_json={
            "document_id": document_id,
            "section_id": section_id,
            "instruction": instruction,
        },
        chapter_index=chapter_index,
    )
    prompt = render_prompt(
        "section_revise",
        COURSE_TITLE=course_title,
        DOC_TITLE=doc_title,
        SURROUNDING_CONTEXT=surrounding,
        TARGET_SECTION=original_raw,
        USER_INSTRUCTION=instruction,
    )
    caller = ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=task_id,
        step_id=step_id,
        config=config,
        chapter_index=chapter_index,
        operation="section_revise",
        round=1,
    )
    try:
        result = await caller.call_json(
            [
                {"role": "system", "content": prompt},
                {
                    "role": "user",
                    "content": f"请针对我的质疑与调整要求进行专业审校并输出修订方案：\n{instruction}",
                },
            ],
            _validate_section_revise_payload,
            max_retries=2,
            temperature=0.2,
        )
    except asyncio.CancelledError:
        await finish_sync_model_task(
            workspace, task_id, step_id, error="选段修订请求已取消"
        )
        raise
    except ModelError as exc:
        await finish_sync_model_task(workspace, task_id, step_id, error=exc.message)
        raise
    except Exception:  # noqa: BLE001
        logger.warning("选段修订模型调用异常：%s", section_id, exc_info=True)
        await finish_sync_model_task(
            workspace, task_id, step_id, error="选段修订模型调用失败"
        )
        raise
    await finish_sync_model_task(workspace, task_id, step_id)
    return {
        "section_id": section_id,
        "original_markdown": original_raw,
        "verification_status": result["verification_status"],
        "explanation": result["explanation"],
        "revised_markdown": result["revised_markdown"],
        "applied": False,
        "document_version": preview_version,
        "section_hash": preview_hash,
    }


async def apply_section_revision(
    workspace: ServerLearningWorkspace,
    document_id: str,
    section_id: str,
    revised_markdown: str,
    *,
    base_version: Optional[int] = None,
    section_hash: Optional[str] = None,
) -> dict[str, Any]:
    revised_text = (revised_markdown or "").strip()
    if not revised_text:
        raise RevisionInvalidError("修订后的正文不能为空")

    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        doc = await fetch_document(db, document_id)
        if doc is None:
            await db.rollback()
            raise RevisionNotFoundError("文档不存在")
        if (doc.get("source") or "") == "imported":
            await db.rollback()
            raise RevisionImportedError(IMPORTED_REVISE_MESSAGE)
        sec = await _fetch_section(db, document_id, section_id)
        if sec is None:
            await db.rollback()
            raise RevisionNotFoundError("指定的段落不存在")
        current_version = int(doc.get("version") or 0)
        target_version = int(base_version) if base_version is not None else current_version
        if current_version != target_version:
            await db.rollback()
            raise RevisionConflictError(
                "文档内容已发生变更，请刷新页面后重试修订"
            )
        markdown = await read_document_markdown(workspace, db, doc)
        blocks = parse_blocks(markdown)
        idx = int(sec.get("order_index") or 0)
        if idx < 0 or idx >= len(blocks):
            await db.rollback()
            raise RevisionInvalidError("段落索引超出当前文档范围，请刷新后重试")
        target_block = blocks[idx]
        if section_hash is not None and content_hash(target_block.text) != section_hash:
            await db.rollback()
            raise RevisionConflictError(
                "段落内容已发生变更，请刷新页面后重试修订"
            )
        lines = markdown.replace("\r\n", "\n").split("\n")
        revised_lines = revised_text.replace("\r\n", "\n").split("\n")
        new_lines = (
            lines[: target_block.line_start]
            + revised_lines
            + lines[target_block.line_end :]
        )
        new_markdown = "\n".join(new_lines)
        new_version = target_version + 1
        now = now_iso()
        rel_version = f"courses/{doc['course_id']}/{doc['id']}/v{new_version}.md"
        target = workspace.resolve_file(rel_version)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        wrote_file = False
        try:
            tmp.write_text(new_markdown, encoding="utf-8")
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
                    "content_hash": sha256_hex(new_markdown),
                    "created_at": now,
                },
            )
            await db.execute(
                text(
                    "UPDATE documents SET version = :version, file_path = :file_path, "
                    "status = 'done', error = NULL, updated_at = :now WHERE id = :id"
                ),
                {
                    "version": new_version,
                    "file_path": rel_version,
                    "now": now,
                    "id": doc["id"],
                },
            )
            await db.execute(
                text("UPDATE courses SET updated_at = :now WHERE id = :id"),
                {"now": now, "id": doc["course_id"]},
            )
            await index_document(
                db,
                doc["id"],
                new_version,
                new_markdown,
                force_inherited={idx: section_id},
            )
            affected = await summarize_section_practice_impact(
                db, doc["id"], section_id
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
    return {
        "section_id": section_id,
        "original_markdown": "",
        "verification_status": "improved",
        "explanation": "修订已成功替换应用",
        "revised_markdown": revised_text,
        "applied": True,
        "updated_full_markdown": new_markdown,
        "affected_practice": affected,
    }


__all__ = [
    "IMPORTED_REVISE_MESSAGE",
    "RevisionConflictError",
    "RevisionImportedError",
    "RevisionInvalidError",
    "RevisionNotFoundError",
    "apply_section_revision",
    "preview_section_revision",
]
