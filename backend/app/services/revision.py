"""文档单段落手术式重写与核查纠偏服务（决策4）。"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Literal
from pydantic import BaseModel
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Course, Document, Section
from app.models.base import utcnow_iso
from app.services.docparser import content_hash, parse_blocks
from app.services.document_guard import ensure_document_mutable
from app.services.generation.indexing import rebuild_sections
from app.services.llm import create_adapter_from_settings
from app.services.prompt import render_prompt
from app.services.sections_text import load_document_markdown

logger = logging.getLogger(__name__)


class SectionReviseOutput(BaseModel):
    verification_status: Literal["confirmed_error", "improved", "verified_correct"]
    explanation: str
    revised_markdown: str


def section_content_hash(markdown: str, order_index: int) -> str | None:
    """取文档第 order_index 个块的归一化内容哈希（预览/应用冲突检测用）。"""
    blocks = parse_blocks(markdown)
    if order_index < 0 or order_index >= len(blocks):
        return None
    return content_hash(blocks[order_index].text)


async def review_section_revision(
    db: AsyncSession,
    document: Document,
    section: Section,
    instruction: str,
) -> tuple[str, SectionReviseOutput]:
    """使用 LLM 对单段落进行客观审校核查，返回 (原段落Markdown, 审校结果)。"""
    ensure_document_mutable(document, action="revise")
    course = await db.get(Course, document.course_id)
    markdown = load_document_markdown(document)
    blocks = parse_blocks(markdown)

    if section.order_index >= len(blocks):
        raise ValueError("段落索引超出当前文档范围，请刷新后重试")

    target_block = blocks[section.order_index]
    original_raw = target_block.raw

    # 上下文：前后各取一块
    prev_raw = blocks[section.order_index - 1].raw if section.order_index > 0 else "（无前序内容，此为首段）"
    next_raw = blocks[section.order_index + 1].raw if section.order_index + 1 < len(blocks) else "（无后续内容，此为末段）"
    surrounding_context = f"【前序段落】\n{prev_raw}\n\n【后续段落】\n{next_raw}"

    prompt = render_prompt(
        "section_revise",
        COURSE_TITLE=course.title if course else "未命名课程",
        DOC_TITLE=document.title,
        SURROUNDING_CONTEXT=surrounding_context,
        TARGET_SECTION=original_raw,
        USER_INSTRUCTION=instruction,
    )

    adapter = await create_adapter_from_settings(db, scene="generation")
    result = await adapter.chat_json(
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"请针对我的质疑与调整要求进行专业审校并输出修订方案：\n{instruction}"},
        ],
        schema=SectionReviseOutput,
    )
    return original_raw, result


_doc_locks: dict[str, asyncio.Lock] = {}


def _doc_lock(doc_id: str) -> asyncio.Lock:
    lock = _doc_locks.get(doc_id)
    if lock is None:
        lock = asyncio.Lock()
        _doc_locks[doc_id] = lock
    return lock


async def apply_section_revision(
    db: AsyncSession,
    document: Document,
    section: Section,
    revised_markdown: str,
    *,
    base_version: int | None = None,
    section_hash: str | None = None,
) -> str:
    """将修订后的 Markdown 手术式替换到文档文件中，并重建 Section 索引。返回更新后的完整正文。

    并发安全：
    - 预览阶段返回文档版本与段落内容哈希；应用时传回 base_version / section_hash。
    - 锁内用 populate_existing 重新读取文档与段落，避免同一会话身份映射缓存
      （db.get 默认返回缓存对象，版本比较会永远相等而失效）。
    - 写入前按 version 条件 UPDATE（CAS），并发窗口内任何较新修改都会让 rowcount=0，
      抛出 ValueError 由接口映射为 409，正文保持先写入者的结果。
    """
    doc_id = document.id
    section_id = section.id
    target_version = base_version if base_version is not None else document.version

    async with _doc_lock(doc_id):
        fresh_doc = await db.get(Document, doc_id, populate_existing=True)
        if fresh_doc is None:
            raise ValueError("文档不存在或已删除，请刷新页面后重试修订")
        ensure_document_mutable(fresh_doc, action="revise")
        if fresh_doc.version != target_version:
            raise ValueError("文档内容已发生变更，请刷新页面后重试修订")

        fresh_section = await db.get(Section, section_id, populate_existing=True)
        if fresh_section is None or fresh_section.document_id != doc_id:
            raise ValueError("段落内容已发生变更，请刷新页面后重试修订")
        document = fresh_doc
        section = fresh_section

        markdown = load_document_markdown(document)
        lines = markdown.replace("\r\n", "\n").split("\n")
        blocks = parse_blocks(markdown)

        if section.order_index >= len(blocks):
            raise ValueError("段落索引超出当前文档范围，请刷新后重试")

        target_block = blocks[section.order_index]
        if section_hash is not None and content_hash(target_block.text) != section_hash:
            raise ValueError("段落内容已发生变更，请刷新页面后重试修订")
        revised_lines = revised_markdown.replace("\r\n", "\n").split("\n")
        new_lines = lines[: target_block.line_start] + revised_lines + lines[target_block.line_end :]
        new_markdown = "\n".join(new_lines)

        if not document.file_path:
            raise ValueError("文档未关联正文文件，无法应用修订")

        courses_root = settings.courses_dir.resolve()
        file_path = (settings.data_dir / document.file_path).resolve()
        if not file_path.is_relative_to(courses_root):
            raise ValueError("文档正文路径越界，拒绝写入")
        # 先写临时文件，数据库提交成功后再原子替换——
        # 反过来（先写正文再重建索引）一旦 rebuild/commit 失败，磁盘与索引就永久失配
        tmp_path = file_path.with_name(file_path.name + ".revising")
        tmp_path.write_text(new_markdown, encoding="utf-8")

        new_version = target_version + 1
        now = utcnow_iso()
        try:
            # 版本条件写入：锁内重读之后仍可能有跨会话写入，CAS 失败即冲突
            cas = await db.execute(
                update(Document)
                .where(Document.id == doc_id, Document.version == target_version)
                .values(version=new_version, updated_at=now)
                .execution_options(synchronize_session="fetch")
            )
            if cas.rowcount != 1:
                tmp_path.unlink(missing_ok=True)
                await db.rollback()
                raise ValueError("文档内容已发生变更，请刷新页面后重试修订")
            document.version = new_version
            document.updated_at = now

            await rebuild_sections(
                db,
                document=document,
                new_markdown=new_markdown,
                new_version=new_version,
                force_inherited={section.order_index: section.id},
            )
            await db.commit()
        except Exception:
            tmp_path.unlink(missing_ok=True)
            await db.rollback()
            raise

        os.replace(tmp_path, file_path)
        logger.info("applied section revision to doc=%s sec=%s v=%d", document.id, section.id, new_version)
        return new_markdown
