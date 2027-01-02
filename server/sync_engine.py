"""云端双向同步引擎（批次 5 第二轮）。

通过设备专用同步协议（/ws/relay 的 sync_request/sync_response）执行：
- 按域白名单导出/落库；课程、正文版本、批注与索引优先；
- 三方基准/摘要/修订、冲突保留与显式处理、墓碑、操作幂等、设备游标；
- 所有数据落在当前租户 learnflow.db 与 files/，不读写设置/凭据。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.docparser import parse_blocks
from learnflow_core.sync_core import (
    ALL_DOMAINS,
    DOMAIN_SPECS,
    PRIORITY_DOMAINS,
    SyncValidationError,
    base_marker_from_entry,
    canonical_json,
    converge_bank_questions,
    converge_conversations,
    converge_learner_misconceptions,
    dedup_attempts,
    entity_id_for,
    entry_from_base_marker,
    entry_from_payload,
    merge_entity,
    normalize_payload,
    normalize_sync_snapshot,
    matches_snapshot,
    resolve_conflict_payload,
    sha256_hex,
    validate_domains,
)
from server.admin_db import admin_db, now_iso
from server.course_store import (
    _write_version_file,
    cleanup_course_dir,
    index_document,
    read_document_markdown,
)
from server.workspace import ServerLearningWorkspace

logger = logging.getLogger("server.sync_engine")

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_CLEAN_FENCE_RE = re.compile(r"```[\w+-]*\s*|\s*```")
_CLEAN_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+")
_CLEAN_QUOTE_RE = re.compile(r"(?m)^>\s+")
_CLEAN_MD_RE = re.compile(r"\*\*|__|`|~~|\$\$?")
_CLEAN_WS_RE = re.compile(r"\s+")


class SyncError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = bool(retryable)
        self.status = int(status)


def _clean_text(raw: str) -> str:
    s = raw or ""
    s = _CLEAN_FENCE_RE.sub(" ", s)
    s = _CLEAN_HEADING_RE.sub("", s)
    s = _CLEAN_QUOTE_RE.sub(" ", s)
    s = _CLEAN_MD_RE.sub("", s)
    return _CLEAN_WS_RE.sub(" ", s).strip()


def _validate_id(value: Any, name: str) -> str:
    token = str(value or "")
    if not _ID_RE.match(token):
        raise SyncValidationError(f"{name} 非法标识：{token!r}", code="SYNC_INVALID_ENTITY")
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


def _entry_json(entry: Optional[dict[str, Any]]) -> str:
    return json.dumps(entry, ensure_ascii=False)


def _load_entry(raw: Any) -> Optional[dict[str, Any]]:
    if raw is None or raw == "":
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, dict) else None


def _tombstone_kind(domain: str) -> str:
    return DOMAIN_SPECS[domain].tombstone_kind or domain.rstrip("s")


_DOMAIN_TABLES: dict[str, str] = {
    "knowledge_points": "knowledge_points",
    "quizzes": "quizzes",
    "exercises": "exercises",
    "exercise_attempts": "exercise_attempts",
    "revisit_plans": "revisit_plans",
    "revisit_events": "revisit_events",
    "bank_courses": "bank_courses",
    "question_banks": "question_banks",
    "bank_questions": "bank_questions",
    "bank_attempts": "bank_attempts",
    "conversations": "conversations",
    "messages": "messages",
    "learner_profiles": "learner_profiles",
    "learner_misconceptions": "learner_misconceptions",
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


def _coerce_payload_value(domain: str, field: str, value: Any) -> Any:
    if value is None:
        return None
    if field in _BOOL_FIELDS.get(domain, set()):
        return 1 if bool(value) else 0
    spec = DOMAIN_SPECS[domain]
    if field in spec.json_fields:
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)
    return value


async def _apply_simple_entity(
    db: AsyncSession, domain: str, payload: dict[str, Any]
) -> None:
    table = _DOMAIN_TABLES[domain]
    spec = DOMAIN_SPECS[domain]
    cols: list[str] = []
    values: dict[str, Any] = {}
    for field in spec.fields:
        if field not in payload:
            continue
        value = payload.get(field)
        if value is None and field not in _NULLABLE_FIELDS.get(domain, set()):
            value = ""
        cols.append(field)
        values[field] = _coerce_payload_value(domain, field, value)
    if "id" not in cols:
        cols.insert(0, "id")
        values["id"] = str(payload.get("id") or "")
    col_sql = ", ".join(cols)
    val_sql = ", ".join(f":{c}" for c in cols)
    update_cols = [c for c in cols if c != "id"]
    if update_cols:
        update_sql = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
        sql = (
            f"INSERT INTO {table} ({col_sql}) VALUES ({val_sql}) "
            f"ON CONFLICT(id) DO UPDATE SET {update_sql}"
        )
    else:
        sql = f"INSERT OR IGNORE INTO {table} ({col_sql}) VALUES ({val_sql})"
    await db.execute(text(sql), values)


async def _row_exists(db: AsyncSession, table: str, entity_id: str) -> bool:
    row = (await db.execute(text(f"SELECT 1 FROM {table} WHERE id = :id"), {"id": entity_id})).first()
    return row is not None


async def _is_tombstoned(db: AsyncSession, kind: str, entity_id: str) -> bool:
    row = (
        await db.execute(
            text("SELECT 1 FROM tombstones WHERE entity_type = :k AND entity_id = :id"),
            {"k": kind, "id": entity_id},
        )
    ).first()
    return row is not None


async def _record_tombstone(db: AsyncSession, kind: str, entity_id: str, deleted_at: str) -> None:
    await db.execute(
        text(
            "INSERT INTO tombstones (entity_type, entity_id, deleted_at) "
            "VALUES (:k, :id, :at) ON CONFLICT(entity_type, entity_id) "
            "DO UPDATE SET deleted_at = excluded.deleted_at"
        ),
        {"k": kind, "id": str(entity_id), "at": deleted_at},
    )


def _public_conflict(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "domain": str(row["domain"]),
        "entity_id": str(row["entity_id"]),
        "kind": str(row["kind"] or "fields"),
        "status": str(row["status"] or "open"),
        "local": _load_entry(row["local_json"]),
        "remote": _load_entry(row["remote_json"]),
        "base": _load_entry(row["base_json"]),
        "base_revision": str(row["base_revision"] or ""),
        "local_revision": str(row["local_revision"] or ""),
        "remote_revision": str(row["remote_revision"] or ""),
        "resolution": str(row["resolution"] or ""),
        "created_at": str(row["created_at"] or ""),
        "resolved_at": row["resolved_at"],
        "resolved_revision": str(row["resolved_revision"] or ""),
    }


# ----------------------------------------------------
# 读取快照（白名单字段，不包含设置/凭据）
# ----------------------------------------------------
async def _read_tombstones(
    db: AsyncSession, domain: str, exclude_ids: set[str]
) -> list[dict[str, str]]:
    kind = _tombstone_kind(domain)
    rows = (
        await db.execute(
            text("SELECT entity_id, deleted_at FROM tombstones WHERE entity_type = :k"),
            {"k": kind},
        )
    ).mappings().all()
    out: list[dict[str, str]] = []
    for row in rows:
        eid = str(row["entity_id"])
        if eid in exclude_ids:
            continue
        out.append({"entity_id": eid, "deleted_at": str(row["deleted_at"] or "")})
    return out


async def read_snapshot(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    domains: list[str],
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for domain in domains:
        if domain == "courses":
            rows = (
                await db.execute(text("SELECT * FROM courses ORDER BY id"))
            ).mappings().all()
            entities = [
                normalize_payload(
                    "courses",
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "topic": r["topic"] or "",
                        "level": r.get("level"),
                        "outline": r.get("outline") or "[]",
                        "status": r.get("status") or "ready",
                        "course_settings": r.get("course_settings") or "{}",
                        "scope": r.get("scope"),
                        "chapter_count": r.get("chapter_count"),
                        "created_at": r.get("created_at") or "",
                        "updated_at": r.get("updated_at") or "",
                    },
                )
                for r in rows
            ]
            ids = {entity_id_for(domain, e) for e in entities}
            out[domain] = {
                "entities": entities,
                "tombstones": await _read_tombstones(db, domain, ids),
            }
        elif domain == "documents":
            rows = (
                await db.execute(text("SELECT * FROM documents ORDER BY id"))
            ).mappings().all()
            entities: list[dict[str, Any]] = []
            for r in rows:
                markdown = await read_document_markdown(workspace, db, r)
                sec_rows = (
                    await db.execute(
                        text(
                            "SELECT * FROM sections WHERE document_id = :id "
                            "ORDER BY order_index ASC"
                        ),
                        {"id": r["id"]},
                    )
                ).mappings().all()
                sections = [
                    {
                        "id": s["id"],
                        "document_id": s["document_id"],
                        "version": int(s["version"]),
                        "order_index": int(s["order_index"]),
                        "block_type": s["block_type"],
                        "heading_path": s.get("heading_path") or "[]",
                        "content_hash": s.get("content_hash") or "",
                        "text_excerpt": s.get("text_excerpt") or "",
                    }
                    for s in sec_rows
                ]
                entities.append(
                    normalize_payload(
                        "documents",
                        {
                            "id": r["id"],
                            "course_id": r["course_id"],
                            "chapter_index": int(r["chapter_index"] or 0),
                            "title": r["title"],
                            "version": int(r["version"] or 0),
                            "summary": r.get("summary"),
                            "status": r.get("status") or "done",
                            "source": r.get("source") or "generated",
                            "updated_at": r.get("updated_at") or "",
                            "error": r.get("error"),
                            "content": markdown,
                            "content_hash": sha256_hex(markdown),
                            "sections": sections,
                        },
                    )
                )
            ids = {entity_id_for(domain, e) for e in entities}
            out[domain] = {
                "entities": entities,
                "tombstones": await _read_tombstones(db, domain, ids),
            }
        elif domain == "document_versions":
            rows = (
                await db.execute(
                    text(
                        "SELECT dv.* FROM document_versions dv "
                        "JOIN documents d ON d.id = dv.document_id ORDER BY dv.document_id, dv.version"
                    )
                )
            ).mappings().all()
            entities = []
            for r in rows:
                content = ""
                try:
                    path = workspace.resolve_file(str(r["file_path"]))
                    if path.is_file():
                        content = path.read_text(encoding="utf-8")
                except Exception:  # noqa: BLE001
                    content = ""
                entities.append(
                    normalize_payload(
                        "document_versions",
                        {
                            "id": f"{r['document_id']}:{r['version']}",
                            "document_id": r["document_id"],
                            "version": int(r["version"]),
                            "content": content,
                            "content_hash": r.get("content_hash") or sha256_hex(content),
                            "created_at": r.get("created_at") or "",
                        },
                    )
                )
            out[domain] = {"entities": entities, "tombstones": []}
        elif domain == "annotations":
            rows = (
                await db.execute(text("SELECT * FROM annotations ORDER BY id"))
            ).mappings().all()
            entities = [
                normalize_payload(
                    "annotations",
                    {
                        "id": r["id"],
                        "document_id": r["document_id"],
                        "section_id": r["section_id"],
                        "version": int(r["version"] or 1),
                        "exact": r["exact"],
                        "prefix": r.get("prefix") or "",
                        "suffix": r.get("suffix") or "",
                        "start_offset": int(r.get("start_offset") or 0),
                        "end_offset": int(r.get("end_offset") or 0),
                        "color": r.get("color") or "yellow",
                        "note": r.get("note"),
                        "status": r.get("status") or "active",
                        "is_auto": bool(r.get("is_auto")),
                        "created_at": r.get("created_at") or "",
                        "updated_at": r.get("updated_at") or "",
                    },
                )
                for r in rows
            ]
            ids = {entity_id_for(domain, e) for e in entities}
            out[domain] = {
                "entities": entities,
                "tombstones": await _read_tombstones(db, domain, ids),
            }
        elif domain in _DOMAIN_TABLES:
            table = _DOMAIN_TABLES[domain]
            spec = DOMAIN_SPECS[domain]
            rows = (
                await db.execute(text(f"SELECT * FROM {table} ORDER BY id"))
            ).mappings().all()
            entities: list[dict[str, Any]] = []
            for r in rows:
                keys = set(r.keys())
                payload: dict[str, Any] = {}
                for field in spec.fields:
                    if field in keys:
                        value = r.get(field)
                    elif field == "evidence_sources":
                        value = "[]"
                    else:
                        value = None
                    if field in _BOOL_FIELDS.get(domain, set()) and value is not None:
                        value = bool(int(value)) if not isinstance(value, bool) else value
                    if field in spec.json_fields and value is not None and not isinstance(value, str):
                        value = json.dumps(value, ensure_ascii=False)
                    payload[field] = value
                entities.append(normalize_payload(domain, payload))
            ids = {entity_id_for(domain, e) for e in entities}
            out[domain] = {
                "entities": entities,
                "tombstones": await _read_tombstones(db, domain, ids),
            }
        else:
            out[domain] = {"entities": [], "tombstones": []}
    return out


# ----------------------------------------------------
# 落库（服务端租户库 + 受管文件）
# ----------------------------------------------------
async def apply_entity(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    domain: str,
    payload: dict[str, Any],
) -> None:
    payload = normalize_payload(domain, payload)
    now = now_iso()
    if domain == "courses":
        cid = _validate_id(payload.get("id"), "course.id")
        await db.execute(
            text(
                "INSERT INTO courses "
                "(id, title, topic, level, outline, status, course_settings, scope, "
                " chapter_count, created_at, updated_at) "
                "VALUES (:id, :title, :topic, :level, :outline, :status, :settings, :scope, "
                "        :count, :created, :updated) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, topic=excluded.topic, "
                " level=excluded.level, outline=excluded.outline, status=excluded.status, "
                " course_settings=excluded.course_settings, scope=excluded.scope, "
                " chapter_count=excluded.chapter_count, updated_at=excluded.updated_at"
            ),
            {
                "id": cid,
                "title": str(payload.get("title") or ""),
                "topic": str(payload.get("topic") or ""),
                "level": payload.get("level"),
                "outline": str(payload.get("outline") or "[]"),
                "status": str(payload.get("status") or "ready"),
                "settings": str(payload.get("course_settings") or "{}"),
                "scope": payload.get("scope"),
                "count": payload.get("chapter_count"),
                "created": str(payload.get("created_at") or now),
                "updated": str(payload.get("updated_at") or now),
            },
        )
        return

    if domain == "documents":
        did = _validate_id(payload.get("id"), "document.id")
        cid = _validate_id(payload.get("course_id"), "document.course_id")
        version = int(payload.get("version") or 0)
        content = str(payload.get("content") or "")
        content_hash = sha256_hex(content)
        now_value = str(payload.get("updated_at") or now)
        course_row = (
            await db.execute(text("SELECT id FROM courses WHERE id = :id"), {"id": cid})
        ).first()
        if course_row is None:
            await db.execute(
                text(
                    "INSERT INTO courses "
                    "(id, title, topic, level, outline, status, course_settings, scope, "
                    " chapter_count, created_at, updated_at) "
                    "VALUES (:id, :title, :topic, NULL, '[]', 'draft', '{}', NULL, 1, :now, :now)"
                ),
                {"id": cid, "title": str(payload.get("title") or "同步课程"), "topic": "", "now": now_value},
            )
        rel_path, _ = _write_version_file(workspace, cid, did, version, content, db=db)
        await db.execute(
            text(
                "INSERT INTO documents "
                "(id, course_id, chapter_index, title, version, file_path, summary, status, "
                " source, updated_at, error) "
                "VALUES (:id, :course_id, :chapter_index, :title, :version, :file_path, :summary, "
                "        :status, :source, :updated_at, :error) "
                "ON CONFLICT(id) DO UPDATE SET course_id=excluded.course_id, "
                " chapter_index=excluded.chapter_index, title=excluded.title, "
                " version=excluded.version, file_path=excluded.file_path, "
                " summary=excluded.summary, status=excluded.status, source=excluded.source, "
                " updated_at=excluded.updated_at, error=excluded.error"
            ),
            {
                "id": did,
                "course_id": cid,
                "chapter_index": int(payload.get("chapter_index") or 0),
                "title": str(payload.get("title") or ""),
                "version": version,
                "file_path": rel_path,
                "summary": payload.get("summary"),
                "status": str(payload.get("status") or "done"),
                "source": str(payload.get("source") or "generated"),
                "updated_at": now_value,
                "error": payload.get("error"),
            },
        )
        await db.execute(
            text(
                "INSERT INTO document_versions "
                "(document_id, version, file_path, content_hash, created_at) "
                "VALUES (:doc_id, :version, :file_path, :content_hash, :created_at) "
                "ON CONFLICT(document_id, version) DO UPDATE SET "
                " file_path=excluded.file_path, content_hash=excluded.content_hash"
            ),
            {
                "doc_id": did,
                "version": version,
                "file_path": rel_path,
                "content_hash": content_hash,
                "created_at": now_value,
            },
        )
        sections = payload.get("sections")
        if isinstance(sections, list):
            await db.execute(text("DELETE FROM sections WHERE document_id = :id"), {"id": did})
            await db.execute(text("DELETE FROM fts_sections WHERE document_id = :id"), {"id": did})
            blocks = parse_blocks(content)
            valid_ids: set[str] = set()
            for idx, sec in enumerate(sections):
                sid = _validate_id(sec.get("id"), "section.id")
                valid_ids.add(sid)
                heading_path = sec.get("heading_path") or "[]"
                if not isinstance(heading_path, str):
                    heading_path = canonical_json(heading_path)
                await db.execute(
                    text(
                        "INSERT INTO sections "
                        "(id, document_id, version, order_index, block_type, heading_path, "
                        " content_hash, text_excerpt) "
                        "VALUES (:id, :doc_id, :version, :order_index, :block_type, "
                        "        :heading_path, :content_hash, :text_excerpt)"
                    ),
                    {
                        "id": sid,
                        "doc_id": did,
                        "version": int(sec.get("version") or version),
                        "order_index": int(sec.get("order_index") if sec.get("order_index") is not None else idx),
                        "block_type": str(sec.get("block_type") or "paragraph"),
                        "heading_path": heading_path,
                        "content_hash": str(sec.get("content_hash") or ""),
                        "text_excerpt": str(sec.get("text_excerpt") or "")[:120],
                    },
                )
                body = ""
                if idx < len(blocks):
                    body = _clean_text(blocks[idx].text)[:5000]
                elif sec.get("text_excerpt"):
                    body = _clean_text(str(sec.get("text_excerpt")))[:5000]
                heading = ""
                try:
                    parsed_heading = json.loads(heading_path)
                    if isinstance(parsed_heading, list):
                        heading = " > ".join(str(x) for x in parsed_heading[-3:])
                except Exception:  # noqa: BLE001
                    heading = ""
                await db.execute(
                    text(
                        "INSERT INTO fts_sections (document_id, section_id, heading, body) "
                        "VALUES (:doc_id, :section_id, :heading, :body)"
                    ),
                    {"doc_id": did, "section_id": sid, "heading": heading, "body": body},
                )
            anns = (
                await db.execute(
                    text("SELECT id, section_id, status FROM annotations WHERE document_id = :id"),
                    {"id": did},
                )
            ).mappings().all()
            for ann in anns:
                new_status = "active" if ann["section_id"] in valid_ids else "orphan"
                if ann["status"] != new_status:
                    await db.execute(
                        text("UPDATE annotations SET status = :status WHERE id = :id"),
                        {"status": new_status, "id": ann["id"]},
                    )
        else:
            await index_document(db, did, version, content)
        return

    if domain == "document_versions":
        did = _validate_id(payload.get("document_id"), "document_versions.document_id")
        version = int(payload.get("version") or 0)
        content = str(payload.get("content") or "")
        doc_row = (
            await db.execute(text("SELECT course_id FROM documents WHERE id = :id"), {"id": did})
        ).mappings().first()
        if doc_row is None:
            return
        cid = _validate_id(doc_row["course_id"], "document.course_id")
        rel_path, _ = _write_version_file(workspace, cid, did, version, content, db=db)
        await db.execute(
            text(
                "INSERT INTO document_versions "
                "(document_id, version, file_path, content_hash, created_at) "
                "VALUES (:doc_id, :version, :file_path, :content_hash, :created_at) "
                "ON CONFLICT(document_id, version) DO UPDATE SET "
                " file_path=excluded.file_path, content_hash=excluded.content_hash"
            ),
            {
                "doc_id": did,
                "version": version,
                "file_path": rel_path,
                "content_hash": sha256_hex(content),
                "created_at": str(payload.get("created_at") or now),
            },
        )
        return

    if domain == "annotations":
        aid = _validate_id(payload.get("id"), "annotation.id")
        did = _validate_id(payload.get("document_id"), "annotation.document_id")
        doc_row = (
            await db.execute(text("SELECT 1 FROM documents WHERE id = :id"), {"id": did})
        ).first()
        if doc_row is None:
            return
        await db.execute(
            text(
                "INSERT INTO annotations "
                "(id, document_id, section_id, version, exact, prefix, suffix, "
                " start_offset, end_offset, color, note, status, is_auto, created_at, updated_at) "
                "VALUES (:id, :doc_id, :section_id, :version, :exact, :prefix, :suffix, "
                "        :start_offset, :end_offset, :color, :note, :status, :is_auto, "
                "        :created_at, :updated_at) "
                "ON CONFLICT(id) DO UPDATE SET document_id=excluded.document_id, "
                " section_id=excluded.section_id, version=excluded.version, exact=excluded.exact, "
                " prefix=excluded.prefix, suffix=excluded.suffix, "
                " start_offset=excluded.start_offset, end_offset=excluded.end_offset, "
                " color=excluded.color, note=excluded.note, status=excluded.status, "
                " is_auto=excluded.is_auto, updated_at=excluded.updated_at"
            ),
            {
                "id": aid,
                "doc_id": did,
                "section_id": str(payload.get("section_id") or ""),
                "version": int(payload.get("version") or 1),
                "exact": str(payload.get("exact") or ""),
                "prefix": str(payload.get("prefix") or ""),
                "suffix": str(payload.get("suffix") or ""),
                "start_offset": int(payload.get("start_offset") or 0),
                "end_offset": int(payload.get("end_offset") or 0),
                "color": str(payload.get("color") or "yellow"),
                "note": payload.get("note"),
                "status": str(payload.get("status") or "active"),
                "is_auto": 1 if payload.get("is_auto") else 0,
                "created_at": str(payload.get("created_at") or now),
                "updated_at": str(payload.get("updated_at") or now),
            },
        )
        return

    if domain in _DOMAIN_TABLES:
        if domain == "knowledge_points":
            if not await _row_exists(db, "documents", str(payload.get("document_id") or "")):
                return
        elif domain == "exercises":
            kp_id = str(payload.get("knowledge_point_id") or "")
            if not kp_id or not await _row_exists(db, "knowledge_points", kp_id):
                return
        elif domain == "exercise_attempts":
            if not await _row_exists(db, "exercises", str(payload.get("exercise_id") or "")):
                return
        elif domain == "bank_questions":
            bank_id = str(payload.get("bank_id") or "")
            if not bank_id:
                return
            if not await _row_exists(db, "question_banks", bank_id):
                if await _is_tombstoned(db, "bank", bank_id):
                    return
                await db.execute(
                    text(
                        "INSERT OR IGNORE INTO question_banks "
                        "(id, name, source_file, question_count, ai_prompt, bank_course_id, "
                        " chapter_order, sort_order, document_id, created_at, updated_at) "
                        "VALUES (:id, :name, '', 0, '', '', 0, 0, '', :now, :now)"
                    ),
                    {"id": bank_id, "name": "同步题库", "now": now},
                )
        elif domain == "bank_attempts":
            if not await _row_exists(db, "bank_questions", str(payload.get("question_id") or "")):
                return
        elif domain == "conversations":
            ann_id = payload.get("annotation_id")
            if ann_id and not await _row_exists(db, "annotations", str(ann_id)):
                payload = dict(payload)
                payload["annotation_id"] = None
        elif domain == "messages":
            if not await _row_exists(db, "conversations", str(payload.get("conversation_id") or "")):
                return
        await _apply_simple_entity(db, domain, payload)
        return


async def _delete_exercises_server(
    db: AsyncSession, exercise_ids: list[str], deleted_at: str
) -> None:
    if not exercise_ids:
        return
    placeholders = ",".join(f":e{i}" for i in range(len(exercise_ids)))
    params = {f"e{i}": eid for i, eid in enumerate(exercise_ids)}
    attempt_ids = [
        str(x)
        for x in (
            await db.execute(
                text(f"SELECT id FROM exercise_attempts WHERE exercise_id IN ({placeholders})"),
                params,
            )
        ).scalars().all()
    ]
    event_ids = [
        str(x)
        for x in (
            await db.execute(
                text(f"SELECT id FROM revisit_events WHERE exercise_id IN ({placeholders})"),
                params,
            )
        ).scalars().all()
    ]
    plan_ids = [
        str(x)
        for x in (
            await db.execute(
                text(f"SELECT id FROM revisit_plans WHERE exercise_id IN ({placeholders})"),
                params,
            )
        ).scalars().all()
    ]
    await db.execute(
        text(f"DELETE FROM exercise_attempts WHERE exercise_id IN ({placeholders})"), params
    )
    await db.execute(
        text(f"DELETE FROM revisit_events WHERE exercise_id IN ({placeholders})"), params
    )
    await db.execute(
        text(f"DELETE FROM revisit_plans WHERE exercise_id IN ({placeholders})"), params
    )
    await db.execute(text(f"DELETE FROM exercises WHERE id IN ({placeholders})"), params)
    for eid in exercise_ids:
        await _record_tombstone(db, "exercise", eid, deleted_at)
    for aid in attempt_ids:
        await _record_tombstone(db, "exercise_attempt", aid, deleted_at)
    for rid in event_ids:
        await _record_tombstone(db, "revisit_event", rid, deleted_at)
    for pid in plan_ids:
        await _record_tombstone(db, "revisit_plan", pid, deleted_at)


async def delete_entity(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    domain: str,
    entity_id: str,
    deleted_at: str,
) -> None:
    kind = _tombstone_kind(domain)
    if domain == "courses":
        cid = str(entity_id)
        doc_ids = [
            str(x)
            for x in (
                await db.execute(text("SELECT id FROM documents WHERE course_id = :cid"), {"cid": cid})
            ).scalars().all()
        ]
        ann_ids: list[str] = []
        kp_ids: list[str] = []
        ex_ids: list[str] = []
        quiz_ids: list[str] = []
        if doc_ids:
            placeholders = ",".join(f":d{i}" for i in range(len(doc_ids)))
            dparams = {f"d{i}": d for i, d in enumerate(doc_ids)}
            ann_ids = [
                str(x)
                for x in (
                    await db.execute(
                        text(f"SELECT id FROM annotations WHERE document_id IN ({placeholders})"),
                        dparams,
                    )
                ).scalars().all()
            ]
            kp_ids = [
                str(x)
                for x in (
                    await db.execute(
                        text(f"SELECT id FROM knowledge_points WHERE document_id IN ({placeholders})"),
                        dparams,
                    )
                ).scalars().all()
            ]
            ex_ids = [
                str(x)
                for x in (
                    await db.execute(
                        text(f"SELECT id FROM exercises WHERE document_id IN ({placeholders})"),
                        dparams,
                    )
                ).scalars().all()
            ]
            quiz_ids = [
                str(x)
                for x in (
                    await db.execute(
                        text(f"SELECT id FROM quizzes WHERE document_id IN ({placeholders})"),
                        dparams,
                    )
                ).scalars().all()
            ]
        if ann_ids:
            ann_ph = ",".join(f":a{i}" for i in range(len(ann_ids)))
            aparams = {f"a{i}": a for i, a in enumerate(ann_ids)}
            conv_ids = [
                str(x)
                for x in (
                    await db.execute(
                        text(f"SELECT id FROM conversations WHERE annotation_id IN ({ann_ph})"),
                        aparams,
                    )
                ).scalars().all()
            ]
            if conv_ids:
                conv_ph = ",".join(f":cv{i}" for i in range(len(conv_ids)))
                cvparams = {f"cv{i}": c for i, c in enumerate(conv_ids)}
                msg_ids = [
                    str(x)
                    for x in (
                        await db.execute(
                            text(f"SELECT id FROM messages WHERE conversation_id IN ({conv_ph})"),
                            cvparams,
                        )
                    ).scalars().all()
                ]
                for mid in msg_ids:
                    await _record_tombstone(db, "message", mid, deleted_at)
                for cvid in conv_ids:
                    await _record_tombstone(db, "conversation", cvid, deleted_at)
                await db.execute(
                    text(f"DELETE FROM messages WHERE conversation_id IN ({conv_ph})"), cvparams
                )
                await db.execute(
                    text(f"DELETE FROM conversations WHERE id IN ({conv_ph})"), cvparams
                )
        for ann_id in ann_ids:
            await _record_tombstone(db, "annotation", ann_id, deleted_at)
        for kp_id in kp_ids:
            await _record_tombstone(db, "knowledge_point", kp_id, deleted_at)
        for quiz_id in quiz_ids:
            await _record_tombstone(db, "quiz", quiz_id, deleted_at)
        await _delete_exercises_server(db, ex_ids, deleted_at)
        for doc_id in doc_ids:
            await _record_tombstone(db, "document", doc_id, deleted_at)
        await db.execute(text("DELETE FROM courses WHERE id = :id"), {"id": cid})
        cleanup_course_dir(workspace, cid)
    elif domain == "documents":
        did = str(entity_id)
        doc_row = (
            await db.execute(text("SELECT course_id FROM documents WHERE id = :id"), {"id": did})
        ).mappings().first()
        if doc_row is not None:
            ann_rows = (
                await db.execute(
                    text("SELECT id FROM annotations WHERE document_id = :id"), {"id": did}
                )
            ).scalars().all()
            kp_rows = (
                await db.execute(
                    text("SELECT id FROM knowledge_points WHERE document_id = :id"), {"id": did}
                )
            ).scalars().all()
            ex_rows = (
                await db.execute(
                    text("SELECT id FROM exercises WHERE document_id = :id"), {"id": did}
                )
            ).scalars().all()
            quiz_rows = (
                await db.execute(
                    text("SELECT id FROM quizzes WHERE document_id = :id"), {"id": did}
                )
            ).scalars().all()
            ann_id_list = [str(a) for a in ann_rows]
            if ann_id_list:
                ann_ph = ",".join(f":a{i}" for i in range(len(ann_id_list)))
                aparams = {f"a{i}": a for i, a in enumerate(ann_id_list)}
                conv_ids = [
                    str(x)
                    for x in (
                        await db.execute(
                            text(f"SELECT id FROM conversations WHERE annotation_id IN ({ann_ph})"),
                            aparams,
                        )
                    ).scalars().all()
                ]
                if conv_ids:
                    conv_ph = ",".join(f":cv{i}" for i in range(len(conv_ids)))
                    cvparams = {f"cv{i}": c for i, c in enumerate(conv_ids)}
                    msg_ids = [
                        str(x)
                        for x in (
                            await db.execute(
                                text(f"SELECT id FROM messages WHERE conversation_id IN ({conv_ph})"),
                                cvparams,
                            )
                        ).scalars().all()
                    ]
                    for mid in msg_ids:
                        await _record_tombstone(db, "message", mid, deleted_at)
                    for cvid in conv_ids:
                        await _record_tombstone(db, "conversation", cvid, deleted_at)
                    await db.execute(
                        text(f"DELETE FROM messages WHERE conversation_id IN ({conv_ph})"), cvparams
                    )
                    await db.execute(
                        text(f"DELETE FROM conversations WHERE id IN ({conv_ph})"), cvparams
                    )
            for ann_id in ann_rows:
                await _record_tombstone(db, "annotation", str(ann_id), deleted_at)
            for kp_id in kp_rows:
                await _record_tombstone(db, "knowledge_point", str(kp_id), deleted_at)
            for quiz_id in quiz_rows:
                await _record_tombstone(db, "quiz", str(quiz_id), deleted_at)
            await _delete_exercises_server(db, [str(x) for x in ex_rows], deleted_at)
            await db.execute(text("DELETE FROM documents WHERE id = :id"), {"id": did})
            try:
                import shutil

                doc_dir = workspace.resolve_file(f"courses/{doc_row['course_id']}/{did}")
                from sqlalchemy import event
                event.listen(db.sync_session, "after_commit", lambda _: shutil.rmtree(doc_dir, ignore_errors=True), once=True)
            except Exception:  # noqa: BLE001
                pass
    elif domain == "annotations":
        aid = str(entity_id)
        conv_ids = [
            str(x)
            for x in (
                await db.execute(
                    text("SELECT id FROM conversations WHERE annotation_id = :aid"),
                    {"aid": aid},
                )
            ).scalars().all()
        ]
        if conv_ids:
            conv_ph = ",".join(f":cv{i}" for i in range(len(conv_ids)))
            cvparams = {f"cv{i}": c for i, c in enumerate(conv_ids)}
            msg_ids = [
                str(x)
                for x in (
                    await db.execute(
                        text(f"SELECT id FROM messages WHERE conversation_id IN ({conv_ph})"),
                        cvparams,
                    )
                ).scalars().all()
            ]
            for mid in msg_ids:
                await _record_tombstone(db, "message", mid, deleted_at)
            for cvid in conv_ids:
                await _record_tombstone(db, "conversation", cvid, deleted_at)
            await db.execute(
                text(f"DELETE FROM messages WHERE conversation_id IN ({conv_ph})"), cvparams
            )
            await db.execute(
                text(f"DELETE FROM conversations WHERE id IN ({conv_ph})"), cvparams
            )
        await db.execute(text("DELETE FROM annotations WHERE id = :id"), {"id": aid})
    elif domain == "knowledge_points":
        kp_id = str(entity_id)
        ex_ids = [
            str(x)
            for x in (
                await db.execute(
                    text("SELECT id FROM exercises WHERE knowledge_point_id = :id"), {"id": kp_id}
                )
            ).scalars().all()
        ]
        await _delete_exercises_server(db, ex_ids, deleted_at)
        await db.execute(text("DELETE FROM knowledge_points WHERE id = :id"), {"id": kp_id})
    elif domain == "quizzes":
        await db.execute(
            text("UPDATE exercises SET quiz_id = '' WHERE quiz_id = :id"), {"id": str(entity_id)}
        )
        await db.execute(text("DELETE FROM quizzes WHERE id = :id"), {"id": str(entity_id)})
    elif domain == "exercises":
        await _delete_exercises_server(db, [str(entity_id)], deleted_at)
        return
    elif domain == "exercise_attempts":
        await db.execute(text("DELETE FROM exercise_attempts WHERE id = :id"), {"id": str(entity_id)})
    elif domain == "revisit_plans":
        plan_id = str(entity_id)
        event_ids = [
            str(x)
            for x in (
                await db.execute(
                    text("SELECT id FROM revisit_events WHERE plan_id = :id"), {"id": plan_id}
                )
            ).scalars().all()
        ]
        await db.execute(text("DELETE FROM revisit_events WHERE plan_id = :id"), {"id": plan_id})
        await db.execute(text("DELETE FROM revisit_plans WHERE id = :id"), {"id": plan_id})
        for eid in event_ids:
            await _record_tombstone(db, "revisit_event", eid, deleted_at)
    elif domain == "revisit_events":
        await db.execute(text("DELETE FROM revisit_events WHERE id = :id"), {"id": str(entity_id)})
    elif domain == "bank_courses":
        await db.execute(
            text("UPDATE question_banks SET bank_course_id = '' WHERE bank_course_id = :id"),
            {"id": str(entity_id)},
        )
        await db.execute(text("DELETE FROM bank_courses WHERE id = :id"), {"id": str(entity_id)})
    elif domain == "question_banks":
        bank_id = str(entity_id)
        q_ids = [
            str(x)
            for x in (
                await db.execute(
                    text("SELECT id FROM bank_questions WHERE bank_id = :id"), {"id": bank_id}
                )
            ).scalars().all()
        ]
        a_ids = [
            str(x)
            for x in (
                await db.execute(
                    text(
                        "SELECT id FROM bank_attempts WHERE question_id IN "
                        "(SELECT id FROM bank_questions WHERE bank_id = :id)"
                    ),
                    {"id": bank_id},
                )
            ).scalars().all()
        ]
        await db.execute(
            text(
                "DELETE FROM bank_attempts WHERE question_id IN "
                "(SELECT id FROM bank_questions WHERE bank_id = :id)"
            ),
            {"id": bank_id},
        )
        await db.execute(text("DELETE FROM bank_questions WHERE bank_id = :id"), {"id": bank_id})
        await db.execute(text("DELETE FROM question_banks WHERE id = :id"), {"id": bank_id})
        for qid in q_ids:
            await _record_tombstone(db, "bank_question", qid, deleted_at)
        for aid in a_ids:
            await _record_tombstone(db, "bank_attempt", aid, deleted_at)
    elif domain == "bank_questions":
        qid = str(entity_id)
        a_ids = [
            str(x)
            for x in (
                await db.execute(
                    text("SELECT id FROM bank_attempts WHERE question_id = :id"), {"id": qid}
                )
            ).scalars().all()
        ]
        await db.execute(text("DELETE FROM bank_attempts WHERE question_id = :id"), {"id": qid})
        await db.execute(text("DELETE FROM bank_questions WHERE id = :id"), {"id": qid})
        for aid in a_ids:
            await _record_tombstone(db, "bank_attempt", aid, deleted_at)
    elif domain == "bank_attempts":
        await db.execute(text("DELETE FROM bank_attempts WHERE id = :id"), {"id": str(entity_id)})
    elif domain == "conversations":
        cid = str(entity_id)
        m_ids = [
            str(x)
            for x in (
                await db.execute(
                    text("SELECT id FROM messages WHERE conversation_id = :id"), {"id": cid}
                )
            ).scalars().all()
        ]
        await db.execute(text("DELETE FROM messages WHERE conversation_id = :id"), {"id": cid})
        await db.execute(text("DELETE FROM conversations WHERE id = :id"), {"id": cid})
        for mid in m_ids:
            await _record_tombstone(db, "message", mid, deleted_at)
    elif domain == "messages":
        await db.execute(text("DELETE FROM messages WHERE id = :id"), {"id": str(entity_id)})
    elif domain == "learner_profiles":
        await db.execute(text("DELETE FROM learner_profiles WHERE id = :id"), {"id": str(entity_id)})
    elif domain == "learner_misconceptions":
        await db.execute(
            text("DELETE FROM learner_misconceptions WHERE id = :id"), {"id": str(entity_id)}
        )
    elif domain == "document_versions":
        await db.execute(
            text("DELETE FROM document_versions WHERE document_id = :d AND version = :v"),
            {"d": str(entity_id).split(":", 1)[0], "v": int(str(entity_id).split(":", 1)[-1] or 0)},
        )
    await _record_tombstone(db, kind, str(entity_id), deleted_at)


async def get_bases(db: AsyncSession, domain: str) -> dict[str, dict[str, Any]]:
    rows = (
        await db.execute(
            text("SELECT * FROM sync_bases WHERE domain = :d"), {"d": domain}
        )
    ).mappings().all()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        entry = entry_from_base_marker(r["base_snapshot"])
        if entry is not None:
            out[str(r["entity_id"])] = entry
    return out


async def set_base(
    db: AsyncSession, domain: str, entity_id: str, entry: Optional[dict[str, Any]], now: str
) -> None:
    if entry is None:
        return
    marker = base_marker_from_entry(entry)
    await db.execute(
        text(
            "INSERT INTO sync_bases "
            "(domain, entity_id, base_revision, base_digest, base_snapshot, updated_at) "
            "VALUES (:d, :e, :rev, :dig, :snap, :now) "
            "ON CONFLICT(domain, entity_id) DO UPDATE SET base_revision=excluded.base_revision, "
            " base_digest=excluded.base_digest, base_snapshot=excluded.base_snapshot, "
            " updated_at=excluded.updated_at"
        ),
        {
            "d": domain,
            "e": entity_id,
            "rev": str(entry.get("revision") or ""),
            "dig": str(entry.get("digest") or ""),
            "snap": _entry_json(marker),
            "now": now,
        },
    )


async def upsert_conflict(
    db: AsyncSession,
    *,
    domain: str,
    entity_id: str,
    kind: str,
    base_entry: Optional[dict[str, Any]],
    local_entry: dict[str, Any],
    remote_entry: dict[str, Any],
    now: str,
) -> dict[str, Any]:
    existing = (
        await db.execute(
            text(
                "SELECT * FROM sync_conflicts WHERE domain = :d AND entity_id = :e "
                "AND status = 'open'"
            ),
            {"d": domain, "e": entity_id},
        )
    ).mappings().first()
    # A decision made in an older tab must never refer to a new pair of revisions.
    if existing is not None and any(
        (_load_entry(existing[column]) or {}).get("digest") != side.get("digest")
        for column, side in (("local_json", local_entry), ("remote_json", remote_entry))
    ):
        await db.execute(text("DELETE FROM sync_conflicts WHERE id=:id"), {"id": existing["id"]})
        existing = None
    if existing is not None:
        await db.execute(
            text(
                "UPDATE sync_conflicts SET kind=:kind, local_json=:local, remote_json=:remote, "
                " base_json=:base, base_revision=:brev, local_revision=:lrev, remote_revision=:rrev "
                "WHERE id=:id"
            ),
            {
                "kind": kind,
                "local": _entry_json(local_entry),
                "remote": _entry_json(remote_entry),
                "base": _entry_json(base_entry),
                "brev": str((base_entry or {}).get("revision") or ""),
                "lrev": str(local_entry.get("revision") or ""),
                "rrev": str(remote_entry.get("revision") or ""),
                "id": existing["id"],
            },
        )
        cid = str(existing["id"])
    else:
        cid = uuid.uuid4().hex
        await db.execute(
            text(
                "INSERT INTO sync_conflicts "
                "(id, domain, entity_id, kind, status, local_json, remote_json, base_json, "
                " base_revision, local_revision, remote_revision, resolution, created_at, "
                " resolved_at, resolved_revision, resolved_payload_json, resolved_deleted) "
                "VALUES (:id, :d, :e, :kind, 'open', :local, :remote, :base, :brev, :lrev, :rrev, "
                "        '', :now, NULL, '', 'null', 0)"
            ),
            {
                "id": cid,
                "d": domain,
                "e": entity_id,
                "kind": kind,
                "local": _entry_json(local_entry),
                "remote": _entry_json(remote_entry),
                "base": _entry_json(base_entry),
                "brev": str((base_entry or {}).get("revision") or ""),
                "lrev": str(local_entry.get("revision") or ""),
                "rrev": str(remote_entry.get("revision") or ""),
                "now": now,
            },
        )
    row = (
        await db.execute(text("SELECT * FROM sync_conflicts WHERE id = :id"), {"id": cid})
    ).mappings().first()
    return _public_conflict(row)


async def list_conflicts(
    db: AsyncSession, domains: Optional[list[str]] = None, *, include_resolved: bool = False
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if domains:
        clauses.append("domain IN (" + ",".join(f":d{i}" for i in range(len(domains))) + ")")
        for i, d in enumerate(domains):
            params[f"d{i}"] = d
    if not include_resolved:
        clauses.append("status = 'open'")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = (
        await db.execute(
            text(f"SELECT * FROM sync_conflicts{where} ORDER BY created_at ASC, id ASC"),
            params,
        )
    ).mappings().all()
    return [_public_conflict(r) for r in rows]


async def list_resolved_since(
    db: AsyncSession, domains: list[str], since: str
) -> list[dict[str, Any]]:
    if not domains:
        return []
    placeholders = ",".join(f":d{i}" for i in range(len(domains)))
    params: dict[str, Any] = {f"d{i}": d for i, d in enumerate(domains)}
    params["since"] = since
    rows = (
        await db.execute(
            text(
                "SELECT * FROM sync_conflicts WHERE status = 'resolved' "
                f"AND domain IN ({placeholders}) AND resolved_at IS NOT NULL "
                "AND resolved_at > :since ORDER BY resolved_at ASC"
            ),
            params,
        )
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = _public_conflict(r)
        payload = _load_entry(r["resolved_payload_json"])
        item["resolved_action"] = "delete" if int(r["resolved_deleted"] or 0) else "write"
        item["resolved_payload"] = payload.get("payload") if isinstance(payload, dict) and payload.get("exists") else (
            payload.get("payload") if isinstance(payload, dict) else None
        )
        out.append(item)
    return out


async def resolve_conflict_record(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    conflict_id: str,
    *,
    choice: str,
    merged_payload: Optional[dict[str, Any]] = None,
    now: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    row = (
        await db.execute(text("SELECT * FROM sync_conflicts WHERE id = :id"), {"id": conflict_id})
    ).mappings().first()
    if row is None:
        return None
    if row["status"] == "resolved":
        return _public_conflict(row)
    now = now or now_iso()
    local = _load_entry(row["local_json"]) or entry_from_payload(row["domain"], None)
    remote = _load_entry(row["remote_json"]) or entry_from_payload(row["domain"], None)
    base = _load_entry(row["base_json"])
    domain = str(row["domain"])
    entity_id = str(row["entity_id"])
    current = await read_snapshot(db, workspace, [domain])
    if not matches_snapshot(domain, entity_id, current[domain], local):
        raise SyncError("STALE_CONFLICT", "冲突后内容已变化，请重新同步再处理", status=409)
    resolution = resolve_conflict_payload(
        str(row["domain"]),
        local=local,
        remote=remote,
        base=base,
        choice=choice,
        merged_payload=merged_payload,
        now=now,
    )
    domain = str(row["domain"])
    entity_id = str(row["entity_id"])
    if resolution["action"] == "delete":
        await delete_entity(db, workspace, domain, entity_id, now)
        resolved_entry = entry_from_payload(domain, None, deleted_at=now)
        resolved_deleted = 1
        resolved_payload = None
    else:
        payload = normalize_payload(domain, resolution["payload"])
        if entity_id_for(domain, payload) != entity_id:
            raise SyncValidationError("合并不能更换实体 ID")
        await apply_entity(db, workspace, domain, payload)
        resolved_entry = entry_from_payload(domain, payload)
        resolved_deleted = 0
        resolved_payload = resolved_entry
    await db.execute(
        text(
            "UPDATE sync_conflicts SET status='resolved', resolution=:res, resolved_at=:at, "
            " resolved_revision=:rev, resolved_payload_json=:payload, resolved_deleted=:deleted "
            "WHERE id=:id"
        ),
        {
            "res": choice,
            "at": now,
            "rev": str(resolved_entry.get("revision") or ""),
            "payload": _entry_json(resolved_payload),
            "deleted": resolved_deleted,
            "id": conflict_id,
        },
    )
    await set_base(db, domain, entity_id, resolved_entry, now)
    updated = (
        await db.execute(text("SELECT * FROM sync_conflicts WHERE id = :id"), {"id": conflict_id})
    ).mappings().first()
    result = _public_conflict(updated)
    result["resolved_action"] = "delete" if resolved_deleted else "write"
    result["resolved_payload"] = resolved_payload.get("payload") if resolved_payload else None
    return result


# ----------------------------------------------------
# 同步请求处理
# ----------------------------------------------------
# ----------------------------------------------------
# ----------------------------------------------------
def _conv_natural_keys(conv: dict[str, Any]) -> list[tuple[str, ...]]:
    keys: list[tuple[str, ...]] = []
    if conv.get("annotation_id"):
        keys.append(("annotation", str(conv.get("annotation_id"))))
    if conv.get("kind") == "assistant":
        keys.append(
            (
                "assistant",
                str(conv.get("context_type") or ""),
                str(conv.get("context_id") or ""),
            )
        )
    return keys


async def _prepare_conversation_convergence(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    snapshot_in: dict[str, dict[str, list[dict[str, Any]]]],
    ordered_domains: list[str],
    now: str,
) -> None:
    if "conversations" not in ordered_domains:
        return
    has_messages = "messages" in ordered_domains
    read_domains = ["conversations"] + (["messages"] if has_messages else [])
    server_snap = await read_snapshot(db, workspace, read_domains)
    server_convs = server_snap["conversations"]["entities"]
    client_convs = snapshot_in["conversations"]["entities"]
    server_msgs = server_snap.get("messages", {}).get("entities", [])
    client_msgs = snapshot_in.get("messages", {}).get("entities", [])
    server_tomb_ids = {t["entity_id"] for t in server_snap["conversations"]["tombstones"]}
    client_tomb_ids = {t["entity_id"] for t in snapshot_in["conversations"]["tombstones"]}
    active_convs = [
        c
        for c in (server_convs + client_convs)
        if c["id"] not in server_tomb_ids and c["id"] not in client_tomb_ids
    ]
    key_groups: dict[tuple[str, ...], set[str]] = {}
    for conv in active_convs:
        for key in _conv_natural_keys(conv):
            key_groups.setdefault(key, set()).add(str(conv["id"]))
    if not any(len(ids) > 1 for ids in key_groups.values()):
        return
    canonical = converge_conversations(active_convs, server_msgs + client_msgs)
    id_map: dict[str, str] = dict(canonical.get("id_map") or {})
    if not id_map:
        return
    canon_convs = {str(c["id"]): c for c in canonical["conversations"]}
    canon_msgs = canonical["messages"]
    groups: dict[str, set[str]] = {}
    for loser, survivor in id_map.items():
        groups.setdefault(survivor, set()).add(survivor)
        groups[survivor].add(loser)
    conv_entities = list(snapshot_in["conversations"]["entities"])
    conv_tombs = list(snapshot_in["conversations"]["tombstones"])
    msg_entities = list(snapshot_in.get("messages", {}).get("entities", [])) if has_messages else []
    for survivor, member_ids in groups.items():
        canon_conv = canon_convs.get(survivor)
        if canon_conv is None:
            continue
        losers = sorted(mid for mid in member_ids if mid != survivor)
        if losers:
            placeholders = ",".join(f":l{i}" for i in range(len(losers)))
            lparams = {f"l{i}": mid for i, mid in enumerate(losers)}
            await db.execute(
                text(f"DELETE FROM conversations WHERE id IN ({placeholders})"), lparams
            )
            for mid in losers:
                await _record_tombstone(db, "conversation", mid, now)
        await _apply_simple_entity(db, "conversations", canon_conv)
        group_msgs = [m for m in canon_msgs if str(m.get("conversation_id")) == survivor]
        for msg in group_msgs:
            await _apply_simple_entity(db, "messages", msg)
        conv_entities = [c for c in conv_entities if str(c["id"]) not in member_ids]
        conv_entities.append(canon_conv)
        for mid in losers:
            if not any(t["entity_id"] == mid for t in conv_tombs):
                conv_tombs.append({"entity_id": mid, "deleted_at": now})
        if has_messages:
            msg_entities = [
                m for m in msg_entities if str(m.get("conversation_id")) not in member_ids
            ]
            msg_entities.extend(group_msgs)
    snapshot_in["conversations"]["entities"] = conv_entities
    snapshot_in["conversations"]["tombstones"] = conv_tombs
    if has_messages:
        snapshot_in["messages"]["entities"] = msg_entities


async def _prepare_bank_question_convergence(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    snapshot_in: dict[str, dict[str, list[dict[str, Any]]]],
    ordered_domains: list[str],
) -> dict[str, int]:
    if "bank_questions" not in ordered_domains:
        return {}
    server_snap = await read_snapshot(db, workspace, ["bank_questions"])
    server_ents = server_snap["bank_questions"]["entities"]
    client_ents = snapshot_in["bank_questions"]["entities"]
    seq_hints: dict[str, dict[str, Any]] = {}
    for entity in server_ents + client_ents:
        eid = str(entity["id"])
        entry = seq_hints.setdefault(
            eid,
            {"bank_id": str(entity.get("bank_id") or ""), "seqs": []},
        )
        try:
            entry["seqs"].append(int(entity.get("seq") or 0))
        except (TypeError, ValueError):
            entry["seqs"].append(0)
    if not seq_hints:
        return {}
    by_bank: dict[str, list[tuple[int, str]]] = {}
    for eid, info in seq_hints.items():
        hint = min(info["seqs"]) if info["seqs"] else 0
        by_bank.setdefault(str(info["bank_id"]), []).append((hint, eid))
    seq_map: dict[str, int] = {}
    for bank_id in sorted(by_bank):
        items = sorted(by_bank[bank_id], key=lambda pair: (pair[0], pair[1]))
        for idx, (_hint, eid) in enumerate(items, start=1):
            seq_map[eid] = idx
    await db.execute(text("UPDATE bank_questions SET seq = seq + 1000000"))
    for entity in client_ents:
        eid = str(entity["id"])
        if eid in seq_map:
            entity["seq"] = seq_map[eid]
    return seq_map


async def _prepare_misconception_convergence(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    snapshot_in: dict[str, dict[str, list[dict[str, Any]]]],
    ordered_domains: list[str],
    now: str,
) -> None:
    if "learner_misconceptions" not in ordered_domains:
        return
    server_snap = await read_snapshot(db, workspace, ["learner_misconceptions"])
    server_ents = server_snap["learner_misconceptions"]["entities"]
    client_ents = snapshot_in["learner_misconceptions"]["entities"]
    server_tombs = {t["entity_id"] for t in server_snap["learner_misconceptions"]["tombstones"]}
    client_tombs = {t["entity_id"] for t in snapshot_in["learner_misconceptions"]["tombstones"]}
    active = [
        e
        for e in (server_ents + client_ents)
        if e["id"] not in server_tombs and e["id"] not in client_tombs
    ]
    groups: dict[tuple[str, str, str], set[str]] = {}
    for item in active:
        key = (
            str(item.get("scope") or ""),
            str(item.get("topic") or ""),
            str(item.get("tag") or ""),
        )
        groups.setdefault(key, set()).add(str(item["id"]))
    if not any(len(ids) > 1 for ids in groups.values()):
        return
    canonical = converge_learner_misconceptions(active)
    canon_by_key = {
        (
            str(item.get("scope") or ""),
            str(item.get("topic") or ""),
            str(item.get("tag") or ""),
        ): item
        for item in canonical
    }
    entities = list(snapshot_in["learner_misconceptions"]["entities"])
    tombs = list(snapshot_in["learner_misconceptions"]["tombstones"])
    for key, ids in groups.items():
        if len(ids) <= 1:
            continue
        canon = canon_by_key.get(key)
        if canon is None:
            continue
        survivor = str(canon["id"])
        losers = sorted(mid for mid in ids if mid != survivor)
        if losers:
            placeholders = ",".join(f":l{i}" for i in range(len(losers)))
            await db.execute(
                text(f"DELETE FROM learner_misconceptions WHERE id IN ({placeholders})"),
                {f"l{i}": mid for i, mid in enumerate(losers)},
            )
            for mid in losers:
                await _record_tombstone(db, "misconception", mid, now)
        await _apply_simple_entity(db, "learner_misconceptions", canon)
        entities = [e for e in entities if str(e["id"]) not in ids]
        entities.append(canon)
        for mid in losers:
            if not any(t["entity_id"] == mid for t in tombs):
                tombs.append({"entity_id": mid, "deleted_at": now})
    snapshot_in["learner_misconceptions"]["entities"] = entities
    snapshot_in["learner_misconceptions"]["tombstones"] = tombs


async def _prepare_attempt_dedup(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    snapshot_in: dict[str, dict[str, list[dict[str, Any]]]],
    domain: str,
) -> None:
    """作答按主键去重（同 ID 双端重复时确定性新者胜，不产生冲突/双计）。"""
    server_snap = await read_snapshot(db, workspace, [domain])
    server_ents = server_snap[domain]["entities"]
    client_ents = snapshot_in[domain]["entities"]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entity in server_ents + client_ents:
        grouped.setdefault(str(entity["id"]), []).append(entity)
    duplicate_items = [
        entity
        for items in grouped.values()
        if len(items) > 1
        for entity in items
    ]
    if not duplicate_items:
        return
    canonical = {str(e["id"]): e for e in dedup_attempts(domain, duplicate_items)}
    for eid, payload in canonical.items():
        await apply_entity(db, workspace, domain, payload)
    snapshot_in[domain]["entities"] = [
        e for e in client_ents if str(e["id"]) not in canonical
    ] + list(canonical.values())


async def handle_sync_request(
    *,
    user_id: str,
    device_id: str,
    request_id: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    user = admin_db.get_api_user_by_id(user_id)
    if not user or not user.get("enabled") or user.get("deleting"):
        raise SyncError("ACCOUNT_UNAVAILABLE", "账号不可用", status=403)
    session_gen = int(user.get("session_gen") or 0)

    def check_authorization():
        device = admin_db.validate_active_device(device_id, user_id=user_id, expected_gen=int(body.get("device_gen") or 0))
        current = admin_db.get_api_user_by_id(user_id)
        if (not device or not device["grants"].get("sync") or not current
                or current["session_gen"] != session_gen or current.get("deleting") or not current.get("enabled")):
            raise SyncError("SYNC_NOT_AUTHORIZED", "同步授权已变更", status=403)

    check_authorization()
    workspace = ServerLearningWorkspace(user_id, session_gen=session_gen)
    if body.get("mode", "both") != "both":
        raise SyncValidationError("当前协议仅支持双向同步")
    domains = validate_domains(body.get("domains"))
    # 依赖顺序：课程 → 文档 → 版本 → 批注
    ordered_domains = [d for d in ALL_DOMAINS if d in domains]
    snapshot_in = normalize_sync_snapshot(body.get("snapshot") or {}, ordered_domains)
    bases_in_raw = body.get("bases") or {}
    if not isinstance(bases_in_raw, dict):
        raise SyncValidationError("bases 必须是对象")
    resolutions_in = body.get("resolutions") or []
    if not isinstance(resolutions_in, list):
        raise SyncValidationError("resolutions 必须是数组")
    cursor_in = str(body.get("cursor") or "")
    input_digest = sha256_hex(
        canonical_json(
            {
                "domains": ordered_domains,
                "mode": str(body.get("mode") or "both"),
                "cursor": cursor_in,
                "snapshot": snapshot_in,
                "bases": bases_in_raw,
                "resolutions": resolutions_in,
            }
        )
    )
    now = now_iso()
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        existing = (
            await db.execute(
                text(
                    "SELECT * FROM sync_operations WHERE device_id = :d AND operation_id = :o"
                ),
                {"d": device_id, "o": request_id},
            )
        ).mappings().first()
        if existing is not None:
            if str(existing["input_digest"]) != input_digest:
                await db.rollback()
                raise SyncError(
                    "SYNC_OPERATION_CONFLICT",
                    "同一操作 ID 被用于不同同步内容",
                    status=409,
                )
            check_authorization()
            if existing["status"] == "expired":
                await db.rollback()
                raise SyncError("SYNC_RECOMPARE", "同步结果已过期，请重新比对", status=409)
            cached = json.loads(existing["response_json"])
            await db.rollback()
            return cached

        applied_counts: dict[str, int] = {"written": 0, "deleted": 0, "conflicts": 0}
        applied_resolution_ids: list[str] = []
        conflicted_doc_ids: set[str] = set()

        # 1) 客户端显式处理的冲突
        for item in resolutions_in:
            if not isinstance(item, dict) or not item.get("conflict_id"):
                raise SyncValidationError("resolution 缺少 conflict_id")
            conflict_row = (
                await db.execute(
                    text("SELECT * FROM sync_conflicts WHERE id = :id"),
                    {"id": str(item["conflict_id"])},
                )
            ).mappings().first()
            if conflict_row is None or conflict_row["status"] == "resolved":
                continue
            domain = str(conflict_row["domain"])
            entity_id = str(conflict_row["entity_id"])
            if domain not in snapshot_in:
                raise SyncValidationError("缺少冲突域")
            current = await read_snapshot(db, workspace, [domain])
            expected = _load_entry(conflict_row["local_json"]) or {}
            if not matches_snapshot(domain, entity_id, current[domain], expected):
                # The decision is stale. Merge the two current sides as a fresh conflict.
                continue
            action = str(item.get("action") or "write")
            resolved = entry_from_payload(domain, None if action == "delete" else item.get("resolved_payload"))
            if not matches_snapshot(domain, entity_id, snapshot_in[domain], resolved):
                continue
            if action == "delete":
                await delete_entity(db, workspace, domain, entity_id, now)
                entry = entry_from_payload(domain, None, deleted_at=now)
                applied_counts["deleted"] += 1
                resolved_deleted = 1
                resolved_payload = None
            else:
                payload_raw = item.get("resolved_payload")
                base = _load_entry(conflict_row["base_json"])
                base_payload = (base or {}).get("payload") if base and base.get("exists") else None
                payload = normalize_payload(domain, payload_raw, base_payload=base_payload)
                if entity_id_for(domain, payload) != entity_id:
                    raise SyncValidationError("合并不能更换实体 ID")
                await apply_entity(db, workspace, domain, payload)
                entry = entry_from_payload(domain, payload)
                applied_counts["written"] += 1
                resolved_deleted = 0
                resolved_payload = entry
            await db.execute(
                text(
                    "UPDATE sync_conflicts SET status='resolved', resolution='explicit', "
                    " resolved_at=:at, resolved_revision=:rev, resolved_payload_json=:payload, "
                    " resolved_deleted=:deleted WHERE id=:id"
                ),
                {
                    "at": now,
                    "rev": str(entry.get("revision") or ""),
                    "payload": _entry_json(resolved_payload),
                    "deleted": resolved_deleted,
                    "id": str(item["conflict_id"]),
                },
            )
            await set_base(db, domain, entity_id, entry, now)
            applied_resolution_ids.append(str(item["conflict_id"]))

        # 1.5) 自然唯一键确定性归并（会话/题目序号/误区证据）
        await _prepare_conversation_convergence(
            db, workspace, snapshot_in, ordered_domains, now
        )
        bank_seq_map = await _prepare_bank_question_convergence(
            db, workspace, snapshot_in, ordered_domains
        )
        await _prepare_misconception_convergence(
            db, workspace, snapshot_in, ordered_domains, now
        )

        resolutions_since = await list_resolved_since(db, ordered_domains, cursor_in) if cursor_in else []
        decided = {(d["domain"], d["entity_id"]): d.get("remote") or {} for d in resolutions_since}

        # 2) 逐域三方合并
        for domain in ordered_domains:
            if domain in ("exercise_attempts", "bank_attempts"):
                await _prepare_attempt_dedup(db, workspace, snapshot_in, domain)
            server_snap = await read_snapshot(db, workspace, [domain])
            server_entities = {
                entity_id_for(domain, e): e for e in server_snap[domain]["entities"]
            }
            if domain == "bank_questions" and bank_seq_map:
                server_entities = {
                    eid: ({**ent, "seq": bank_seq_map[eid]} if eid in bank_seq_map else ent)
                    for eid, ent in server_entities.items()
                }
            server_tombs = {
                t["entity_id"]: t["deleted_at"] for t in server_snap[domain]["tombstones"]
            }
            client_entities = {
                entity_id_for(domain, e): e for e in snapshot_in[domain]["entities"]
            }
            if domain == "bank_questions" and bank_seq_map:
                client_entities = {
                    eid: ({**ent, "seq": bank_seq_map[eid]} if eid in bank_seq_map else ent)
                    for eid, ent in client_entities.items()
                }
            client_tombs = {
                t["entity_id"]: t["deleted_at"] for t in snapshot_in[domain]["tombstones"]
            }
            server_bases = await get_bases(db, domain)
            client_bases_raw = bases_in_raw.get(domain) or {}
            if not isinstance(client_bases_raw, dict):
                raise SyncValidationError(f"bases.{domain} 必须是对象")
            client_bases: dict[str, dict[str, str]] = {}
            for eid, meta in client_bases_raw.items():
                if isinstance(meta, dict):
                    client_bases[str(eid)] = {
                        "revision": str(meta.get("base_revision") or meta.get("revision") or ""),
                        "digest": str(meta.get("base_digest") or meta.get("digest") or ""),
                    }
            ids = sorted(
                set(server_entities)
                | set(server_tombs)
                | set(client_entities)
                | set(client_tombs)
                | set(server_bases)
                | set(client_bases)
            )
            for eid in ids:
                if domain == "document_versions" and eid.split(":", 1)[0] in conflicted_doc_ids:
                    # 正文本体已进入冲突：版本历史随本体冲突一并保留，不重复产生版本冲突
                    continue
                sbase = server_bases.get(eid)
                cbase = client_bases.get(eid)
                base_entry: Optional[dict[str, Any]] = None
                if sbase is not None and cbase is not None:
                    if str(sbase.get("digest") or "") == str(cbase.get("digest") or "") and str(
                        sbase.get("digest") or ""
                    ):
                        base_entry = sbase
                if eid in server_entities:
                    s_entry = entry_from_payload(domain, server_entities[eid])
                elif eid in server_tombs:
                    s_entry = entry_from_payload(domain, None, deleted_at=server_tombs[eid])
                elif base_entry is not None and base_entry.get("exists"):
                    s_entry = base_entry
                else:
                    s_entry = entry_from_payload(domain, None)

                if eid in client_entities:
                    c_entry = entry_from_payload(domain, client_entities[eid])
                elif eid in client_tombs:
                    c_entry = entry_from_payload(domain, None, deleted_at=client_tombs[eid])
                elif base_entry is not None and base_entry.get("exists"):
                    c_entry = base_entry
                else:
                    c_entry = entry_from_payload(domain, None)

                # A cloud decision supersedes only the exact desktop revision it reviewed.
                if (domain, eid) in decided and decided[domain, eid].get("digest") == c_entry.get("digest"):
                    base_entry = c_entry
                outcome = merge_entity(domain, base_entry, s_entry, c_entry)
                status = outcome["status"]
                if status == "remote_wins":
                    if outcome["payload"] is None:
                        await delete_entity(db, workspace, domain, eid, now)
                        entry = entry_from_payload(domain, None, deleted_at=now)
                        applied_counts["deleted"] += 1
                    else:
                        await apply_entity(db, workspace, domain, outcome["payload"])
                        entry = entry_from_payload(domain, outcome["payload"])
                        applied_counts["written"] += 1
                    await set_base(db, domain, eid, entry, now)
                elif status in ("local_wins", "same"):
                    if outcome.get("base") is not None:
                        await set_base(db, domain, eid, outcome["base"], now)
                else:
                    if domain == "document_versions":
                        # 版本历史不单独产生冲突：同版本号异文以云端为准，正文本体冲突已保留两份
                        if s_entry.get("exists"):
                            await set_base(db, domain, eid, s_entry, now)
                        continue
                    await upsert_conflict(
                        db,
                        domain=domain,
                        entity_id=eid,
                        kind=str(outcome.get("kind") or "fields"),
                        base_entry=base_entry,
                        local_entry=s_entry,
                        remote_entry=c_entry,
                        now=now,
                    )
                    if domain == "documents":
                        conflicted_doc_ids.add(eid)
                    applied_counts["conflicts"] += 1
            if domain == "bank_questions" and bank_seq_map:
                for eid, seq in bank_seq_map.items():
                    await db.execute(
                        text("UPDATE bank_questions SET seq = :seq WHERE id = :id"),
                        {"seq": int(seq), "id": eid},
                    )

        # 3) 结果快照/冲突/已解决记录/基准/游标
        final_snapshot = await read_snapshot(db, workspace, ordered_domains)
        open_conflicts = await list_conflicts(db, ordered_domains, include_resolved=False)
        if applied_resolution_ids:
            placeholders = ",".join(f":r{i}" for i in range(len(applied_resolution_ids)))
            rows = (
                await db.execute(
                    text(f"SELECT * FROM sync_conflicts WHERE id IN ({placeholders})"),
                    {f"r{i}": rid for i, rid in enumerate(applied_resolution_ids)},
                )
            ).mappings().all()
            for r in rows:
                item = _public_conflict(r)
                payload = _load_entry(r["resolved_payload_json"])
                item["resolved_action"] = "delete" if int(r["resolved_deleted"] or 0) else "write"
                item["resolved_payload"] = payload.get("payload") if isinstance(payload, dict) else None
                if not any(x["id"] == item["id"] for x in resolutions_since):
                    resolutions_since.append(item)

        bases_out: dict[str, dict[str, dict[str, str]]] = {}
        for domain in ordered_domains:
            bases = await get_bases(db, domain)
            bases_out[domain] = {
                eid: {
                    "base_revision": str(entry.get("revision") or ""),
                    "base_digest": str(entry.get("digest") or ""),
                }
                for eid, entry in bases.items()
            }
        new_cursor = now_iso()
        if new_cursor <= cursor_in:
            new_cursor = cursor_in + "~"
        result = {
            "ok": True,
            "cursor": new_cursor,
            "domains": ordered_domains,
            "snapshot": final_snapshot,
            "conflicts": open_conflicts,
            "resolutions": resolutions_since,
            "bases": bases_out,
            "counts": {
                "written": applied_counts["written"],
                "deleted": applied_counts["deleted"],
                "conflicts": len(open_conflicts),
            },
        }
        from learnflow_core.sync_frames import LIMIT
        encoded = json.dumps(result, ensure_ascii=False)
        if len(encoded.encode()) > LIMIT - 4096:
            raise SyncError("SYNC_TOO_LARGE", "同步响应超过 64 MiB", status=413)
        await db.execute(
            text(
                "INSERT INTO sync_operations "
                "(device_id, operation_id, input_digest, status, response_json, created_at) "
                "VALUES (:d, :o, :dig, 'ok', :resp, :now) "
                "ON CONFLICT(device_id, operation_id) DO UPDATE SET "
                " input_digest=excluded.input_digest, status=excluded.status, "
                " response_json=excluded.response_json, created_at=excluded.created_at"
            ),
            {
                "d": device_id,
                "o": request_id,
                "dig": input_digest,
                "resp": encoded,
                "now": new_cursor,
            },
        )
        await db.execute(
            text(
                "INSERT INTO sync_cursors (device_id, domain, cursor, updated_at) "
                "VALUES (:d, '*', :c, :now) "
                "ON CONFLICT(device_id, domain) DO UPDATE SET cursor=excluded.cursor, "
                " updated_at=excluded.updated_at"
            ),
            {"d": device_id, "c": new_cursor, "now": new_cursor},
        )
        # Bound replay storage per device. Keep compact IDs to reject late retries.
        await db.execute(text("""
            UPDATE sync_operations SET status='expired', response_json='{}' WHERE rowid IN (
                SELECT rid FROM (
                    SELECT rowid rid, row_number() OVER w AS n,
                           sum(length(CAST(response_json AS BLOB))) OVER w AS total
                    FROM sync_operations WHERE device_id=:d AND status='ok'
                    WINDOW w AS (ORDER BY rowid DESC)
                ) WHERE n > 8 OR total > 67108864
            )"""), {"d": device_id})
        await db.execute(text("DELETE FROM sync_operations WHERE rowid IN "
                              "(SELECT rowid FROM sync_operations WHERE device_id=:d ORDER BY rowid DESC LIMIT -1 OFFSET 512)"),
                         {"d": device_id})
        check_authorization()
        await db.commit()
        return result


async def resolve_conflict_server(
    workspace: ServerLearningWorkspace,
    conflict_id: str,
    *,
    choice: str,
    merged_payload: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        result = await resolve_conflict_record(
            db,
            workspace,
            conflict_id,
            choice=choice,
            merged_payload=merged_payload,
            now=now_iso(),
        )
        await db.commit()
        return result
