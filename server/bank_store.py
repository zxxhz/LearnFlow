"""云端独立题库持久化与业务逻辑（批次 3 第二轮）。

全部读写限定在认证租户的 ``learnflow.db``；解析、判分、替换对齐与统计口径
复用 ``learnflow_core.bank`` 的共享纯逻辑，不导入桌面后端、不触碰 ``relay.db``
或旧 HTTP 隧道。
"""
from __future__ import annotations

import json
import logging
import random
import re
import shutil
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core import bank as logic
from server import practice_store
from server.workspace import ServerLearningWorkspace

logger = logging.getLogger("server.bank_store")

# 与桌面 utcnow_iso 同口径：进程内单调微秒时间戳，避免同 tick 写入排序不确定
_ts_lock = threading.Lock()
_last_us = 0


def utcnow_iso() -> str:
    global _last_us
    with _ts_lock:
        now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
        if now_us <= _last_us:
            now_us = _last_us + 1
        _last_us = now_us
    return datetime.fromtimestamp(now_us / 1_000_000, tz=timezone.utc).isoformat(
        timespec="microseconds"
    )


def new_id() -> str:
    return uuid.uuid4().hex


def local_today():
    """本地自然日；经 practice_store 间接调用，便于测试统一替换日期。"""
    return practice_store.local_today()


def parse_dt(raw: str | None) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def local_date_of(dt: datetime):
    return dt.astimezone().date()


class BankNotFoundError(LookupError):
    pass


class BankConflictError(Exception):
    def __init__(self, detail: str, conflict: Optional[dict] = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.conflict = conflict


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else []


def _options_list(raw: Any) -> list[str]:
    return [str(x) for x in _parse_json_list(raw)]


def _int_bool(value: Any) -> bool:
    return bool(int(value or 0))


def _in_clause(ids: list[str], prefix: str = "id") -> tuple[str, dict[str, Any]]:
    params = {f"{prefix}{i}": str(v) for i, v in enumerate(ids)}
    return ",".join(f":{prefix}{i}" for i in range(len(ids))), params


# ----------------------------------------------------
# 基础查询 / 规范化
# ----------------------------------------------------
async def get_mastery_threshold(db: AsyncSession) -> int:
    row = (
        await db.execute(
            text("SELECT value FROM tenant_settings WHERE key = 'preferences'")
        )
    ).first()
    prefs: dict[str, Any] = {}
    if row is not None and row[0]:
        try:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                prefs = parsed
        except Exception:  # noqa: BLE001
            prefs = {}
    raw = prefs.get("bank_mastery_threshold", 2)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 2
    return max(1, min(5, val))


async def fetch_bank(db: AsyncSession, bank_id: str) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM question_banks WHERE id = :id"), {"id": bank_id}
        )
    ).mappings().first()


async def require_bank(db: AsyncSession, bank_id: str) -> Mapping[str, Any]:
    row = await fetch_bank(db, bank_id)
    if row is None:
        raise BankNotFoundError("题库不存在")
    return row


async def fetch_bank_course(
    db: AsyncSession, course_id: str
) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM bank_courses WHERE id = :id"), {"id": course_id}
        )
    ).mappings().first()


async def require_bank_course(db: AsyncSession, course_id: str) -> Mapping[str, Any]:
    row = await fetch_bank_course(db, course_id)
    if row is None:
        raise BankNotFoundError("题库课程不存在")
    return row


async def fetch_question(
    db: AsyncSession, question_id: str
) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM bank_questions WHERE id = :id"), {"id": question_id}
        )
    ).mappings().first()


async def require_question(db: AsyncSession, question_id: str) -> Mapping[str, Any]:
    row = await fetch_question(db, question_id)
    if row is None:
        raise BankNotFoundError("题目不存在")
    return row


async def normalize_document_id(db: AsyncSession, document_id: str) -> str:
    did = (document_id or "").strip()[:32]
    if not did:
        return ""
    row = (
        await db.execute(text("SELECT id FROM documents WHERE id = :id"), {"id": did})
    ).first()
    if row is None:
        raise ValueError("章节不存在或已被删除")
    return did


async def normalize_bank_course_id(db: AsyncSession, bank_course_id: str) -> str:
    cid = (bank_course_id or "").strip()[:32]
    if not cid:
        return ""
    if await fetch_bank_course(db, cid) is None:
        raise ValueError("题库课程不存在或已被删除")
    return cid


async def normalize_linked_course_id(db: AsyncSession, linked_course_id: str) -> str:
    cid = (linked_course_id or "").strip()[:32]
    if not cid:
        return ""
    row = (
        await db.execute(text("SELECT id FROM courses WHERE id = :id"), {"id": cid})
    ).first()
    if row is None:
        raise ValueError("关联的学习课程不存在或已被删除")
    return cid


async def next_chapter_order(db: AsyncSession, bank_course_id: str) -> int:
    if not bank_course_id:
        return 0
    row = (
        await db.execute(
            text(
                "SELECT COALESCE(MAX(chapter_order), 0) FROM question_banks "
                "WHERE bank_course_id = :cid"
            ),
            {"cid": bank_course_id},
        )
    ).first()
    return int(row[0] or 0) + 1


async def list_linked_course_options(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT id, title, status FROM courses WHERE status != 'archived' "
                "ORDER BY title, id"
            )
        )
    ).mappings().all()
    return [
        {
            "course_id": str(r["id"]),
            "course_title": str(r.get("title") or ""),
            "status": str(r.get("status") or ""),
        }
        for r in rows
    ]


async def list_chapter_options(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT d.id AS document_id, d.title AS document_title, "
                "d.chapter_index AS chapter_index, c.id AS course_id, "
                "c.title AS course_title FROM documents d "
                "JOIN courses c ON d.course_id = c.id "
                "WHERE c.status != 'archived' "
                "ORDER BY c.title, c.id, d.chapter_index, d.id"
            )
        )
    ).mappings().all()
    return [
        {
            "document_id": str(r["document_id"]),
            "document_title": str(r.get("document_title") or ""),
            "chapter_index": int(r.get("chapter_index") or 0),
            "course_id": str(r["course_id"]),
            "course_title": str(r.get("course_title") or ""),
        }
        for r in rows
    ]


async def resolve_chapter_info(
    db: AsyncSession, document_ids: list[str]
) -> dict[str, dict[str, str]]:
    ids = list({str(x) for x in document_ids if x})
    if not ids:
        return {}
    ph, params = _in_clause(ids, "doc")
    rows = (
        await db.execute(
            text(
                f"SELECT d.id, d.title, d.chapter_index, c.title AS course_title "
                f"FROM documents d JOIN courses c ON d.course_id = c.id "
                f"WHERE d.id IN ({ph})"
            ),
            params,
        )
    ).mappings().all()
    out: dict[str, dict[str, str]] = {}
    for r in rows:
        out[str(r["id"])] = {
            "document_title": str(r.get("title") or ""),
            "course_title": str(r.get("course_title") or ""),
            "chapter_label": f"第 {int(r.get('chapter_index') or 0)} 章 · {r.get('title') or ''}",
        }
    return out


async def resolve_bank_course_names(
    db: AsyncSession, course_ids: list[str]
) -> dict[str, str]:
    ids = list({str(x) for x in course_ids if x})
    if not ids:
        return {}
    ph, params = _in_clause(ids, "bc")
    rows = (
        await db.execute(
            text(f"SELECT id, name FROM bank_courses WHERE id IN ({ph})"), params
        )
    ).mappings().all()
    return {str(r["id"]): str(r.get("name") or "") for r in rows}


async def resolve_linked_course_titles(
    db: AsyncSession, linked_ids: list[str]
) -> dict[str, str]:
    ids = list({str(x) for x in linked_ids if x})
    if not ids:
        return {}
    ph, params = _in_clause(ids, "lc")
    rows = (
        await db.execute(
            text(f"SELECT id, title FROM courses WHERE id IN ({ph})"), params
        )
    ).mappings().all()
    return {str(r["id"]): str(r.get("title") or "") for r in rows}


async def linked_course_id_for_bank(db: AsyncSession, bank_id: str) -> str:
    row = (
        await db.execute(
            text(
                "SELECT bc.linked_course_id FROM bank_courses bc "
                "JOIN question_banks qb ON qb.bank_course_id = bc.id "
                "WHERE qb.id = :bid"
            ),
            {"bid": bank_id},
        )
    ).first()
    return str(row[0] or "") if row else ""


async def list_knowledge_point_targets(
    db: AsyncSession, course_id: str
) -> list[dict[str, Any]]:
    if not course_id:
        return []
    rows = (
        await db.execute(
            text(
                "SELECT kp.id, kp.title, d.id AS document_id, d.title AS document_title, "
                "c.id AS course_id, c.title AS course_title "
                "FROM knowledge_points kp "
                "JOIN documents d ON kp.document_id = d.id "
                "JOIN courses c ON d.course_id = c.id "
                "WHERE c.id = :cid "
                "ORDER BY d.chapter_index, d.id, kp.created_at, kp.title, kp.id"
            ),
            {"cid": course_id},
        )
    ).mappings().all()
    return [
        {
            "id": str(r["id"]),
            "title": str(r.get("title") or ""),
            "document_id": str(r["document_id"]),
            "document_title": str(r.get("document_title") or ""),
            "course_id": str(r["course_id"]),
            "course_title": str(r.get("course_title") or ""),
        }
        for r in rows
    ]


async def can_link_kp(db: AsyncSession, bank_id: str, kp_id: str) -> bool:
    course_id = await linked_course_id_for_bank(db, bank_id)
    if not course_id or not kp_id:
        return False
    row = (
        await db.execute(
            text(
                "SELECT 1 FROM knowledge_points kp "
                "JOIN documents d ON kp.document_id = d.id "
                "WHERE kp.id = :kp AND d.course_id = :cid LIMIT 1"
            ),
            {"kp": kp_id, "cid": course_id},
        )
    ).first()
    return row is not None


# ----------------------------------------------------
# DTO 装配
# ----------------------------------------------------
def question_out(
    row: Mapping[str, Any],
    *,
    include_explanation: bool = False,
    include_answer: bool = False,
    mastered: bool = False,
    last_answer: str = "",
    bank_name: str = "",
) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "seq": int(row.get("seq") or 0),
        "qtype": str(row.get("qtype") or ""),
        "title": str(row.get("title") or ""),
        "options": _options_list(row.get("options")),
        "difficulty": str(row.get("difficulty") or ""),
        "images": logic.parse_question_images(row.get("images")),
        "ai_explanation": str(row.get("ai_explanation") or "")
        if include_explanation
        else "",
        "is_favorite": _int_bool(row.get("is_favorite")),
        "is_key": _int_bool(row.get("is_key")),
        "is_slain": _int_bool(row.get("is_slain")),
        "mastered": bool(mastered),
        "knowledge_point_id": str(row.get("knowledge_point_id") or ""),
        "answer": str(row.get("answer") or "") if include_answer else "",
        "answer_raw": str(row.get("answer_raw") or "") if include_answer else "",
        "explanation": str(row.get("explanation") or "") if include_answer else "",
        "last_answer": last_answer or "",
        "bank_id": str(row.get("bank_id") or ""),
        "bank_name": bank_name or "",
    }


def wrong_out(
    row: Mapping[str, Any],
    *,
    mastered: bool = False,
    last_answer: str = "",
    bank_name: str = "",
    is_doubtful: bool = False,
) -> dict[str, Any]:
    data = question_out(
        row,
        include_explanation=True,
        include_answer=True,
        mastered=mastered,
        last_answer=last_answer,
        bank_name=bank_name,
    )
    data["answer"] = str(row.get("answer") or "")
    data["answer_raw"] = str(row.get("answer_raw") or "")
    data["explanation"] = str(row.get("explanation") or "")
    data["is_doubtful"] = bool(is_doubtful)
    return data


def attempt_result(
    att: Mapping[str, Any], q: Mapping[str, Any], *, grade_pending: bool = False
) -> dict[str, Any]:
    return {
        "attempt_id": str(att.get("id") or ""),
        "passed": bool(att.get("passed")),
        "is_doubtful": _int_bool(att.get("is_doubtful")),
        "user_answer": str(att.get("content") or ""),
        "answer": str(q.get("answer") or ""),
        "correct_answer": logic.format_correct_answer(q),
        "answer_raw": str(q.get("answer_raw") or ""),
        "explanation": str(q.get("explanation") or ""),
        "ai_explanation": str(q.get("ai_explanation") or ""),
        "grade_pending": bool(grade_pending),
    }


def _empty_stats() -> dict[str, Any]:
    return {
        "question_count": 0,
        "answered": 0,
        "new_count": 0,
        "attempts": 0,
        "correct": 0,
        "accuracy": 0,
        "wrong_count": 0,
        "today_wrong_count": 0,
        "by_type": {},
        "mastered_count": 0,
        "key_count": 0,
        "favorite_count": 0,
        "slain_count": 0,
    }


async def latest_attempts_multi(
    db: AsyncSession, bank_ids: list[str]
) -> dict[str, Mapping[str, Any]]:
    ids = [str(x) for x in bank_ids if x]
    if not ids:
        return {}
    ph, params = _in_clause(ids, "bid")
    rows = (
        await db.execute(
            text(
                f"SELECT * FROM bank_attempts WHERE bank_id IN ({ph}) "
                "AND is_revoked = 0 ORDER BY created_at ASC, id ASC"
            ),
            params,
        )
    ).mappings().all()
    latest: dict[str, Mapping[str, Any]] = {}
    for a in rows:
        latest[str(a["question_id"])] = a
    return latest


async def mastered_ids_multi(
    db: AsyncSession, bank_ids: list[str], threshold: Optional[int] = None
) -> set[str]:
    ids = [str(x) for x in bank_ids if x]
    if not ids:
        return set()
    if threshold is None:
        threshold = await get_mastery_threshold(db)
    ph, params = _in_clause(ids, "bid")
    rows = (
        await db.execute(
            text(
                f"SELECT question_id, passed, is_doubtful FROM bank_attempts "
                f"WHERE bank_id IN ({ph}) AND is_revoked = 0 "
                "ORDER BY created_at DESC, id DESC"
            ),
            params,
        )
    ).all()
    return logic.mastered_from_attempts(
        [(str(r[0]), bool(r[1]) and not bool(r[2])) for r in rows], threshold
    )


async def wrong_ids_multi(db: AsyncSession, bank_ids: list[str]) -> list[str]:
    latest = await latest_attempts_multi(db, bank_ids)
    return [
        qid
        for qid, a in latest.items()
        if (not bool(a.get("passed"))) or _int_bool(a.get("is_doubtful"))
    ]


async def stats_for_banks(db: AsyncSession, bank_ids: list[str]) -> dict[str, Any]:
    ids = list({str(x) for x in bank_ids if x})
    if not ids:
        return _empty_stats()
    today = local_today()
    threshold = await get_mastery_threshold(db)
    ph, params = _in_clause(ids, "bid")
    totals = (
        await db.execute(
            text(
                f"SELECT COUNT(*) AS n, "
                f"COALESCE(SUM(CASE WHEN passed = 1 THEN 1 ELSE 0 END), 0) AS ok "
                f"FROM bank_attempts WHERE bank_id IN ({ph}) AND is_revoked = 0"
            ),
            params,
        )
    ).mappings().one()
    total_attempts = int(totals["n"] or 0)
    correct_attempts = int(totals["ok"] or 0)

    latest_rows = (
        await db.execute(
            text(
                f"SELECT question_id, passed, is_doubtful, created_at FROM ("
                f"  SELECT question_id, passed, is_doubtful, created_at, "
                f"  ROW_NUMBER() OVER (PARTITION BY question_id "
                f"    ORDER BY created_at DESC, id DESC) AS rn "
                f"  FROM bank_attempts WHERE bank_id IN ({ph}) AND is_revoked = 0"
                f") WHERE rn = 1"
            ),
            params,
        )
    ).mappings().all()
    latest = {str(r["question_id"]): r for r in latest_rows}

    q_rows = (
        await db.execute(
            text(
                f"SELECT id, qtype, title, options, answer, is_key, is_favorite, is_slain "
                f"FROM bank_questions WHERE bank_id IN ({ph})"
            ),
            params,
        )
    ).mappings().all()
    mastered_ids = await mastered_ids_multi(db, ids, threshold)

    question_count = len(q_rows)
    answered = correct_latest = wrong_count = today_wrong_count = 0
    mastered_count = key_count = favorite_count = slain_count = 0
    by_type: dict[str, dict[str, int]] = {}
    for r in q_rows:
        qid = str(r["id"])
        slot = by_type.setdefault(str(r["qtype"]), {"total": 0, "wrong": 0})
        slot["total"] += 1
        if qid in latest:
            answered += 1
            ok = bool(latest[qid].get("passed"))
            doubt = _int_bool(latest[qid].get("is_doubtful"))
            if (not ok) or doubt:
                wrong_count += 1
                slot["wrong"] += 1
                created = parse_dt(latest[qid].get("created_at"))
                if created is not None and local_date_of(created) == today:
                    today_wrong_count += 1
            else:
                correct_latest += 1
        if qid in mastered_ids:
            mastered_count += 1
        if _int_bool(r.get("is_key")):
            key_count += 1
        if _int_bool(r.get("is_favorite")):
            favorite_count += 1
        if _int_bool(r.get("is_slain")):
            slain_count += 1

    new_count = question_count
    if q_rows and latest:
        fp_by_id = {str(r["id"]): logic.question_dedup_key(r) for r in q_rows}
        answered_fp = {fp_by_id[qid] for qid in latest if qid in fp_by_id}
        new_count = len({key for key in fp_by_id.values() if key not in answered_fp})

    return {
        "question_count": question_count,
        "answered": answered,
        "new_count": new_count,
        "attempts": total_attempts,
        "correct": correct_latest,
        "accuracy": round(correct_attempts / total_attempts * 100, 1)
        if total_attempts
        else 0,
        "wrong_count": wrong_count,
        "today_wrong_count": today_wrong_count,
        "by_type": by_type,
        "mastered_count": mastered_count,
        "key_count": key_count,
        "favorite_count": favorite_count,
        "slain_count": slain_count,
    }


async def bank_out(
    db: AsyncSession,
    bank: Mapping[str, Any],
    *,
    stats: Optional[dict[str, Any]] = None,
    chapter_map: Optional[dict[str, dict[str, str]]] = None,
    course_name_map: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    if stats is None:
        stats = await stats_for_banks(db, [str(bank["id"])])
    doc_id = str(bank.get("document_id") or "")
    if chapter_map is None:
        chapter_map = await resolve_chapter_info(db, [doc_id])
    info = chapter_map.get(doc_id, {})
    bc_id = str(bank.get("bank_course_id") or "")
    if course_name_map is None:
        course_name_map = await resolve_bank_course_names(db, [bc_id])
    return {
        "id": str(bank["id"]),
        "name": str(bank.get("name") or ""),
        "source_file": str(bank.get("source_file") or ""),
        "question_count": int(bank.get("question_count") or 0),
        "ai_prompt": str(bank.get("ai_prompt") or ""),
        "created_at": str(bank.get("created_at") or ""),
        "stats": stats,
        "bank_course_id": bc_id,
        "bank_course_name": course_name_map.get(bc_id, ""),
        "chapter_order": int(bank.get("chapter_order") or 0),
        "sort_order": int(bank.get("sort_order") or 0),
        "document_id": doc_id,
        "document_title": info.get("document_title", ""),
        "course_title": info.get("course_title", ""),
        "chapter_label": info.get("chapter_label", ""),
    }


async def bank_out_one(db: AsyncSession, bank: Mapping[str, Any]) -> dict[str, Any]:
    return await bank_out(db, bank)


async def _chapters_for_course(
    db: AsyncSession, course_id: str
) -> list[Mapping[str, Any]]:
    return list(
        (
            await db.execute(
                text(
                    "SELECT * FROM question_banks WHERE bank_course_id = :cid "
                    "ORDER BY chapter_order ASC, created_at ASC"
                ),
                {"cid": course_id},
            )
        ).mappings().all()
    )


async def bank_course_out_one(
    db: AsyncSession, course: Mapping[str, Any]
) -> dict[str, Any]:
    chapters = await _chapters_for_course(db, str(course["id"]))
    chapter_ids = [str(b["id"]) for b in chapters]
    chapter_map = await resolve_chapter_info(
        db, [str(b.get("document_id") or "") for b in chapters]
    )
    linked_map = await resolve_linked_course_titles(
        db, [str(course.get("linked_course_id") or "")]
    )
    course_name_map = {str(course["id"]): str(course.get("name") or "")}
    chapter_outs = []
    for b in chapters:
        stats = await stats_for_banks(db, [str(b["id"])])
        chapter_outs.append(
            await bank_out(
                db,
                b,
                stats=stats,
                chapter_map=chapter_map,
                course_name_map=course_name_map,
            )
        )
    agg_stats = await stats_for_banks(db, chapter_ids)
    return {
        "id": str(course["id"]),
        "name": str(course.get("name") or ""),
        "description": str(course.get("description") or ""),
        "linked_course_id": str(course.get("linked_course_id") or ""),
        "linked_course_title": linked_map.get(
            str(course.get("linked_course_id") or ""), ""
        ),
        "sort_order": int(course.get("sort_order") or 0),
        "chapter_count": len(chapters),
        "created_at": str(course.get("created_at") or ""),
        "updated_at": str(course.get("updated_at") or ""),
        "stats": agg_stats,
        "chapters": chapter_outs,
    }


async def list_bank_courses(
    db: AsyncSession, linked_course_id: Optional[str] = None
) -> list[dict[str, Any]]:
    if linked_course_id is not None:
        rows = (
            await db.execute(
                text(
                    "SELECT * FROM bank_courses WHERE linked_course_id = :lc "
                    "ORDER BY sort_order ASC, created_at DESC"
                ),
                {"lc": linked_course_id.strip()},
            )
        ).mappings().all()
    else:
        rows = (
            await db.execute(
                text(
                    "SELECT * FROM bank_courses ORDER BY sort_order ASC, created_at DESC"
                )
            )
        ).mappings().all()
    return [await bank_course_out_one(db, c) for c in rows]


async def list_banks(
    db: AsyncSession,
    document_id: Optional[str] = None,
    bank_course_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if document_id is not None:
        clauses.append("document_id = :doc")
        params["doc"] = document_id.strip()
    if bank_course_id is not None:
        clauses.append("bank_course_id = :bc")
        params["bc"] = bank_course_id.strip()
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = (
        await db.execute(
            text(
                f"SELECT * FROM question_banks {where} "
                "ORDER BY chapter_order ASC, sort_order ASC, created_at DESC"
            ),
            params,
        )
    ).mappings().all()
    chapter_map = await resolve_chapter_info(
        db, [str(b.get("document_id") or "") for b in rows]
    )
    course_name_map = await resolve_bank_course_names(
        db, [str(b.get("bank_course_id") or "") for b in rows]
    )
    out = []
    for b in rows:
        stats = await stats_for_banks(db, [str(b["id"])])
        out.append(
            await bank_out(
                db,
                b,
                stats=stats,
                chapter_map=chapter_map,
                course_name_map=course_name_map,
            )
        )
    return out


# ----------------------------------------------------
# 题库/课程写入
# ----------------------------------------------------
async def _insert_question(
    db: AsyncSession,
    *,
    bank_id: str,
    seq: int,
    q: Mapping[str, Any],
    now: str,
    qid: Optional[str] = None,
) -> str:
    question_id = qid or new_id()
    await db.execute(
        text(
            "INSERT INTO bank_questions "
            "(id, bank_id, seq, qtype, title, options, answer, answer_raw, difficulty, "
            " explanation, ai_explanation, images, knowledge_point_id, is_favorite, "
            " is_key, is_slain, created_at, updated_at) "
            "VALUES (:id, :bank_id, :seq, :qtype, :title, :options, :answer, :answer_raw, "
            "        :difficulty, :explanation, '', :images, '', 0, 0, 0, :created_at, :updated_at)"
        ),
        {
            "id": question_id,
            "bank_id": bank_id,
            "seq": int(seq),
            "qtype": q["qtype"],
            "title": q["title"],
            "options": json.dumps(q.get("options") or [], ensure_ascii=False),
            "answer": q.get("answer") or "",
            "answer_raw": q.get("answer_raw") or "",
            "difficulty": q.get("difficulty") or "",
            "explanation": q.get("explanation") or "",
            "images": json.dumps(q.get("images") or [], ensure_ascii=False),
            "created_at": now,
            "updated_at": now,
        },
    )
    return question_id


async def _archive_original(
    workspace: Optional[ServerLearningWorkspace],
    bank_id: str,
    source_file: str,
    file_bytes: bytes,
) -> None:
    if workspace is None or not file_bytes:
        return
    ext = "." + source_file.rsplit(".", 1)[-1].lower() if "." in source_file else ".bin"
    try:
        path = workspace.resolve_file(f"banks/{bank_id}/original{ext}")
        path.parent.mkdir(parents=True, exist_ok=True)
        for old in path.parent.glob("original.*"):
            if old.name != path.name:
                old.unlink(missing_ok=True)
        path.write_bytes(file_bytes)
    except Exception:  # noqa: BLE001
        logger.warning("题库原件归档失败：%s", bank_id, exc_info=True)


async def create_bank(
    db: AsyncSession,
    workspace: Optional[ServerLearningWorkspace],
    questions: list[dict[str, Any]],
    report: dict[str, Any],
    file_bytes: bytes = b"",
    *,
    document_id: str = "",
    bank_course_id: str = "",
    chapter_order: int = 0,
) -> Mapping[str, Any]:
    clean_course_id = (bank_course_id or "").strip()[:32]
    resolved_order = int(chapter_order or 0)
    if clean_course_id and resolved_order <= 0:
        resolved_order = await next_chapter_order(db, clean_course_id)
    elif not clean_course_id:
        resolved_order = 0
    bank_id = new_id()
    now = utcnow_iso()
    await db.execute(
        text(
            "INSERT INTO question_banks "
            "(id, name, source_file, question_count, ai_prompt, bank_course_id, "
            " chapter_order, sort_order, document_id, created_at, updated_at) "
            "VALUES (:id, :name, :source_file, :question_count, '', :bank_course_id, "
            "        :chapter_order, 0, :document_id, :created_at, :updated_at)"
        ),
        {
            "id": bank_id,
            "name": report.get("name") or "导入题库",
            "source_file": report.get("source_file") or "",
            "question_count": len(questions),
            "bank_course_id": clean_course_id,
            "chapter_order": resolved_order,
            "document_id": (document_id or "").strip()[:32],
            "created_at": now,
            "updated_at": now,
        },
    )
    for q in questions:
        await _insert_question(db, bank_id=bank_id, seq=int(q["seq"]), q=q, now=now)
    await _archive_original(workspace, bank_id, report.get("source_file") or "", file_bytes)
    row = await fetch_bank(db, bank_id)
    assert row is not None
    return row


async def create_empty_bank(
    db: AsyncSession, name: str, bank_course_id: str = ""
) -> Mapping[str, Any]:
    course_id = (bank_course_id or "").strip()
    chapter_order = 0
    if course_id:
        if await fetch_bank_course(db, course_id) is None:
            raise BankNotFoundError("指定的题库课程不存在")
        chapter_order = await next_chapter_order(db, course_id)
    bank_id = new_id()
    now = utcnow_iso()
    await db.execute(
        text(
            "INSERT INTO question_banks "
            "(id, name, source_file, question_count, ai_prompt, bank_course_id, "
            " chapter_order, sort_order, document_id, created_at, updated_at) "
            "VALUES (:id, :name, '', 0, '', :bank_course_id, :chapter_order, 0, '', :now, :now)"
        ),
        {
            "id": bank_id,
            "name": name,
            "bank_course_id": course_id,
            "chapter_order": chapter_order,
            "now": now,
        },
    )
    row = await fetch_bank(db, bank_id)
    assert row is not None
    return row


async def append_questions(
    db: AsyncSession, bank_id: str, questions: list[dict[str, Any]]
) -> int:
    if not questions:
        return 0
    row = (
        await db.execute(
            text(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq, COUNT(*) AS n "
                "FROM bank_questions WHERE bank_id = :bid"
            ),
            {"bid": bank_id},
        )
    ).mappings().one()
    max_seq = int(row["max_seq"] or 0)
    now = utcnow_iso()
    for i, q in enumerate(questions, 1):
        await _insert_question(db, bank_id=bank_id, seq=max_seq + i, q=q, now=now)
    count = int(
        (
            await db.execute(
                text("SELECT COUNT(*) FROM bank_questions WHERE bank_id = :bid"),
                {"bid": bank_id},
            )
        ).scalar_one()
    )
    await db.execute(
        text(
            "UPDATE question_banks SET question_count = :cnt, updated_at = :now WHERE id = :id"
        ),
        {"cnt": count, "now": now, "id": bank_id},
    )
    return len(questions)


async def update_bank(db: AsyncSession, bank_id: str, fields: dict[str, Any]) -> Mapping[str, Any]:
    bank = await require_bank(db, bank_id)
    updates: dict[str, Any] = {}
    if fields.get("name") is not None:
        updates["name"] = fields["name"]
    if fields.get("ai_prompt") is not None:
        updates["ai_prompt"] = fields["ai_prompt"]
    bank_course_id = bank.get("bank_course_id") or ""
    chapter_order = bank.get("chapter_order") or 0
    sort_order = bank.get("sort_order") or 0
    if fields.get("bank_course_id") is not None:
        new_bc = await normalize_bank_course_id(db, fields["bank_course_id"])
        old_bc = bank_course_id
        bank_course_id = new_bc
        updates["bank_course_id"] = new_bc
        if not new_bc:
            chapter_order = 0
            updates["chapter_order"] = 0
            if fields.get("sort_order") is None and new_bc != old_bc:
                sort_order = 0
                updates["sort_order"] = 0
        elif new_bc != old_bc:
            if fields.get("chapter_order") is None:
                chapter_order = await next_chapter_order(db, new_bc)
                updates["chapter_order"] = chapter_order
            if fields.get("sort_order") is None:
                sort_order = 0
                updates["sort_order"] = 0
    if fields.get("chapter_order") is not None:
        updates["chapter_order"] = (
            int(fields["chapter_order"]) if bank_course_id else 0
        )
    if fields.get("sort_order") is not None:
        updates["sort_order"] = max(0, int(fields["sort_order"]))
    if fields.get("document_id") is not None:
        updates["document_id"] = await normalize_document_id(db, fields["document_id"])
    if fields.get("question_count") is not None:
        updates["question_count"] = max(0, int(fields["question_count"]))
    if updates:
        updates["updated_at"] = utcnow_iso()
        sets = ", ".join(f"{k} = :{k}" for k in updates)
        await db.execute(
            text(f"UPDATE question_banks SET {sets} WHERE id = :bank_id"),
            {**updates, "bank_id": bank_id},
        )
    row = await fetch_bank(db, bank_id)
    assert row is not None
    return row


async def _remember_bank_deletions(db: AsyncSession, table: str, condition: str, params: dict) -> None:
    # 表名与条件来自本模块固定 SQL，值通过绑定参数传入。
    kind = {"bank_courses": "bank_course", "question_banks": "bank",
            "bank_questions": "bank_question", "bank_attempts": "bank_attempt"}[table]
    await db.execute(text(
        "INSERT OR REPLACE INTO tombstones (entity_type, entity_id, deleted_at) "
        f"SELECT :kind, id, :now FROM {table} WHERE {condition}"
    ), {**params, "kind": kind, "now": utcnow_iso()})


async def delete_bank(
    db: AsyncSession, workspace: Optional[ServerLearningWorkspace], bank_id: str
) -> None:
    bank = await fetch_bank(db, bank_id)
    if bank is None:
        return
    for table in ("bank_attempts", "bank_questions", "question_banks"):
        column = "id" if table == "question_banks" else "bank_id"
        await _remember_bank_deletions(db, table, column + " = :bid", {"bid": bank_id})
    await db.execute(
        text("DELETE FROM bank_attempts WHERE bank_id = :bid"), {"bid": bank_id}
    )
    await db.execute(
        text("DELETE FROM bank_questions WHERE bank_id = :bid"), {"bid": bank_id}
    )
    await db.execute(text("DELETE FROM question_banks WHERE id = :id"), {"id": bank_id})
    if workspace is not None:
        try:
            bank_dir = workspace.resolve_file(f"banks/{bank_id}")
            if bank_dir.exists():
                shutil.rmtree(bank_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            logger.warning("清理题库归档失败：%s", bank_id, exc_info=True)


async def delete_bank_course(
    db: AsyncSession,
    workspace: Optional[ServerLearningWorkspace],
    course_id: str,
    delete_banks: bool = False,
) -> None:
    course = await require_bank_course(db, course_id)
    children = await _chapters_for_course(db, course_id)
    if delete_banks:
        for b in children:
            await delete_bank(db, workspace, str(b["id"]))
    else:
        await db.execute(
            text(
                "UPDATE question_banks SET bank_course_id = '', chapter_order = 0, "
                "sort_order = 0, updated_at = :now WHERE bank_course_id = :cid"
            ),
            {"now": utcnow_iso(), "cid": course_id},
        )
    await _remember_bank_deletions(db, "bank_courses", "id = :id", {"id": course_id})
    await db.execute(text("DELETE FROM bank_courses WHERE id = :id"), {"id": course_id})


async def reorder_course_chapters(
    db: AsyncSession, course_id: str, bank_ids: list[str]
) -> None:
    chapters = await _chapters_for_course(db, course_id)
    by_id = {str(b["id"]): b for b in chapters}
    seen: set[str] = set()
    ordered: list[Mapping[str, Any]] = []
    for bid in bank_ids:
        s = str(bid or "").strip()
        if s in by_id and s not in seen:
            seen.add(s)
            ordered.append(by_id[s])
    for b in chapters:
        if str(b["id"]) not in seen:
            ordered.append(b)
    now = utcnow_iso()
    for idx, b in enumerate(ordered, start=1):
        await db.execute(
            text(
                "UPDATE question_banks SET chapter_order = :ord, updated_at = :now "
                "WHERE id = :id"
            ),
            {"ord": idx, "now": now, "id": str(b["id"])},
        )


async def reorder_bank_list(
    db: AsyncSession,
    items: list[dict[str, Any]],
    course_chapters: Optional[dict[str, list[str]]] = None,
) -> None:
    courses = (
        await db.execute(text("SELECT * FROM bank_courses"))
    ).mappings().all()
    all_banks = (
        await db.execute(text("SELECT * FROM question_banks"))
    ).mappings().all()
    course_by_id = {str(c["id"]): c for c in courses}
    standalone_banks = [
        b
        for b in all_banks
        if not (b.get("bank_course_id") or "")
        or (b.get("bank_course_id") or "") not in course_by_id
    ]
    now = utcnow_iso()
    if items:
        top_map: dict[tuple[str, str], Mapping[str, Any]] = {
            ("course", str(c["id"])): c for c in courses
        }
        for b in standalone_banks:
            top_map[("bank", str(b["id"]))] = b
        seen_top: set[tuple[str, str]] = set()
        ordered_top: list[Mapping[str, Any]] = []
        for it in items:
            key = (str(it.get("kind") or "").strip(), str(it.get("id") or "").strip())
            if key in top_map and key not in seen_top:
                seen_top.add(key)
                ordered_top.append(top_map[key])
        remaining = [obj for key, obj in top_map.items() if key not in seen_top]
        remaining.sort(key=lambda o: str(o.get("created_at") or ""), reverse=True)
        remaining.sort(key=lambda o: int(o.get("sort_order") or 0))
        ordered_top.extend(remaining)
        for idx, obj in enumerate(ordered_top, start=1):
            table = "bank_courses" if "linked_course_id" in obj else "question_banks"
            await db.execute(
                text(f"UPDATE {table} SET sort_order = :ord, updated_at = :now WHERE id = :id"),
                {"ord": idx, "now": now, "id": str(obj["id"])},
            )
    if course_chapters:
        for cid, bank_ids in course_chapters.items():
            if cid not in course_by_id:
                continue
            ch_list = [b for b in all_banks if (b.get("bank_course_id") or "") == cid]
            ch_list.sort(
                key=lambda b: (int(b.get("chapter_order") or 0), str(b.get("created_at") or ""))
            )
            by_id = {str(b["id"]): b for b in ch_list}
            seen_ch: set[str] = set()
            ordered_ch: list[Mapping[str, Any]] = []
            for bid in bank_ids:
                s = str(bid or "").strip()
                if s in by_id and s not in seen_ch:
                    seen_ch.add(s)
                    ordered_ch.append(by_id[s])
            for b in ch_list:
                if str(b["id"]) not in seen_ch:
                    ordered_ch.append(b)
            for idx, b in enumerate(ordered_ch, start=1):
                await db.execute(
                    text(
                        "UPDATE question_banks SET chapter_order = :ord, updated_at = :now "
                        "WHERE id = :id"
                    ),
                    {"ord": idx, "now": now, "id": str(b["id"])},
                )


async def create_bank_course(
    db: AsyncSession,
    name: str,
    description: str = "",
    linked_course_id: str = "",
) -> Mapping[str, Any]:
    linked = await normalize_linked_course_id(db, linked_course_id)
    course_id = new_id()
    now = utcnow_iso()
    await db.execute(
        text(
            "INSERT INTO bank_courses "
            "(id, name, description, linked_course_id, sort_order, created_at, updated_at) "
            "VALUES (:id, :name, :description, :linked, 0, :now, :now)"
        ),
        {
            "id": course_id,
            "name": name,
            "description": description,
            "linked": linked,
            "now": now,
        },
    )
    row = await fetch_bank_course(db, course_id)
    assert row is not None
    return row


async def update_bank_course(
    db: AsyncSession, course_id: str, fields: dict[str, Any]
) -> Mapping[str, Any]:
    await require_bank_course(db, course_id)
    updates: dict[str, Any] = {}
    if fields.get("name") is not None:
        updates["name"] = fields["name"]
    if fields.get("description") is not None:
        updates["description"] = fields["description"]
    if fields.get("linked_course_id") is not None:
        updates["linked_course_id"] = await normalize_linked_course_id(
            db, fields["linked_course_id"]
        )
    if updates:
        updates["updated_at"] = utcnow_iso()
        sets = ", ".join(f"{k} = :{k}" for k in updates)
        await db.execute(
            text(f"UPDATE bank_courses SET {sets} WHERE id = :cid"),
            {**updates, "cid": course_id},
        )
    row = await fetch_bank_course(db, course_id)
    assert row is not None
    return row


# ----------------------------------------------------
# 题目修改 / 标记 / 知识点 / 重判
# ----------------------------------------------------
async def _rejudge_question_attempts(
    db: AsyncSession, question: Mapping[str, Any]
) -> Optional[Mapping[str, Any]]:
    qid = str(question["id"])
    qtype = str(question.get("qtype") or "")
    if qtype == logic.QUESTION_ESSAY:
        return None
    rows = (
        await db.execute(
            text(
                "SELECT * FROM bank_attempts WHERE question_id = :qid "
                "ORDER BY created_at ASC, id ASC"
            ),
            {"qid": qid},
        )
    ).mappings().all()
    if not rows:
        return None
    now = utcnow_iso()
    for att in rows:
        submitted = [x.strip() for x in str(att.get("content") or "").split(",") if x.strip()]
        new_passed = logic.judge_answer(qtype, str(question.get("answer") or ""), submitted)
        if bool(att.get("passed")) != new_passed:
            await db.execute(
                text(
                    "UPDATE bank_attempts SET passed = :passed, updated_at = :now WHERE id = :id"
                ),
                {"passed": 1 if new_passed else 0, "now": now, "id": str(att["id"])},
            )
    last = rows[-1]
    return (
        await db.execute(
            text("SELECT * FROM bank_attempts WHERE id = :id"), {"id": str(last["id"])}
        )
    ).mappings().first()


async def update_question(
    db: AsyncSession,
    question_id: str,
    *,
    title: Optional[str] = None,
    options: Optional[list[str]] = None,
    answer: Optional[str] = None,
    explanation: Optional[str] = None,
    difficulty: Optional[str] = None,
    images: Optional[list[str]] = None,
    recalibrate_attempts: bool = True,
) -> tuple[Mapping[str, Any], Optional[Mapping[str, Any]]]:
    q = await require_question(db, question_id)
    qtype = str(q.get("qtype") or "")
    seq = int(q.get("seq") or 0)
    updates: dict[str, Any] = {}
    content_changed = False
    if title is not None and title.strip():
        updates["title"] = title.strip()
    if qtype == logic.QUESTION_JUDGE:
        updates["options"] = "[]"
        if answer is not None and answer.strip():
            clean = answer.strip().upper()
            if clean in ("A", "TRUE", "T", "对", "正确", "1", "YES", "√", "是"):
                ans_clean = "A"
            elif clean in ("B", "FALSE", "F", "错", "错误", "0", "NO", "×", "否"):
                ans_clean = "B"
            else:
                raise ValueError("判断题答案只能是正确(A)或错误(B)")
            if ans_clean != str(q.get("answer") or ""):
                content_changed = True
            updates["answer"] = ans_clean
            updates["answer_raw"] = "正确" if ans_clean == "A" else "错误"
    elif qtype == logic.QUESTION_ESSAY:
        updates["options"] = "[]"
        if answer is not None:
            ans_clean = answer.strip()
            if ans_clean != str(q.get("answer") or ""):
                content_changed = True
            updates["answer"] = ans_clean
            updates["answer_raw"] = ans_clean
    else:
        if options is not None:
            raw_opts = [opt.strip() for opt in options if opt.strip()]
            if len(raw_opts) < 2:
                raise ValueError("选择题至少需要保留 2 个有效选项")
            old_slots = _options_list(q.get("options"))
            old_slots = (old_slots + [""] * 8)[:8]
            nonempty_idx = [i for i, v in enumerate(old_slots) if str(v).strip()]
            new_slots = [""] * 8
            cursor_pos = 0
            for opt in raw_opts:
                if cursor_pos < len(nonempty_idx):
                    new_slots[nonempty_idx[cursor_pos]] = opt
                else:
                    nxt = next((i for i, v in enumerate(new_slots) if not str(v).strip()), None)
                    if nxt is None:
                        break
                    new_slots[nxt] = opt
                cursor_pos += 1
            new_options_json = json.dumps(new_slots, ensure_ascii=False)
            if new_options_json != str(q.get("options") or "[]"):
                content_changed = True
            updates["options"] = new_options_json
        if answer is not None and answer.strip():
            ans_norm = logic.normalize_answer(qtype, answer.strip(), seq)
            if ans_norm != str(q.get("answer") or ""):
                content_changed = True
            updates["answer"] = ans_norm
            updates["answer_raw"] = ans_norm.replace(",", "、")
    if explanation is not None:
        updates["explanation"] = explanation.strip()
    if difficulty is not None and difficulty.strip():
        updates["difficulty"] = difficulty.strip()
    if images is not None:
        updates["images"] = json.dumps(logic.validate_question_images(images), ensure_ascii=False)
    if content_changed:
        updates["ai_explanation"] = ""
    updates["updated_at"] = utcnow_iso()
    sets = ", ".join(f"{k} = :{k}" for k in updates)
    await db.execute(
        text(f"UPDATE bank_questions SET {sets} WHERE id = :qid"),
        {**updates, "qid": question_id},
    )
    fresh = await require_question(db, question_id)
    recalibrated = None
    if recalibrate_attempts and content_changed and qtype != logic.QUESTION_ESSAY:
        recalibrated = await _rejudge_question_attempts(db, fresh)
    return fresh, recalibrated


async def mark_question(
    db: AsyncSession,
    question_id: str,
    *,
    is_favorite: Optional[bool] = None,
    is_key: Optional[bool] = None,
    is_slain: Optional[bool] = None,
) -> Mapping[str, Any]:
    await require_question(db, question_id)
    sets: list[str] = []
    params: dict[str, Any] = {"qid": question_id, "now": utcnow_iso()}
    if is_favorite is not None:
        sets.append("is_favorite = :fav")
        params["fav"] = 1 if is_favorite else 0
    if is_key is not None:
        sets.append("is_key = :key")
        params["key"] = 1 if is_key else 0
    if is_slain is not None:
        sets.append("is_slain = :slain")
        params["slain"] = 1 if is_slain else 0
    if not sets:
        raise ValueError("至少需要提供 is_favorite / is_key / is_slain 中的一个字段")
    sets.append("updated_at = :now")
    await db.execute(
        text(f"UPDATE bank_questions SET {', '.join(sets)} WHERE id = :qid"), params
    )
    return await require_question(db, question_id)


async def set_question_knowledge_point(
    db: AsyncSession, question_id: str, kp_id: str
) -> Mapping[str, Any]:
    q = await require_question(db, question_id)
    kp_clean = (kp_id or "").strip()
    if kp_clean and not await can_link_kp(db, str(q["bank_id"]), kp_clean):
        raise ValueError("请选择当前关联学习课程中的知识点")
    await db.execute(
        text(
            "UPDATE bank_questions SET knowledge_point_id = :kp, updated_at = :now WHERE id = :qid"
        ),
        {"kp": kp_clean, "now": utcnow_iso(), "qid": question_id},
    )
    return await require_question(db, question_id)


async def knowledge_report(db: AsyncSession, bank_id: str) -> list[dict[str, Any]]:
    course_id = await linked_course_id_for_bank(db, bank_id)
    if not course_id:
        return []
    q_rows = (
        await db.execute(
            text(
                "SELECT q.id, q.knowledge_point_id FROM bank_questions q "
                "JOIN knowledge_points kp ON kp.id = q.knowledge_point_id "
                "JOIN documents d ON d.id = kp.document_id "
                "WHERE q.bank_id = :bid AND d.course_id = :cid"
            ),
            {"bid": bank_id, "cid": course_id},
        )
    ).mappings().all()
    kp_id_by_q = {str(r["id"]): str(r["knowledge_point_id"]) for r in q_rows}
    total_by_kp: dict[str, int] = {}
    for kp_id in kp_id_by_q.values():
        total_by_kp[kp_id] = total_by_kp.get(kp_id, 0) + 1
    if not total_by_kp:
        return []
    latest_rows = (
        await db.execute(
            text(
                "SELECT question_id, passed, is_doubtful FROM ("
                "  SELECT question_id, passed, is_doubtful, "
                "  ROW_NUMBER() OVER (PARTITION BY question_id "
                "    ORDER BY created_at DESC, id DESC) AS rn "
                "  FROM bank_attempts WHERE bank_id = :bid AND is_revoked = 0"
                ") WHERE rn = 1"
            ),
            {"bid": bank_id},
        )
    ).mappings().all()
    latest_by_q = {
        str(r["question_id"]): (bool(r["passed"]), _int_bool(r["is_doubtful"]))
        for r in latest_rows
    }
    answered_by_kp: dict[str, int] = {}
    wrong_by_kp: dict[str, int] = {}
    for qid, kp_id in kp_id_by_q.items():
        att = latest_by_q.get(qid)
        if att is None:
            continue
        answered_by_kp[kp_id] = answered_by_kp.get(kp_id, 0) + 1
        ok, doubt = att
        if (not ok) or doubt:
            wrong_by_kp[kp_id] = wrong_by_kp.get(kp_id, 0) + 1
    kp_ids = list(total_by_kp.keys())
    ph, params = _in_clause(kp_ids, "kp")
    titles = {
        str(r["id"]): str(r.get("title") or "")
        for r in (
            await db.execute(
                text(f"SELECT id, title FROM knowledge_points WHERE id IN ({ph})"), params
            )
        ).mappings().all()
    }
    items = []
    for kp_id, total in total_by_kp.items():
        answered = answered_by_kp.get(kp_id, 0)
        wrong = wrong_by_kp.get(kp_id, 0)
        accuracy = round((answered - wrong) / answered * 100, 1) if answered else 0.0
        items.append(
            {
                "knowledge_point_id": kp_id,
                "title": titles.get(kp_id) or "（知识点已删除）",
                "total_questions": total,
                "answered": answered,
                "wrong": wrong,
                "accuracy": accuracy,
            }
        )
    items.sort(
        key=lambda it: (
            -it["wrong"],
            it["accuracy"],
            it["title"],
            it["knowledge_point_id"],
        )
    )
    return items


# ----------------------------------------------------
# 替换重判
# ----------------------------------------------------
async def _bank_questions(db: AsyncSession, bank_id: str) -> list[Mapping[str, Any]]:
    return list(
        (
            await db.execute(
                text("SELECT * FROM bank_questions WHERE bank_id = :bid ORDER BY seq ASC, id ASC"),
                {"bid": bank_id},
            )
        ).mappings().all()
    )


async def analyze_bank_replacement(
    db: AsyncSession,
    bank: Mapping[str, Any],
    new_questions: list[dict[str, Any]],
    new_file_name: str,
    skipped_total: int = 0,
) -> dict[str, Any]:
    old_questions = await _bank_questions(db, str(bank["id"]))
    latest = await latest_attempts_multi(db, [str(bank["id"])])
    matched, added, removed = logic.align_questions_for_replacement(old_questions, new_questions)
    answered_retained = unanswered_retained = recalibrated_count = 0
    samples_recalibrated = []
    for old_q, nq in matched:
        att = latest.get(str(old_q["id"]))
        if att:
            answered_retained += 1
        else:
            unanswered_retained += 1
        if logic.replacement_content_changed(old_q, nq):
            recalibrated_count += 1
            if len(samples_recalibrated) < 5:
                sample = {
                    "title": nq["title"],
                    "qtype": nq["qtype"],
                    "old_answer": old_q.get("answer_raw") or old_q.get("answer") or "",
                    "new_answer": nq.get("answer_raw") or nq.get("answer") or "",
                    "user_answer": None,
                    "recalibrated_passed": None,
                }
                if att and nq["qtype"] != logic.QUESTION_ESSAY:
                    submitted = [
                        x.strip() for x in str(att.get("content") or "").split(",") if x.strip()
                    ]
                    sample["user_answer"] = str(att.get("content") or "")
                    sample["recalibrated_passed"] = logic.judge_answer(
                        nq["qtype"], nq["answer"], submitted
                    )
                samples_recalibrated.append(sample)
    return {
        "bank_id": str(bank["id"]),
        "bank_name": str(bank.get("name") or ""),
        "new_source_file": new_file_name,
        "current_total": len(old_questions),
        "new_total": len(new_questions),
        "matched_count": len(matched),
        "answered_retained": answered_retained,
        "unanswered_retained": unanswered_retained,
        "recalibrated_count": recalibrated_count,
        "removed_count": len(removed),
        "added_count": len(added),
        "skipped_total": skipped_total,
        "samples_recalibrated": samples_recalibrated,
        "samples_removed": [str(q.get("title") or "") for q in removed[:5]],
        "samples_added": [str(q.get("title") or "") for q in added[:5]],
    }


async def replace_bank_with_questions(
    db: AsyncSession,
    workspace: Optional[ServerLearningWorkspace],
    bank_id: str,
    new_questions: list[dict[str, Any]],
    new_file_name: str,
    file_bytes: bytes = b"",
) -> Mapping[str, Any]:
    bank = await require_bank(db, bank_id)
    old_questions = await _bank_questions(db, bank_id)
    matched, added, removed = logic.align_questions_for_replacement(old_questions, new_questions)
    matched_old_lookup: dict[int, Mapping[str, Any]] = {}
    for old_q, nq in matched:
        matched_old_lookup[id(nq)] = old_q

    if removed:
        removed_ids = [str(q["id"]) for q in removed]
        for i in range(0, len(removed_ids), 500):
            chunk = removed_ids[i : i + 500]
            ph, params = _in_clause(chunk, "rid")
            await _remember_bank_deletions(db, "bank_attempts", f"question_id IN ({ph})", params)
            await _remember_bank_deletions(db, "bank_questions", f"id IN ({ph})", params)
            await db.execute(
                text(f"DELETE FROM bank_attempts WHERE question_id IN ({ph})"), params
            )
            await db.execute(
                text(f"DELETE FROM bank_questions WHERE id IN ({ph})"), params
            )

    # 两阶段 seq 重排：先移到负数暂存位，避免 (bank_id, seq) 唯一索引冲突
    for i, old_q in enumerate(matched_old_lookup.values()):
        await db.execute(
            text("UPDATE bank_questions SET seq = :seq WHERE id = :id"),
            {"seq": -(i + 1), "id": str(old_q["id"])},
        )

    now = utcnow_iso()
    for seq_idx, nq in enumerate(new_questions, 1):
        old_q = matched_old_lookup.get(id(nq))
        if old_q is not None:
            qid = str(old_q["id"])
            content_changed = logic.replacement_content_changed(old_q, nq)
            options_json = json.dumps(nq["options"], ensure_ascii=False)
            updates: dict[str, Any] = {
                "seq": seq_idx,
                "title": nq["title"],
                "options": options_json,
                "difficulty": nq["difficulty"],
                "explanation": nq["explanation"],
                "updated_at": now,
            }
            incoming_images = nq.get("images") or []
            if incoming_images:
                updates["images"] = json.dumps(incoming_images, ensure_ascii=False)
            if content_changed:
                updates["answer"] = nq["answer"]
                updates["answer_raw"] = nq["answer_raw"]
                updates["ai_explanation"] = ""
            sets = ", ".join(f"{k} = :{k}" for k in updates)
            await db.execute(
                text(f"UPDATE bank_questions SET {sets} WHERE id = :qid"),
                {**updates, "qid": qid},
            )
            if content_changed and old_q.get("qtype") != logic.QUESTION_ESSAY:
                fresh = await require_question(db, qid)
                await _rejudge_question_attempts(db, fresh)
        else:
            await _insert_question(
                db, bank_id=bank_id, seq=seq_idx, q=nq, now=now
            )

    await db.execute(
        text(
            "UPDATE question_banks SET question_count = :cnt, source_file = :sf, "
            "updated_at = :now WHERE id = :bid"
        ),
        {
            "cnt": len(new_questions),
            "sf": new_file_name or str(bank.get("source_file") or ""),
            "now": now,
            "bid": bank_id,
        },
    )
    await _archive_original(workspace, bank_id, new_file_name, file_bytes)
    row = await fetch_bank(db, bank_id)
    assert row is not None
    return row


# ----------------------------------------------------
# 抽题
# ----------------------------------------------------
async def draw_round(
    db: AsyncSession, bank_ids: list[str], mode: str, size: int
) -> tuple[list[Mapping[str, Any]], int]:
    ids = [str(x) for x in bank_ids if x]
    if not ids:
        return [], 0
    bank_order = {bid: i for i, bid in enumerate(ids)}
    ph, params = _in_clause(ids, "bid")
    raw = (
        await db.execute(
            text(
                f"SELECT * FROM bank_questions WHERE bank_id IN ({ph}) "
                "ORDER BY seq ASC, id ASC"
            ),
            params,
        )
    ).mappings().all()
    all_questions = sorted(
        raw, key=lambda q: (bank_order.get(str(q["bank_id"]), 999999), int(q["seq"]))
    )
    if mode != "recite":
        all_questions = [q for q in all_questions if logic.has_answer_for_drill(q)]

    if mode == "wrong":
        wrong_id_set = set(await wrong_ids_multi(db, ids))
        candidates = [q for q in all_questions if str(q["id"]) in wrong_id_set]
        unique_candidates = logic.dedup_question_list(candidates)
    elif mode == "today_wrong":
        today = local_today()
        latest = await latest_attempts_multi(db, ids)
        today_wrong_ids: set[str] = set()
        for qid, att in latest.items():
            if bool(att.get("passed")) and not _int_bool(att.get("is_doubtful")):
                continue
            created = parse_dt(att.get("created_at"))
            if created is not None and local_date_of(created) == today:
                today_wrong_ids.add(qid)
        candidates = [q for q in all_questions if str(q["id"]) in today_wrong_ids]
        unique_candidates = logic.dedup_question_list(candidates)
    elif mode == "new":
        latest = await latest_attempts_multi(db, ids)
        attempted_ids = set(latest.keys())
        attempted_keys = {
            logic.question_dedup_key(q)
            for q in all_questions
            if str(q["id"]) in attempted_ids
        }
        candidates = [
            q
            for q in all_questions
            if str(q["id"]) not in attempted_ids
            and logic.question_dedup_key(q) not in attempted_keys
        ]
        unique_candidates = logic.dedup_question_list(candidates)
    elif mode == "essay":
        candidates = [q for q in all_questions if q.get("qtype") == logic.QUESTION_ESSAY]
        unique_candidates = logic.dedup_question_list(candidates)
    else:
        unique_candidates = logic.dedup_question_list(all_questions)

    pool_size = len(unique_candidates)
    if not unique_candidates:
        return [], 0
    if size and pool_size > size:
        picked = random.sample(unique_candidates, size)
    else:
        picked = list(unique_candidates)
        random.shuffle(picked)
    return picked, pool_size


# ----------------------------------------------------
# 作答 / 撤回 / 错题分组
# ----------------------------------------------------
async def submit_attempt(
    db: AsyncSession,
    *,
    question_id: str,
    content: list[str],
    is_doubtful: bool = False,
    self_passed: Optional[bool] = None,
    attempt_id: Optional[str] = None,
) -> dict[str, Any]:
    requested_id = (attempt_id or "").strip()
    if requested_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", requested_id):
        raise ValueError("attempt_id 格式无效")
    q = await fetch_question(db, question_id)
    if q is None:
        raise BankNotFoundError("题目不存在")
    # 锁内重读（调用方事务/写会话已 BEGIN IMMEDIATE）
    q = await require_question(db, question_id)
    qtype = str(q.get("qtype") or "")

    if requested_id:
        existing = (
            await db.execute(
                text("SELECT * FROM bank_attempts WHERE id = :id"), {"id": requested_id}
            )
        ).mappings().first()
        if existing is not None:
            if str(existing["question_id"]) != str(q["id"]):
                raise BankConflictError("attempt_id 已用于其他题目")
            if qtype == logic.QUESTION_ESSAY:
                existing_content = str(existing.get("content") or "")
                user_ans_check = "\n".join(x for x in content if x is not None).strip()
                if existing_content != user_ans_check:
                    raise BankConflictError(
                        "该作答已按原答案落库，如需修改请使用新的 attempt_id",
                        attempt_result(existing, q),
                    )
                if self_passed is not None and bool(existing.get("passed")) != bool(self_passed):
                    raise BankConflictError(
                        "该作答已按原自评结果落库，如需改评请重新提交",
                        attempt_result(existing, q),
                    )
            else:
                expected = ",".join(
                    x.strip().upper() for x in content if x and x.strip()
                )
                if str(existing.get("content") or "") != expected:
                    raise BankConflictError(
                        "该作答已按原答案落库，如需修改请使用新的 attempt_id",
                        attempt_result(existing, q),
                    )
            return attempt_result(existing, q)

    now = utcnow_iso()
    if qtype == logic.QUESTION_ESSAY:
        user_ans = "\n".join(x for x in content if x is not None).strip()
        if not user_ans:
            raise ValueError("请填写你的作答后再提交")
        if self_passed is None:
            return {
                "attempt_id": requested_id or "",
                "passed": False,
                "is_doubtful": bool(is_doubtful),
                "user_answer": user_ans,
                "answer": str(q.get("answer") or ""),
                "correct_answer": logic.format_correct_answer(q),
                "answer_raw": str(q.get("answer_raw") or ""),
                "explanation": str(q.get("explanation") or ""),
                "ai_explanation": str(q.get("ai_explanation") or ""),
                "grade_pending": True,
            }
        passed = bool(self_passed)
        att_id = requested_id or new_id()
        await db.execute(
            text(
                "INSERT INTO bank_attempts "
                "(id, bank_id, question_id, content, passed, is_doubtful, is_revoked, "
                " created_at, updated_at) "
                "VALUES (:id, :bid, :qid, :content, :passed, :doubt, 0, :now, :now)"
            ),
            {
                "id": att_id,
                "bid": str(q["bank_id"]),
                "qid": str(q["id"]),
                "content": user_ans,
                "passed": 1 if passed else 0,
                "doubt": 1 if is_doubtful else 0,
                "now": now,
            },
        )
        att = (
            await db.execute(
                text("SELECT * FROM bank_attempts WHERE id = :id"), {"id": att_id}
            )
        ).mappings().first()
        if passed and not is_doubtful:
            from server import profile_store

            await profile_store.auto_resolve_for_source(
                db, profile_store.MISCONCEPTION_SOURCE_BANK_QUESTION, str(q["id"])
            )
        return attempt_result(att, q)

    if not str(q.get("answer") or "").strip():
        raise ValueError(
            "该题尚未设置标准答案，无法自动判分。请先使用「AI 补答案」或点击「纠错」补充答案。"
        )
    passed = logic.judge_answer(qtype, str(q.get("answer") or ""), content)
    user_ans = ",".join(x.strip().upper() for x in content if x and x.strip())
    att_id = requested_id or new_id()
    await db.execute(
        text(
            "INSERT INTO bank_attempts "
            "(id, bank_id, question_id, content, passed, is_doubtful, is_revoked, "
            " created_at, updated_at) "
            "VALUES (:id, :bid, :qid, :content, :passed, :doubt, 0, :now, :now)"
        ),
        {
            "id": att_id,
            "bid": str(q["bank_id"]),
            "qid": str(q["id"]),
            "content": user_ans,
            "passed": 1 if passed else 0,
            "doubt": 1 if is_doubtful else 0,
            "now": now,
        },
    )
    att = (
        await db.execute(
            text("SELECT * FROM bank_attempts WHERE id = :id"), {"id": att_id}
        )
    ).mappings().first()
    if passed and not is_doubtful:
        from server import profile_store

        await profile_store.auto_resolve_for_source(
            db, profile_store.MISCONCEPTION_SOURCE_BANK_QUESTION, str(q["id"])
        )
    return attempt_result(att, q)


async def get_attempt_result(
    db: AsyncSession, attempt_id: str, question_id: str = ""
) -> dict[str, Any]:
    att = (
        await db.execute(
            text("SELECT * FROM bank_attempts WHERE id = :id"), {"id": attempt_id}
        )
    ).mappings().first()
    if att is None:
        raise BankNotFoundError("作答记录不存在")
    if question_id and str(att["question_id"]) != question_id:
        raise BankConflictError("attempt_id 已用于其他题目")
    q = await fetch_question(db, str(att["question_id"]))
    if q is None:
        raise BankNotFoundError("题目不存在或已被移除")
    return attempt_result(att, q)


async def revoke_attempt(db: AsyncSession, attempt_id: str) -> str:
    att = (
        await db.execute(
            text("SELECT * FROM bank_attempts WHERE id = :id"), {"id": attempt_id}
        )
    ).mappings().first()
    if att is None or _int_bool(att.get("is_revoked")):
        raise BankNotFoundError("作答记录不存在或已撤回")
    latest = (
        await db.execute(
            text(
                "SELECT id FROM bank_attempts WHERE question_id = :qid "
                "AND is_revoked = 0 ORDER BY created_at DESC, id DESC LIMIT 1"
            ),
            {"qid": str(att["question_id"])},
        )
    ).first()
    if latest is None or str(latest[0]) != attempt_id:
        raise BankConflictError("只能撤回本题最近一次作答")
    await db.execute(
        text(
            "UPDATE bank_attempts SET is_revoked = 1, updated_at = :now WHERE id = :id"
        ),
        {"now": utcnow_iso(), "id": attempt_id},
    )
    return str(att["question_id"])


ALLOWED_WRONG_GROUPS = ("unmastered", "mastered", "key", "favorite", "slain", "all")


async def wrong_questions(
    db: AsyncSession, bank_id: str, group: str = "unmastered"
) -> list[dict[str, Any]]:
    if group not in ALLOWED_WRONG_GROUPS:
        raise ValueError(
            f"未知分组：{group}（可选：{' / '.join(ALLOWED_WRONG_GROUPS)}）"
        )
    bank = await require_bank(db, bank_id)
    questions = await _bank_questions(db, bank_id)
    mastered_ids = await mastered_ids_multi(db, [bank_id])
    latest = await latest_attempts_multi(db, [bank_id])
    if group == "unmastered":
        wrong_ids = set(await wrong_ids_multi(db, [bank_id]))
        picked = logic.dedup_question_list([q for q in questions if str(q["id"]) in wrong_ids])
    elif group == "mastered":
        picked = logic.dedup_question_list(
            [q for q in questions if str(q["id"]) in mastered_ids]
        )
    elif group == "key":
        picked = [q for q in questions if _int_bool(q.get("is_key"))]
    elif group == "favorite":
        picked = [q for q in questions if _int_bool(q.get("is_favorite"))]
    elif group == "slain":
        picked = [q for q in questions if _int_bool(q.get("is_slain"))]
    else:
        picked = questions
    return [
        wrong_out(
            q,
            mastered=str(q["id"]) in mastered_ids,
            last_answer=str(latest[str(q["id"])].get("content") or "")
            if str(q["id"]) in latest
            else "",
            is_doubtful=_int_bool(latest[str(q["id"])].get("is_doubtful"))
            if str(q["id"]) in latest
            else False,
        )
        for q in picked
    ]


async def course_wrong_questions(
    db: AsyncSession, course_id: str, group: str = "unmastered"
) -> list[dict[str, Any]]:
    if group not in ALLOWED_WRONG_GROUPS:
        raise ValueError(
            f"未知分组：{group}（可选：{' / '.join(ALLOWED_WRONG_GROUPS)}）"
        )
    await require_bank_course(db, course_id)
    chapters = await _chapters_for_course(db, course_id)
    if not chapters:
        return []
    chapter_order = {str(b["id"]): i for i, b in enumerate(chapters)}
    chapter_name_map = {str(b["id"]): str(b.get("name") or "") for b in chapters}
    bank_ids = [str(b["id"]) for b in chapters]
    ph, params = _in_clause(bank_ids, "bid")
    raw_questions = (
        await db.execute(
            text(
                f"SELECT * FROM bank_questions WHERE bank_id IN ({ph}) "
                "ORDER BY seq ASC, id ASC"
            ),
            params,
        )
    ).mappings().all()
    questions = sorted(
        raw_questions,
        key=lambda q: (chapter_order.get(str(q["bank_id"]), 999999), int(q["seq"])),
    )
    mastered_ids = await mastered_ids_multi(db, bank_ids)
    latest = await latest_attempts_multi(db, bank_ids)
    if group == "unmastered":
        wrong_ids = set(await wrong_ids_multi(db, bank_ids))
        picked = logic.dedup_question_list(
            [q for q in questions if str(q["id"]) in wrong_ids]
        )
    elif group == "mastered":
        picked = logic.dedup_question_list(
            [q for q in questions if str(q["id"]) in mastered_ids]
        )
    elif group == "key":
        picked = [q for q in questions if _int_bool(q.get("is_key"))]
    elif group == "favorite":
        picked = [q for q in questions if _int_bool(q.get("is_favorite"))]
    elif group == "slain":
        picked = [q for q in questions if _int_bool(q.get("is_slain"))]
    else:
        picked = questions
    return [
        wrong_out(
            q,
            mastered=str(q["id"]) in mastered_ids,
            last_answer=str(latest[str(q["id"])].get("content") or "")
            if str(q["id"]) in latest
            else "",
            bank_name=chapter_name_map.get(str(q["bank_id"]), ""),
            is_doubtful=_int_bool(latest[str(q["id"])].get("is_doubtful"))
            if str(q["id"]) in latest
            else False,
        )
        for q in picked
    ]


# ----------------------------------------------------
# 抽轮响应 / 配图
# ----------------------------------------------------
async def question_images(
    db: AsyncSession, bank_ids: list[str], question_ids: list[str]
) -> dict[str, list[str]]:
    ids = [str(x) for x in bank_ids if x]
    if not ids or not question_ids:
        return {}
    ph, params = _in_clause(ids, "bid")
    qph, qparams = _in_clause([str(x) for x in question_ids], "qid")
    rows = (
        await db.execute(
            text(
                f"SELECT id, images FROM bank_questions "
                f"WHERE bank_id IN ({ph}) AND id IN ({qph})"
            ),
            {**params, **qparams},
        )
    ).mappings().all()
    return {str(r["id"]): logic.parse_question_images(r.get("images")) for r in rows}


def _round_empty_detail(mode: str, question_count: int, *, course: bool = False) -> str:
    if mode == "wrong":
        return "所选章节错题池为空" if course else f"错题池为空（共 {question_count} 题）"
    if mode == "today_wrong":
        return "今日错题为空，去刷题或重刷历史错题吧"
    if mode == "new":
        if course:
            return "所选章节新题已全部刷完（可切换【做题模式】综合复习）"
        return (
            f"新题已全部刷完（题库共 {question_count} 题均已作答过，"
            "可选择【做题模式】综合复习）"
        )
    if mode == "essay":
        return "所选章节暂无简答/主观题" if course else "该题库暂无简答/主观题"
    if course:
        return "所选章节暂无题目"
    return (
        "当前题库的客观题均缺少标准答案，请先使用「AI 补答案」或手动纠错补充后再刷题"
        if question_count > 0
        else "题库为空"
    )


async def bank_round(
    db: AsyncSession, bank_id: str, mode: str, size: int
) -> dict[str, Any]:
    bank = await require_bank(db, bank_id)
    questions, pool_size = await draw_round(db, [bank_id], mode, size)
    if not questions:
        raise ValueError(_round_empty_detail(mode, int(bank.get("question_count") or 0)))
    latest = await latest_attempts_multi(db, [bank_id])
    mastered_ids = await mastered_ids_multi(db, [bank_id])
    is_recite = mode == "recite"
    outs = [
        question_out(
            q,
            include_explanation=bool(
                str(q["id"]) in latest and bool(latest[str(q["id"])].get("passed"))
            ),
            include_answer=is_recite,
            mastered=str(q["id"]) in mastered_ids,
        )
        for q in questions
    ]
    return {
        "bank_id": bank_id,
        "mode": mode,
        "questions": outs,
        "wrong_pool_size": pool_size,
    }


async def course_round(
    db: AsyncSession, course_id: str, mode: str, size: int, bank_ids: Optional[list[str]]
) -> dict[str, Any]:
    await require_bank_course(db, course_id)
    chapters = await _chapters_for_course(db, course_id)
    if not chapters:
        raise ValueError("该题库课程暂无章节")
    chapter_name_map = {str(b["id"]): str(b.get("name") or "") for b in chapters}
    if bank_ids:
        allowed = {str(b["id"]) for b in chapters}
        wanted = set(str(x) for x in bank_ids)
        selected_ids = [str(b["id"]) for b in chapters if str(b["id"]) in wanted and str(b["id"]) in allowed]
        if not selected_ids:
            raise ValueError("请至少选择一个属于本课程的章节")
    else:
        selected_ids = [str(b["id"]) for b in chapters]
    questions, pool_size = await draw_round(db, selected_ids, mode, size)
    if not questions:
        raise ValueError(_round_empty_detail(mode, 0, course=True))
    latest = await latest_attempts_multi(db, selected_ids)
    mastered_ids = await mastered_ids_multi(db, selected_ids)
    is_recite = mode == "recite"
    outs = [
        question_out(
            q,
            include_explanation=bool(
                str(q["id"]) in latest and bool(latest[str(q["id"])].get("passed"))
            ),
            include_answer=is_recite,
            mastered=str(q["id"]) in mastered_ids,
            bank_name=chapter_name_map.get(str(q["bank_id"]), ""),
        )
        for q in questions
    ]
    return {
        "bank_id": f"course:{course_id}",
        "mode": mode,
        "questions": outs,
        "wrong_pool_size": pool_size,
    }


__all__ = [
    "ALLOWED_WRONG_GROUPS",
    "BankConflictError",
    "BankNotFoundError",
    "analyze_bank_replacement",
    "append_questions",
    "attempt_result",
    "bank_course_out_one",
    "bank_out",
    "bank_out_one",
    "bank_round",
    "can_link_kp",
    "course_round",
    "course_wrong_questions",
    "create_bank",
    "create_bank_course",
    "create_empty_bank",
    "delete_bank",
    "delete_bank_course",
    "draw_round",
    "fetch_bank",
    "fetch_bank_course",
    "fetch_question",
    "get_attempt_result",
    "get_mastery_threshold",
    "knowledge_report",
    "latest_attempts_multi",
    "linked_course_id_for_bank",
    "list_bank_courses",
    "list_banks",
    "list_chapter_options",
    "list_knowledge_point_targets",
    "list_linked_course_options",
    "mark_question",
    "mastered_ids_multi",
    "new_id",
    "next_chapter_order",
    "normalize_bank_course_id",
    "normalize_document_id",
    "normalize_linked_course_id",
    "question_images",
    "question_out",
    "reorder_bank_list",
    "reorder_course_chapters",
    "replace_bank_with_questions",
    "require_bank",
    "require_bank_course",
    "require_question",
    "resolve_bank_course_names",
    "resolve_chapter_info",
    "resolve_linked_course_titles",
    "revoke_attempt",
    "set_question_knowledge_point",
    "stats_for_banks",
    "submit_attempt",
    "update_bank",
    "update_bank_course",
    "update_question",
    "utcnow_iso",
    "wrong_ids_multi",
    "wrong_out",
    "wrong_questions",
]
