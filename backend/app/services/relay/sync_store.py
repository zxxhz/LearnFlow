"""桌面端同步持久化适配器（批次 5 第二轮）。

只读写本地 app.db 与 data/courses 下的正文版本文件；不读写设置、模型密钥或云端数据。
优先域：courses / documents（含正文与索引 sections）/ document_versions / annotations。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

from sqlalchemy import event, delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.docparser import parse_blocks
from learnflow_core.sync_core import (
    ALL_DOMAINS,
    DOMAIN_SPECS,
    PRIORITY_DOMAINS,
    normalize_payload,
    sha256_hex,
)
from app.core.config import settings
from app.models import (
    Annotation,
    BankAttempt,
    BankCourse,
    BankQuestion,
    Conversation,
    Course,
    Document,
    DocumentVersion,
    Exercise,
    ExerciseAttempt,
    KnowledgePoint,
    LearnerMisconception,
    LearnerProfile,
    Message,
    QuestionBank,
    Quiz,
    RevisitEvent,
    RevisitPlan,
    Section,
    SyncTombstone,
)
from app.models.base import utcnow_iso
from app.services.generation.indexing import rebuild_sections
from app.services.search import _clean, ensure_fts, sync_document_fts
from app.services.sections_text import load_document_markdown

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

_LOCAL_MODELS: dict[str, Any] = {
    "knowledge_points": KnowledgePoint,
    "quizzes": Quiz,
    "exercises": Exercise,
    "exercise_attempts": ExerciseAttempt,
    "revisit_plans": RevisitPlan,
    "revisit_events": RevisitEvent,
    "bank_courses": BankCourse,
    "question_banks": QuestionBank,
    "bank_questions": BankQuestion,
    "bank_attempts": BankAttempt,
    "conversations": Conversation,
    "messages": Message,
    "learner_profiles": LearnerProfile,
    "learner_misconceptions": LearnerMisconception,
}

_BOOL_FIELDS: dict[str, set[str]] = {
    "annotations": {"is_auto"},
    "exercises": {"is_hard_bone"},
    "exercise_attempts": {"passed", "is_doubtful", "is_revoked"},
    "revisit_plans": {"is_manual"},
    "revisit_events": {"used_hint", "used_answer", "used_history"},
    "bank_questions": {"is_favorite", "is_key", "is_slain"},
    "bank_attempts": {"passed", "is_doubtful", "is_revoked"},
    "learner_profiles": {"socratic_mode"},
}

_NULLABLE_FIELDS: dict[str, set[str]] = {
    "exercise_attempts": {"exit_code", "duration_ms", "passed"},
    "learner_misconceptions": {"resolved_at"},
    "conversations": {"annotation_id"},
}


def _validate_id(value: Any, name: str) -> str:
    token = str(value or "")
    if not _ID_RE.match(token):
        raise ValueError(f"{name} 非法标识：{token!r}")
    return token


def _loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(raw) if raw else default
    except Exception:  # noqa: BLE001
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _tombstone_kind(domain: str) -> str:
    return DOMAIN_SPECS[domain].tombstone_kind or domain.rstrip("s")


def _read_version_content(file_path: str) -> str:
    if not file_path:
        return ""
    try:
        path = (settings.data_dir / file_path).resolve()
        courses_root = settings.courses_dir.resolve()
        if not path.is_relative_to(courses_root) or not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return ""


def _publish_file(db: AsyncSession, path: Path, content: str) -> str:
    # Never change bytes referenced by the pre-transaction document or its history.
    from uuid import uuid4

    data = content.encode("utf-8")
    if path.exists() and path.read_bytes() != data:
        path = path.with_name(f"{path.stem}-{uuid4().hex}.md")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        event.listen(db.sync_session, "after_rollback", lambda _: path.unlink(missing_ok=True), once=True)
        path.write_bytes(data)
    return path.relative_to(settings.data_dir).as_posix()


def _write_version(db: AsyncSession, directory: Path, version: int, content: str) -> str:
    return _publish_file(db, directory / "versions" / f"v{version}-{sha256_hex(content)[:16]}.md", content)


def _remove_after_commit(db: AsyncSession, directory: Path) -> None:
    event.listen(db.sync_session, "after_commit", lambda _: shutil.rmtree(directory, ignore_errors=True), once=True)


async def _record_local_tombstone(
    db: AsyncSession, kind: str, object_id: str, deleted_at: str
) -> None:
    await db.execute(
        text(
            "INSERT INTO sync_tombstones (object_id, kind, deleted_at) "
            "VALUES (:oid, :kind, :at) "
            "ON CONFLICT(object_id) DO UPDATE SET deleted_at=excluded.deleted_at, kind=excluded.kind"
        ),
        {"oid": str(object_id), "kind": kind, "at": deleted_at},
    )


async def read_local_tombstones(
    db: AsyncSession, domain: str, exclude_ids: set[str]
) -> list[dict[str, str]]:
    kind = _tombstone_kind(domain)
    rows = (
        await db.execute(
            select(SyncTombstone.object_id, SyncTombstone.deleted_at).where(
                SyncTombstone.kind == kind
            )
        )
    ).all()
    out: list[dict[str, str]] = []
    for oid, deleted_at in rows:
        if str(oid) in exclude_ids:
            continue
        out.append({"entity_id": str(oid), "deleted_at": str(deleted_at or "")})
    return out


async def _export_local_model_domain(
    db: AsyncSession, domain: str
) -> dict[str, list[dict[str, Any]]]:
    model = _LOCAL_MODELS[domain]
    spec = DOMAIN_SPECS[domain]
    rows = (await db.scalars(select(model).order_by(model.id))).all()
    entities: list[dict[str, Any]] = []
    for row in rows:
        payload: dict[str, Any] = {}
        for field in spec.fields:
            value = getattr(row, field, None)
            if field in _BOOL_FIELDS.get(domain, set()) and value is not None:
                value = bool(value)
            if field in spec.json_fields and value is not None and not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False)
            payload[field] = value
        entities.append(normalize_payload(domain, payload))
    ids = {str(e["id"]) for e in entities}
    return {
        "entities": entities,
        "tombstones": await read_local_tombstones(db, domain, ids),
    }


async def export_local_snapshot(
    db: AsyncSession, domains: list[str]
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for domain in domains:
        if domain == "courses":
            rows = (await db.scalars(select(Course).order_by(Course.id))).all()
            entities = [
                normalize_payload(
                    "courses",
                    {
                        "id": c.id,
                        "title": c.title,
                        "topic": c.topic or "",
                        "level": c.level,
                        "outline": c.outline or "[]",
                        "status": c.status or "ready",
                        "course_settings": c.course_settings or "{}",
                        "scope": c.scope,
                        "chapter_count": c.chapter_count,
                        "created_at": c.created_at or "",
                        "updated_at": c.updated_at or "",
                    },
                )
                for c in rows
            ]
            ids = {e["id"] for e in entities}
            out[domain] = {
                "entities": entities,
                "tombstones": await read_local_tombstones(db, domain, ids),
            }
        elif domain == "documents":
            rows = (await db.scalars(select(Document).order_by(Document.id))).all()
            entities: list[dict[str, Any]] = []
            for doc in rows:
                content = load_document_markdown(doc)
                sections = (
                    await db.scalars(
                        select(Section)
                        .where(Section.document_id == doc.id)
                        .order_by(Section.order_index)
                    )
                ).all()
                entities.append(
                    normalize_payload(
                        "documents",
                        {
                            "id": doc.id,
                            "course_id": doc.course_id,
                            "chapter_index": int(doc.chapter_index or 0),
                            "title": doc.title,
                            "version": int(doc.version or 0),
                            "summary": doc.summary,
                            "status": doc.status or "done",
                            "source": doc.source or "generated",
                            "updated_at": doc.updated_at or "",
                            "error": doc.error,
                            "content": content,
                            "content_hash": sha256_hex(content),
                            "sections": [
                                {
                                    "id": s.id,
                                    "document_id": s.document_id,
                                    "version": int(s.version or 0),
                                    "order_index": int(s.order_index or 0),
                                    "block_type": s.block_type,
                                    "heading_path": s.heading_path or "[]",
                                    "content_hash": s.content_hash or "",
                                    "text_excerpt": s.text_excerpt or "",
                                }
                                for s in sections
                            ],
                        },
                    )
                )
            ids = {e["id"] for e in entities}
            out[domain] = {
                "entities": entities,
                "tombstones": await read_local_tombstones(db, domain, ids),
            }
        elif domain == "document_versions":
            docs = {d.id: d for d in (await db.scalars(select(Document))).all()}
            rows = (
                await db.scalars(
                    select(DocumentVersion).order_by(
                        DocumentVersion.document_id, DocumentVersion.version
                    )
                )
            ).all()
            entities = []
            seen: set[str] = set()
            for row in rows:
                if row.document_id not in docs:
                    continue
                content = _read_version_content(row.file_path or "")
                payload = normalize_payload(
                    "document_versions",
                    {
                        "id": f"{row.document_id}:{row.version}",
                        "document_id": row.document_id,
                        "version": int(row.version),
                        "content": content,
                        "content_hash": row.content_hash or sha256_hex(content),
                        "created_at": row.created_at or "",
                    },
                )
                entities.append(payload)
                seen.add(payload["id"])
            # 老库/示例数据可能没有版本行：为当前正文合成一条版本，保证首次同步不丢正文
            for doc in docs.values():
                eid = f"{doc.id}:{int(doc.version or 0)}"
                if eid in seen:
                    continue
                content = load_document_markdown(doc)
                entities.append(
                    normalize_payload(
                        "document_versions",
                        {
                            "id": eid,
                            "document_id": doc.id,
                            "version": int(doc.version or 0),
                            "content": content,
                            "content_hash": sha256_hex(content),
                            "created_at": doc.updated_at or utcnow_iso(),
                        },
                    )
                )
            out[domain] = {"entities": entities, "tombstones": []}
        elif domain == "annotations":
            rows = (await db.scalars(select(Annotation).order_by(Annotation.id))).all()
            entities = [
                normalize_payload(
                    "annotations",
                    {
                        "id": a.id,
                        "document_id": a.document_id,
                        "section_id": a.section_id,
                        "version": int(a.version or 1),
                        "exact": a.exact,
                        "prefix": a.prefix or "",
                        "suffix": a.suffix or "",
                        "start_offset": int(a.start_offset or 0),
                        "end_offset": int(a.end_offset or 0),
                        "color": a.color or "yellow",
                        "note": a.note,
                        "status": a.status or "active",
                        "is_auto": bool(a.is_auto),
                        "created_at": a.created_at or "",
                        "updated_at": a.updated_at or "",
                    },
                )
                for a in rows
            ]
            ids = {e["id"] for e in entities}
            out[domain] = {
                "entities": entities,
                "tombstones": await read_local_tombstones(db, domain, ids),
            }
        elif domain in _LOCAL_MODELS:
            out[domain] = await _export_local_model_domain(db, domain)
        else:
            out[domain] = {"entities": [], "tombstones": []}
    return out


async def apply_local_entity(
    db: AsyncSession, domain: str, payload: dict[str, Any]
) -> None:
    payload = normalize_payload(domain, payload)
    now = utcnow_iso()
    if domain == "courses":
        cid = _validate_id(payload.get("id"), "course.id")
        course = await db.get(Course, cid)
        if course is None:
            course = Course(id=cid)
            db.add(course)
        course.title = str(payload.get("title") or "")
        course.topic = str(payload.get("topic") or "")
        course.level = payload.get("level")
        course.outline = str(payload.get("outline") or "[]")
        course.status = str(payload.get("status") or "ready")
        course.course_settings = str(payload.get("course_settings") or "{}")
        course.scope = payload.get("scope")
        course.chapter_count = payload.get("chapter_count")
        course.created_at = str(payload.get("created_at") or course.created_at or now)
        course.updated_at = str(payload.get("updated_at") or now)
        await db.flush()
        return

    if domain == "documents":
        did = _validate_id(payload.get("id"), "document.id")
        cid = _validate_id(payload.get("course_id"), "document.course_id")
        version = int(payload.get("version") or 0)
        content = str(payload.get("content") or "")
        course = await db.get(Course, cid)
        if course is None:
            course = Course(
                id=cid,
                title=str(payload.get("title") or "同步课程"),
                topic="",
                outline="[]",
                status="draft",
                course_settings="{}",
                created_at=now,
                updated_at=now,
            )
            db.add(course)
            await db.flush()
        doc = await db.get(Document, did)
        if doc is None:
            doc = Document(id=did, course_id=cid)
            db.add(doc)
        doc.course_id = cid
        doc.chapter_index = int(payload.get("chapter_index") or 0)
        doc.title = str(payload.get("title") or "")
        doc.version = version
        doc.summary = payload.get("summary")
        doc.status = str(payload.get("status") or "done")
        doc.source = str(payload.get("source") or "generated")
        doc.updated_at = str(payload.get("updated_at") or now)
        doc.error = payload.get("error")
        directory = settings.courses_dir / cid / did
        version_rel = _write_version(db, directory, version, content)
        doc.file_path = _publish_file(db, directory / f"current-{sha256_hex(content)[:16]}.md", content)
        await db.flush()
        existing_version = await db.get(DocumentVersion, (did, version))
        if existing_version is None:
            db.add(
                DocumentVersion(
                    document_id=did,
                    version=version,
                    file_path=version_rel,
                    content_hash=sha256_hex(content),
                    created_at=doc.updated_at,
                )
            )
        else:
            existing_version.file_path = version_rel
            existing_version.content_hash = sha256_hex(content)
            existing_version.created_at = str(payload.get("updated_at") or existing_version.created_at)
        await db.flush()
        sections = payload.get("sections")
        if isinstance(sections, list):
            await db.execute(delete(Section).where(Section.document_id == did))
            blocks = parse_blocks(content)
            valid_ids: set[str] = set()
            fts_rows: list[tuple[str, str, str]] = []
            for idx, sec in enumerate(sections):
                sid = _validate_id(sec.get("id"), "section.id")
                valid_ids.add(sid)
                heading_path = sec.get("heading_path") or "[]"
                if not isinstance(heading_path, str):
                    heading_path = json.dumps(heading_path, ensure_ascii=False)
                row = Section(
                    id=sid,
                    document_id=did,
                    version=int(sec.get("version") or version),
                    order_index=int(sec.get("order_index") if sec.get("order_index") is not None else idx),
                    block_type=str(sec.get("block_type") or "paragraph"),
                    heading_path=heading_path,
                    content_hash=str(sec.get("content_hash") or ""),
                    text_excerpt=str(sec.get("text_excerpt") or "")[:120],
                )
                db.add(row)
                body = ""
                if idx < len(blocks):
                    body = _clean(blocks[idx].text)[:5000]
                elif sec.get("text_excerpt"):
                    body = _clean(str(sec.get("text_excerpt")))[:5000]
                heading = ""
                try:
                    parsed = json.loads(heading_path)
                    if isinstance(parsed, list):
                        heading = " > ".join(str(x) for x in parsed[-3:])
                except Exception:  # noqa: BLE001
                    heading = ""
                fts_rows.append((sid, heading, body))
            await db.flush()
            await ensure_fts(db)
            await sync_document_fts(db, did, fts_rows)
            anns = (
                await db.scalars(select(Annotation).where(Annotation.document_id == did))
            ).all()
            for ann in anns:
                ann.status = "active" if ann.section_id in valid_ids else "orphan"
            await db.flush()
        else:
            await rebuild_sections(db, doc, content, version)
        return

    if domain == "document_versions":
        did = _validate_id(payload.get("document_id"), "document_versions.document_id")
        version = int(payload.get("version") or 0)
        content = str(payload.get("content") or "")
        doc = await db.get(Document, did)
        if doc is None:
            return
        version_rel = _write_version(db, settings.courses_dir / doc.course_id / did, version, content)
        existing = await db.get(DocumentVersion, (did, version))
        if existing is None:
            db.add(
                DocumentVersion(
                    document_id=did,
                    version=version,
                    file_path=version_rel,
                    content_hash=sha256_hex(content),
                    created_at=str(payload.get("created_at") or now),
                )
            )
        else:
            existing.file_path = version_rel
            existing.content_hash = sha256_hex(content)
            existing.created_at = str(payload.get("created_at") or existing.created_at)
        await db.flush()
        return

    if domain == "annotations":
        aid = _validate_id(payload.get("id"), "annotation.id")
        did = _validate_id(payload.get("document_id"), "annotation.document_id")
        doc = await db.get(Document, did)
        if doc is None:
            return
        ann = await db.get(Annotation, aid)
        if ann is None:
            ann = Annotation(id=aid)
            db.add(ann)
        ann.document_id = did
        ann.section_id = str(payload.get("section_id") or "")
        ann.version = int(payload.get("version") or 1)
        ann.exact = str(payload.get("exact") or "")
        ann.prefix = str(payload.get("prefix") or "")
        ann.suffix = str(payload.get("suffix") or "")
        ann.start_offset = int(payload.get("start_offset") or 0)
        ann.end_offset = int(payload.get("end_offset") or 0)
        ann.color = str(payload.get("color") or "yellow")
        ann.note = payload.get("note")
        ann.status = str(payload.get("status") or "active")
        ann.is_auto = bool(payload.get("is_auto"))
        ann.created_at = str(payload.get("created_at") or ann.created_at or now)
        ann.updated_at = str(payload.get("updated_at") or now)
        await db.flush()
        return

    if domain in _LOCAL_MODELS:
        if domain == "knowledge_points":
            doc = await db.get(Document, str(payload.get("document_id") or ""))
            if doc is None:
                return
        elif domain == "exercises":
            kp_id = str(payload.get("knowledge_point_id") or "")
            if not kp_id or await db.get(KnowledgePoint, kp_id) is None:
                return
        elif domain == "exercise_attempts":
            ex = await db.get(Exercise, str(payload.get("exercise_id") or ""))
            if ex is None:
                return
        elif domain == "bank_questions":
            bank_id = str(payload.get("bank_id") or "")
            if not bank_id:
                return
            bank = await db.get(QuestionBank, bank_id)
            if bank is None:
                bank = QuestionBank(
                    id=bank_id,
                    name="同步题库",
                    source_file="",
                    question_count=0,
                    ai_prompt="",
                    bank_course_id="",
                    chapter_order=0,
                    sort_order=0,
                    document_id="",
                    created_at=now,
                    updated_at=now,
                )
                db.add(bank)
                await db.flush()
            aid = str(payload.get("id") or "")
            seq = int(payload.get("seq") or 0)
            conflict_row = (
                await db.scalars(
                    select(BankQuestion).where(
                        BankQuestion.bank_id == bank_id,
                        BankQuestion.seq == seq,
                        BankQuestion.id != aid,
                    )
                )
            ).first()
            if conflict_row is not None:
                conflict_row.seq = int(conflict_row.seq or 0) + 1000000
                await db.flush()
        elif domain == "bank_attempts":
            q = await db.get(BankQuestion, str(payload.get("question_id") or ""))
            if q is None:
                return
        elif domain == "conversations":
            ann_id = payload.get("annotation_id")
            if ann_id and await db.get(Annotation, str(ann_id)) is None:
                payload = dict(payload)
                payload["annotation_id"] = None
        elif domain == "messages":
            conv = await db.get(Conversation, str(payload.get("conversation_id") or ""))
            if conv is None:
                return
        model = _LOCAL_MODELS[domain]
        spec = DOMAIN_SPECS[domain]
        eid = str(payload.get("id") or "")
        obj = await db.get(model, eid)
        if obj is None:
            obj = model(id=eid)
            db.add(obj)
        for field in spec.fields:
            if field == "id" or field not in payload:
                continue
            value = payload.get(field)
            if field in _BOOL_FIELDS.get(domain, set()):
                value = bool(value) if value is not None else None
            if field in spec.json_fields and value is not None and not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False)
            if value is None and field not in _NULLABLE_FIELDS.get(domain, set()):
                value = ""
            setattr(obj, field, value)
        await db.flush()
        return


async def _delete_local_exercises(
    db: AsyncSession, exercise_ids: list[str], deleted_at: str
) -> None:
    if not exercise_ids:
        return
    attempts = (
        await db.scalars(
            select(ExerciseAttempt).where(ExerciseAttempt.exercise_id.in_(exercise_ids))
        )
    ).all()
    events = (
        await db.scalars(select(RevisitEvent).where(RevisitEvent.exercise_id.in_(exercise_ids)))
    ).all()
    plans = (
        await db.scalars(select(RevisitPlan).where(RevisitPlan.exercise_id.in_(exercise_ids)))
    ).all()
    if attempts:
        await db.execute(
            delete(ExerciseAttempt).where(ExerciseAttempt.exercise_id.in_(exercise_ids))
        )
    if events:
        await db.execute(delete(RevisitEvent).where(RevisitEvent.exercise_id.in_(exercise_ids)))
    if plans:
        await db.execute(delete(RevisitPlan).where(RevisitPlan.exercise_id.in_(exercise_ids)))
    await db.execute(delete(Exercise).where(Exercise.id.in_(exercise_ids)))
    for eid in exercise_ids:
        await _record_local_tombstone(db, "exercise", eid, deleted_at)
    for row in attempts:
        await _record_local_tombstone(db, "exercise_attempt", row.id, deleted_at)
    for row in events:
        await _record_local_tombstone(db, "revisit_event", row.id, deleted_at)
    for row in plans:
        await _record_local_tombstone(db, "revisit_plan", row.id, deleted_at)
    await db.flush()


async def delete_local_entity(
    db: AsyncSession, domain: str, entity_id: str, deleted_at: str
) -> None:
    kind = _tombstone_kind(domain)
    if domain == "courses":
        cid = str(entity_id)
        docs = (await db.scalars(select(Document).where(Document.course_id == cid))).all()
        doc_ids = [d.id for d in docs]
        ann_ids: list[str] = []
        kp_ids: list[str] = []
        ex_ids: list[str] = []
        quiz_ids: list[str] = []
        if doc_ids:
            anns = (
                await db.scalars(select(Annotation).where(Annotation.document_id.in_(doc_ids)))
            ).all()
            ann_ids = [a.id for a in anns]
            kps = (
                await db.scalars(select(KnowledgePoint).where(KnowledgePoint.document_id.in_(doc_ids)))
            ).all()
            kp_ids = [k.id for k in kps]
            exs = (
                await db.scalars(
                    select(Exercise).where(
                        (Exercise.document_id.in_(doc_ids))
                        | (Exercise.knowledge_point_id.in_(kp_ids) if kp_ids else False)
                    )
                )
            ).all()
            ex_ids = [e.id for e in exs]
            quizzes = (
                await db.scalars(select(Quiz).where(Quiz.document_id.in_(doc_ids)))
            ).all()
            quiz_ids = [q.id for q in quizzes]
        for aid in ann_ids:
            await _record_local_tombstone(db, "annotation", aid, deleted_at)
            conv_ids = (
                await db.scalars(select(Conversation.id).where(Conversation.annotation_id == aid))
            ).all()
            if conv_ids:
                msg_ids = (
                    await db.scalars(select(Message.id).where(Message.conversation_id.in_(conv_ids)))
                ).all()
                for mid in msg_ids:
                    await _record_local_tombstone(db, "message", str(mid), deleted_at)
                for cid_item in conv_ids:
                    await _record_local_tombstone(db, "conversation", str(cid_item), deleted_at)
                await db.execute(delete(Message).where(Message.conversation_id.in_(conv_ids)))
                await db.execute(delete(Conversation).where(Conversation.id.in_(conv_ids)))
        for kp_id in kp_ids:
            await _record_local_tombstone(db, "knowledge_point", kp_id, deleted_at)
        for quiz_id in quiz_ids:
            await _record_local_tombstone(db, "quiz", quiz_id, deleted_at)
        await _delete_local_exercises(db, ex_ids, deleted_at)
        for did in doc_ids:
            await _record_local_tombstone(db, "document", did, deleted_at)
            await db.execute(delete(Section).where(Section.document_id == did))
            await db.execute(delete(DocumentVersion).where(DocumentVersion.document_id == did))
        if doc_ids:
            await db.execute(delete(Annotation).where(Annotation.document_id.in_(doc_ids)))
            await db.execute(delete(KnowledgePoint).where(KnowledgePoint.document_id.in_(doc_ids)))
            await db.execute(delete(Quiz).where(Quiz.document_id.in_(doc_ids)))
            await db.execute(delete(Document).where(Document.id.in_(doc_ids)))
        await db.execute(delete(Course).where(Course.id == cid))
        _remove_after_commit(db, settings.courses_dir / cid)
    elif domain == "documents":
        did = str(entity_id)
        doc = await db.get(Document, did)
        if doc is not None:
            anns = (
                await db.scalars(select(Annotation).where(Annotation.document_id == did))
            ).all()
            kps = (
                await db.scalars(select(KnowledgePoint).where(KnowledgePoint.document_id == did))
            ).all()
            kp_ids = [k.id for k in kps]
            exs = (
                await db.scalars(
                    select(Exercise).where(
                        (Exercise.document_id == did)
                        | (Exercise.knowledge_point_id.in_(kp_ids) if kp_ids else False)
                    )
                )
            ).all()
            ex_ids = [e.id for e in exs]
            quizzes = (await db.scalars(select(Quiz).where(Quiz.document_id == did))).all()
            for ann in anns:
                await _record_local_tombstone(db, "annotation", ann.id, deleted_at)
                conv_ids = (
                    await db.scalars(
                        select(Conversation.id).where(Conversation.annotation_id == ann.id)
                    )
                ).all()
                if conv_ids:
                    msg_ids = (
                        await db.scalars(select(Message.id).where(Message.conversation_id.in_(conv_ids)))
                    ).all()
                    for mid in msg_ids:
                        await _record_local_tombstone(db, "message", str(mid), deleted_at)
                    for cid_item in conv_ids:
                        await _record_local_tombstone(db, "conversation", str(cid_item), deleted_at)
                    await db.execute(delete(Message).where(Message.conversation_id.in_(conv_ids)))
                    await db.execute(delete(Conversation).where(Conversation.id.in_(conv_ids)))
            for kp in kps:
                await _record_local_tombstone(db, "knowledge_point", kp.id, deleted_at)
            for q in quizzes:
                await _record_local_tombstone(db, "quiz", q.id, deleted_at)
            await _delete_local_exercises(db, ex_ids, deleted_at)
            await db.execute(delete(Annotation).where(Annotation.document_id == did))
            await db.execute(delete(KnowledgePoint).where(KnowledgePoint.document_id == did))
            await db.execute(delete(Quiz).where(Quiz.document_id == did))
            await db.execute(delete(Section).where(Section.document_id == did))
            await db.execute(delete(DocumentVersion).where(DocumentVersion.document_id == did))
            cid = doc.course_id
            await db.delete(doc)
            _remove_after_commit(db, settings.courses_dir / cid / did)
    elif domain == "annotations":
        aid = str(entity_id)
        conv_ids = (
            await db.scalars(select(Conversation.id).where(Conversation.annotation_id == aid))
        ).all()
        if conv_ids:
            msg_ids = (
                await db.scalars(select(Message.id).where(Message.conversation_id.in_(conv_ids)))
            ).all()
            for mid in msg_ids:
                await _record_local_tombstone(db, "message", str(mid), deleted_at)
            for cid_item in conv_ids:
                await _record_local_tombstone(db, "conversation", str(cid_item), deleted_at)
            await db.execute(delete(Message).where(Message.conversation_id.in_(conv_ids)))
            await db.execute(delete(Conversation).where(Conversation.id.in_(conv_ids)))
        await db.execute(delete(Annotation).where(Annotation.id == aid))
    elif domain == "knowledge_points":
        kp_id = str(entity_id)
        ex_ids = [
            str(x)
            for x in (
                await db.scalars(select(Exercise.id).where(Exercise.knowledge_point_id == kp_id))
            ).all()
        ]
        await _delete_local_exercises(db, ex_ids, deleted_at)
        await db.execute(delete(KnowledgePoint).where(KnowledgePoint.id == kp_id))
    elif domain == "quizzes":
        await db.execute(
            update(Exercise).where(Exercise.quiz_id == str(entity_id)).values(quiz_id="")
        )
        await db.execute(delete(Quiz).where(Quiz.id == str(entity_id)))
    elif domain == "exercises":
        await _delete_local_exercises(db, [str(entity_id)], deleted_at)
        return
    elif domain == "exercise_attempts":
        await db.execute(delete(ExerciseAttempt).where(ExerciseAttempt.id == str(entity_id)))
    elif domain == "revisit_plans":
        plan_id = str(entity_id)
        event_ids = [
            str(x)
            for x in (
                await db.scalars(select(RevisitEvent.id).where(RevisitEvent.plan_id == plan_id))
            ).all()
        ]
        await db.execute(delete(RevisitEvent).where(RevisitEvent.plan_id == plan_id))
        await db.execute(delete(RevisitPlan).where(RevisitPlan.id == plan_id))
        for eid in event_ids:
            await _record_local_tombstone(db, "revisit_event", eid, deleted_at)
    elif domain == "revisit_events":
        await db.execute(delete(RevisitEvent).where(RevisitEvent.id == str(entity_id)))
    elif domain == "bank_courses":
        await db.execute(
            update(QuestionBank)
            .where(QuestionBank.bank_course_id == str(entity_id))
            .values(bank_course_id="")
        )
        await db.execute(delete(BankCourse).where(BankCourse.id == str(entity_id)))
    elif domain == "question_banks":
        bank_id = str(entity_id)
        qs = (await db.scalars(select(BankQuestion).where(BankQuestion.bank_id == bank_id))).all()
        q_ids = [q.id for q in qs]
        attempts = (
            await db.scalars(select(BankAttempt).where(BankAttempt.question_id.in_(q_ids)))
            if q_ids
            else []
        )
        if q_ids:
            await db.execute(delete(BankAttempt).where(BankAttempt.question_id.in_(q_ids)))
            await db.execute(delete(BankQuestion).where(BankQuestion.id.in_(q_ids)))
        await db.execute(delete(QuestionBank).where(QuestionBank.id == bank_id))
        for qid in q_ids:
            await _record_local_tombstone(db, "bank_question", qid, deleted_at)
        for row in attempts:
            await _record_local_tombstone(db, "bank_attempt", row.id, deleted_at)
    elif domain == "bank_questions":
        qid = str(entity_id)
        attempts = (
            await db.scalars(select(BankAttempt).where(BankAttempt.question_id == qid))
        ).all()
        if attempts:
            await db.execute(delete(BankAttempt).where(BankAttempt.question_id == qid))
        await db.execute(delete(BankQuestion).where(BankQuestion.id == qid))
        for row in attempts:
            await _record_local_tombstone(db, "bank_attempt", row.id, deleted_at)
    elif domain == "bank_attempts":
        await db.execute(delete(BankAttempt).where(BankAttempt.id == str(entity_id)))
    elif domain == "conversations":
        cid = str(entity_id)
        m_ids = [
            str(x)
            for x in (
                await db.scalars(select(Message.id).where(Message.conversation_id == cid))
            ).all()
        ]
        await db.execute(delete(Message).where(Message.conversation_id == cid))
        await db.execute(delete(Conversation).where(Conversation.id == cid))
        for mid in m_ids:
            await _record_local_tombstone(db, "message", mid, deleted_at)
    elif domain == "messages":
        await db.execute(delete(Message).where(Message.id == str(entity_id)))
    elif domain == "learner_profiles":
        await db.execute(delete(LearnerProfile).where(LearnerProfile.id == str(entity_id)))
    elif domain == "learner_misconceptions":
        await db.execute(
            delete(LearnerMisconception).where(LearnerMisconception.id == str(entity_id))
        )
    await _record_local_tombstone(db, kind, str(entity_id), deleted_at)
    await db.flush()
