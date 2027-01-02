import hashlib
import json
import logging
import os
import shutil

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_db
from app.models import Annotation, Course, Document, DocumentVersion, Section
from app.models.base import utcnow_iso
from app.schemas.course import RegenerateRequest
from app.schemas.document import (
    CompareHighlightItem,
    DocumentContentOut,
    DocumentOut,
    HighlightComparisonOut,
    SectionOut,
    SectionReviseRequest,
    SectionReviseResponse,
)
from app.services.course_writes import (
    canonical_digest,
    execute_idempotent_write,
    request_id_from,
)
from app.services.document_guard import ensure_document_mutable
from app.services.generation import pipeline
from app.services.generation.indexing import rebuild_sections
from app.services.generation.highlight import find_candidate_anchors
from app.services.exercise import summarize_section_practice_impact
from app.services.revision import (
    apply_section_revision,
    review_section_revision,
    section_content_hash,
)
from app.services.sections_text import load_document_markdown

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["documents"])


class UpdateContentIn(BaseModel):
    markdown: str
    base_revision: int = Field(ge=1)


async def _get_doc(db: AsyncSession, document_id: str) -> Document:
    doc = await db.get(Document, document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return doc


@router.get("/{document_id}/content", response_model=DocumentContentOut)
async def content(document_id: str, db: AsyncSession = Depends(get_db)):
    doc = await _get_doc(db, document_id)
    markdown = load_document_markdown(doc)
    sections = (
        await db.scalars(
            select(Section)
            .where(Section.document_id == document_id)
            .order_by(Section.order_index)
        )
    ).all()
    blocks = [
        SectionOut(
            id=s.id,
            order_index=s.order_index,
            block_type=s.block_type,
            heading_path=json.loads(s.heading_path) if s.heading_path else [],
        )
        for s in sections
    ]
    return DocumentContentOut(
        document=DocumentOut.model_validate(doc),
        markdown=markdown,
        blocks=blocks,
    )


@router.put("/{document_id}/content", response_model=DocumentContentOut)
async def update_content(
    document_id: str,
    body: UpdateContentIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """按 base_revision 保存正文；版本过旧返回 409，重建索引并重定位批注。"""
    request_id = request_id_from(request)
    digest = canonical_digest(
        {
            "document_id": document_id,
            "base_revision": body.base_revision,
            "markdown": body.markdown,
        }
    )

    async def action(session: AsyncSession):
        doc = await _get_doc(session, document_id)
        current_version = int(doc.version or 0)
        if int(body.base_revision) != current_version:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"正文版本冲突：当前版本为 {current_version}，"
                    "请基于最新版本重新编辑保存（当前编辑稿未被覆盖）"
                ),
            )
        if doc.file_path:
            current = (settings.data_dir / doc.file_path).resolve()
            courses_root = settings.courses_dir.resolve()
            if not current.is_relative_to(courses_root):
                raise HTTPException(status_code=400, detail="文档正文路径越界，拒绝写入")
            rel_path = doc.file_path
        else:
            doc_dir = settings.courses_dir / doc.course_id / doc.id
            current = doc_dir / "current.md"
            rel_path = current.relative_to(settings.data_dir).as_posix()
        current.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = current.with_name(current.name + ".saving")
        tmp_path.write_text(body.markdown, encoding="utf-8")
        new_version = int(body.base_revision) + 1
        now = utcnow_iso()
        versions_dir = current.parent / "versions"
        versions_dir.mkdir(parents=True, exist_ok=True)
        version_path = versions_dir / f"v{new_version}.md"
        version_path.write_text(body.markdown, encoding="utf-8")
        try:
            cas = await session.execute(
                update(Document)
                .where(
                    Document.id == doc.id,
                    Document.version == int(body.base_revision),
                )
                .values(version=new_version, updated_at=now)
                .execution_options(synchronize_session="fetch")
            )
            if cas.rowcount != 1:
                tmp_path.unlink(missing_ok=True)
                version_path.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"正文版本冲突：当前版本为 {current_version}，"
                        "请基于最新版本重新编辑保存（当前编辑稿未被覆盖）"
                    ),
                )
            doc.version = new_version
            doc.updated_at = now
            doc.file_path = rel_path
            doc.status = "done"
            doc.error = None
            await session.merge(
                DocumentVersion(
                    document_id=doc.id,
                    version=new_version,
                    file_path=version_path.relative_to(settings.data_dir).as_posix(),
                    content_hash=hashlib.sha256(body.markdown.encode("utf-8")).hexdigest(),
                    created_at=now,
                )
            )
            sections = await rebuild_sections(session, doc, body.markdown, new_version)
            course = await session.get(Course, doc.course_id)
            if course is not None:
                course.updated_at = now
            blocks = [
                SectionOut(
                    id=s.id,
                    order_index=s.order_index,
                    block_type=s.block_type,
                    heading_path=json.loads(s.heading_path) if s.heading_path else [],
                )
                for s in sections
            ]
            payload = DocumentContentOut(
                document=DocumentOut.model_validate(doc),
                markdown=body.markdown,
                blocks=blocks,
            ).model_dump(mode="json")
        except HTTPException:
            tmp_path.unlink(missing_ok=True)
            version_path.unlink(missing_ok=True)
            raise
        except Exception:
            tmp_path.unlink(missing_ok=True)
            version_path.unlink(missing_ok=True)
            raise

        def _rollback_cleanup() -> None:
            tmp_path.unlink(missing_ok=True)

        def _post_commit() -> None:
            doc_dir = current.parent
            try:
                if current.exists() and new_version >= 2:
                    versions_dir = doc_dir / "versions"
                    versions_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(current, versions_dir / f"v{new_version - 1}.md")
            except Exception:  # noqa: BLE001
                logger.warning("保存旧版本快照失败：%s", doc.id, exc_info=True)
            os.replace(tmp_path, current)

        return payload, 200, _rollback_cleanup, _post_commit

    return await execute_idempotent_write(
        db,
        operation="documents.content.update",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.get("/{document_id}/compare-highlights", response_model=HighlightComparisonOut)
async def compare_highlights(document_id: str, db: AsyncSession = Depends(get_db)):
    """章末自主重点对照：提取 AI 推荐重点与用户当前手动划线进行对比。"""
    doc = await _get_doc(db, document_id)
    markdown = load_document_markdown(doc)
    sections = (
        await db.scalars(
            select(Section)
            .where(Section.document_id == document_id)
            .order_by(Section.order_index)
        )
    ).all()

    candidates_raw = find_candidate_anchors(sections, markdown)

    # 查出用户自己在本章的所有有效划线标注
    user_anns = (
        await db.scalars(
            select(Annotation).where(
                Annotation.document_id == document_id,
                Annotation.status == "active",
            )
        )
    ).all()

    candidates: list[CompareHighlightItem] = []
    for c in candidates_raw:
        # 重叠与匹配判定：同一 section 内有重叠或子串包含
        is_matched = False
        for u in user_anns:
            if u.section_id == c["section_id"]:
                c_start, c_end = c["start_offset"], c["end_offset"]
                u_start, u_end = u.start_offset, u.end_offset
                if max(c_start, u_start) < min(c_end, u_end) or c["exact"] in u.exact or u.exact in c["exact"]:
                    is_matched = True
                    break
        candidates.append(
            CompareHighlightItem(
                section_id=c["section_id"],
                exact=c["exact"],
                prefix=c["prefix"],
                suffix=c["suffix"],
                start_offset=c["start_offset"],
                end_offset=c["end_offset"],
                note=c["note"],
                color=c["color"],
                is_matched=is_matched,
            )
        )

    user_count = len(user_anns)
    ai_count = len(candidates)
    matched_count = sum(1 for c in candidates if c.is_matched)
    missed_count = ai_count - matched_count

    if user_count == 0:
        summary = f"你尚未在本章手动划线。AI 提炼出 {ai_count} 处核心概念与避坑要害，建议在阅读中自主标出重点，或点击下方采纳。"
    elif missed_count == 0:
        summary = f"太棒了！你标出的 {user_count} 处重点已完全覆盖 AI 识别的 {ai_count} 处核心要害！"
    else:
        summary = f"本章你标出了 {user_count} 处重点，与核心要害重合 {matched_count} 处；AI 建议额外关注 {missed_count} 处关键点。"

    return HighlightComparisonOut(
        user_highlight_count=user_count,
        ai_candidate_count=ai_count,
        matched_count=matched_count,
        missed_count=missed_count,
        summary=summary,
        candidates=candidates,
    )


@router.post(
    "/{document_id}/sections/{section_id}/revise",
    response_model=SectionReviseResponse,
)
async def revise_section(
    document_id: str,
    section_id: str,
    body: SectionReviseRequest,
    db: AsyncSession = Depends(get_db),
):
    """单段落手术式重写与核验（决策4）：支持核查质疑并局部替换，无需整章推倒重来。"""
    doc = await _get_doc(db, document_id)
    try:
        ensure_document_mutable(doc, action="revise")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    sec = (
        await db.scalars(
            select(Section).where(
                Section.document_id == document_id, Section.id == section_id
            )
        )
    ).first()
    if sec is None:
        raise HTTPException(status_code=404, detail="指定的段落不存在")

    if not body.apply:
        # 审校与方案生成阶段：在进入 LLM 前记录基准版本与段落哈希（TOCTOU 不跨 LLM 窗口）
        preview_version = doc.version
        preview_hash = section_content_hash(load_document_markdown(doc), sec.order_index)
        if not body.instruction.strip():
            raise HTTPException(status_code=400, detail="质疑或调整要求不能为空")
        orig_raw, result = await review_section_revision(
            db, doc, sec, body.instruction.strip()
        )
        return SectionReviseResponse(
            section_id=section_id,
            original_markdown=orig_raw,
            verification_status=result.verification_status,
            explanation=result.explanation,
            revised_markdown=result.revised_markdown,
            applied=False,
            document_version=preview_version,
            section_hash=preview_hash,
        )
    else:
        # 应用修订替换阶段
        revised_text = body.revised_markdown
        if not revised_text or not revised_text.strip():
            raise HTTPException(status_code=400, detail="修订后的正文不能为空")
        # 内容变更刷新新者胜时间戳（v0.5.8 全量体检 P1-5）：由 apply_section_revision
        # 在版本条件写入的同一事务内刷新 updated_at，冲突回滚时不落库
        try:
            new_full_md = await apply_section_revision(
                db,
                doc,
                sec,
                revised_text.strip(),
                base_version=body.base_version,
                section_hash=body.section_hash,
            )
        except ValueError as e:
            msg = str(e)
            status = 409 if ("变更" in msg or "冲突" in msg) else 400
            raise HTTPException(status_code=status, detail=msg) from e
        except Exception:
            await db.rollback()
            raise
        # 下游一致性：汇总挂在该段上的练习，供前端提示"是否重新生成本节练习"
        affected_practice = await summarize_section_practice_impact(db, document_id, section_id)
        return SectionReviseResponse(
            section_id=section_id,
            original_markdown="",
            verification_status="improved",
            explanation="修订已成功替换应用",
            revised_markdown=revised_text.strip(),
            applied=True,
            updated_full_markdown=new_full_md,
            affected_practice=affected_practice,
        )


@router.post("/{document_id}/regenerate")
async def regenerate(document_id: str, body: RegenerateRequest, db: AsyncSession = Depends(get_db)):
    doc = await _get_doc(db, document_id)
    try:
        ensure_document_mutable(doc, action="regenerate")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        await pipeline.queue_single_document(
            document_id, body.instruction, auto_highlight=body.auto_highlight
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except pipeline.ImportedDocumentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True}


@router.get("/{document_id}/knowledge-points")
async def knowledge_points(document_id: str, db: AsyncSession = Depends(get_db)):
    from app.models import KnowledgePoint
    from app.schemas.knowledge import KnowledgePointOut

    await _get_doc(db, document_id)
    kps = (
        await db.scalars(
            select(KnowledgePoint)
            .where(KnowledgePoint.document_id == document_id)
            .order_by(KnowledgePoint.created_at)
        )
    ).all()
    return [KnowledgePointOut.model_validate(k).model_dump() for k in kps]
