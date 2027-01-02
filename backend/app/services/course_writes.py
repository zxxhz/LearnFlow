"""桌面课程写操作公共辅助：幂等占位、课程/章节落盘与索引重建。"""
from __future__ import annotations

import json
import logging
import shutil
from typing import Any, Awaitable, Callable, Optional

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Course, Document, DocumentVersion, IdempotencyKey
from app.models.base import new_id, utcnow_iso
from app.services.generation.indexing import rebuild_sections
from learnflow_core.docparser import chapter_outline_points
from learnflow_core.imports import safe_filename, sha256_hex

logger = logging.getLogger(__name__)

ActionFn = Callable[
    [AsyncSession],
    Awaitable[
        tuple[dict[str, Any], int]
        | tuple[dict[str, Any], int, Optional[Callable[[], None]]]
        | tuple[
            dict[str, Any],
            int,
            Optional[Callable[[], None]],
            Optional[Callable[[], None]],
        ]
    ],
]


def canonical_digest(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256_hex(raw)


def request_id_from(request: Request) -> Optional[str]:
    raw = (
        request.headers.get("idempotency-key")
        or request.headers.get("x-request-id")
        or ""
    ).strip()
    if not raw:
        return None
    if len(raw) > 200 or any(ord(ch) < 32 for ch in raw):
        raise HTTPException(status_code=400, detail="请求 ID 无效")
    return raw


def _cached_response(row: IdempotencyKey, input_digest: str) -> JSONResponse:
    if row.input_digest != input_digest:
        raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
    if not row.response_json:
        raise HTTPException(status_code=409, detail="相同请求 ID 正在处理中，请稍后重试")
    return JSONResponse(
        json.loads(row.response_json),
        status_code=int(row.status_code or 200),
    )


async def execute_idempotent_write(
    db: AsyncSession,
    *,
    operation: str,
    request_id: Optional[str],
    input_digest: str,
    action: ActionFn,
) -> JSONResponse:
    """串行化桌面写事务并按 (operation, request_id) 保存/复用结果。"""
    rollback_cleanup: Optional[Callable[[], None]] = None
    post_commit: Optional[Callable[[], None]] = None
    await db.execute(text("BEGIN IMMEDIATE"))
    try:
        record: Optional[IdempotencyKey] = None
        if request_id:
            record = await db.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.operation == operation,
                    IdempotencyKey.request_id == request_id,
                )
            )
            if record is not None:
                try:
                    return _cached_response(record, input_digest)
                finally:
                    await db.rollback()
            record = IdempotencyKey(
                operation=operation,
                request_id=request_id,
                input_digest=input_digest,
                status_code=0,
                response_json="",
                created_at=utcnow_iso(),
            )
            db.add(record)
            await db.flush()
        result = await action(db)
        if len(result) == 2:
            payload, status_code = result
        elif len(result) == 3:
            payload, status_code, rollback_cleanup = result
        else:
            payload, status_code, rollback_cleanup, post_commit = result
        if record is not None:
            record.status_code = int(status_code)
            record.response_json = json.dumps(payload, ensure_ascii=False)
            await db.flush()
        await db.commit()
    except HTTPException:
        await db.rollback()
        if rollback_cleanup is not None:
            try:
                rollback_cleanup()
            except Exception:  # noqa: BLE001
                pass
        raise
    except Exception:
        await db.rollback()
        if rollback_cleanup is not None:
            try:
                rollback_cleanup()
            except Exception:  # noqa: BLE001
                pass
        raise
    if post_commit is not None:
        try:
            post_commit()
        except Exception:  # noqa: BLE001
            logger.warning("写操作提交后文件替换失败（数据库已提交）", exc_info=True)
    return JSONResponse(payload, status_code=status_code)


def cleanup_course_dir(course_id: str) -> None:
    shutil.rmtree(settings.courses_dir / course_id, ignore_errors=True)


def cleanup_doc_dir(course_id: str, doc_id: str) -> None:
    shutil.rmtree(settings.courses_dir / course_id / doc_id, ignore_errors=True)


def build_outline_items(chapters: list[tuple[str, str]]) -> list[dict[str, Any]]:
    return [
        {
            "index": j + 1,
            "title": title,
            "points": chapter_outline_points(content),
        }
        for j, (title, content) in enumerate(chapters)
    ]


async def create_course_with_chapters(
    db: AsyncSession,
    *,
    title: str,
    topic: str,
    level: str | None = None,
    scope: str | None = None,
    chapters: list[tuple[str, str]],
    source: str,
    originals: list[tuple[str, str]] | None = None,
) -> tuple[Course, list[Document]]:
    """使用现有 Course/Document ORM 与 current.md 存储创建课程和有序章节。"""
    course_id = new_id()
    now = utcnow_iso()
    course = Course(
        id=course_id,
        title=title,
        topic=topic,
        level=level,
        scope=scope,
        outline=json.dumps(build_outline_items(chapters), ensure_ascii=False),
        status="ready",
        course_settings="{}",
        chapter_count=len(chapters),
        created_at=now,
        updated_at=now,
    )
    db.add(course)
    await db.flush()
    docs: list[Document] = []
    try:
        for j, (ch_title, content) in enumerate(chapters):
            doc = Document(
                course_id=course.id,
                chapter_index=j + 1,
                title=ch_title,
                version=1,
                status="done",
                source=source,
                updated_at=now,
            )
            db.add(doc)
            await db.flush()
            doc_dir = settings.courses_dir / course.id / doc.id
            doc_dir.mkdir(parents=True, exist_ok=True)
            current = doc_dir / "current.md"
            current.write_text(content, encoding="utf-8")
            doc.file_path = current.relative_to(settings.data_dir).as_posix()
            versions_dir = doc_dir / "versions"
            versions_dir.mkdir(parents=True, exist_ok=True)
            version_path = versions_dir / "v1.md"
            version_path.write_text(content, encoding="utf-8")
            db.add(
                DocumentVersion(
                    document_id=doc.id,
                    version=1,
                    file_path=version_path.relative_to(settings.data_dir).as_posix(),
                    content_hash=sha256_hex(content),
                    created_at=now,
                )
            )
            await rebuild_sections(db, doc, content, 1)
            docs.append(doc)
        if originals:
            originals_dir = settings.courses_dir / course.id / "originals"
            originals_dir.mkdir(parents=True, exist_ok=True)
            for i, (name, raw_text) in enumerate(originals):
                safe = safe_filename(name)
                (originals_dir / f"{i:02d}_{safe}").write_text(raw_text, encoding="utf-8")
    except Exception:
        cleanup_course_dir(course.id)
        raise
    return course, docs


async def add_document_to_course(
    db: AsyncSession,
    course: Course,
    *,
    title: str,
    markdown: str,
    source: str = "generated",
) -> Document:
    existing = (
        await db.scalars(
            select(Document)
            .where(Document.course_id == course.id)
            .order_by(Document.chapter_index)
        )
    ).all()
    next_index = max((int(d.chapter_index) for d in existing), default=0) + 1
    now = utcnow_iso()
    doc = Document(
        course_id=course.id,
        chapter_index=next_index,
        title=title,
        version=1,
        status="done",
        source=source,
        updated_at=now,
    )
    db.add(doc)
    await db.flush()
    doc_dir = settings.courses_dir / course.id / doc.id
    try:
        doc_dir.mkdir(parents=True, exist_ok=True)
        current = doc_dir / "current.md"
        current.write_text(markdown, encoding="utf-8")
        doc.file_path = current.relative_to(settings.data_dir).as_posix()
        versions_dir = doc_dir / "versions"
        versions_dir.mkdir(parents=True, exist_ok=True)
        version_path = versions_dir / "v1.md"
        version_path.write_text(markdown, encoding="utf-8")
        db.add(
            DocumentVersion(
                document_id=doc.id,
                version=1,
                file_path=version_path.relative_to(settings.data_dir).as_posix(),
                content_hash=sha256_hex(markdown),
                created_at=now,
            )
        )
        await rebuild_sections(db, doc, markdown, 1)
    except Exception:
        cleanup_doc_dir(course.id, doc.id)
        raise
    try:
        outline = json.loads(course.outline) if course.outline else []
        if not isinstance(outline, list):
            outline = []
        outline = [o for o in outline if int(o.get("index", 0)) != next_index]
        outline.append(
            {
                "index": next_index,
                "title": title,
                "points": chapter_outline_points(markdown),
            }
        )
        course.outline = json.dumps(outline, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass
    course.chapter_count = len(existing) + 1
    course.updated_at = now
    await db.flush()
    return doc
