"""云端学习者画像与认知盲区持久化（批次 3 最后一轮）。

数据只存在认证租户的 ``learnflow.db``；DTO 与桌面对齐，不依赖桌面后端或旧 relay.db。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("server.profile_store")

DEFAULT_PROFILE_ID = "local"
MISCONCEPTION_SOURCE_EXERCISE = "exercise"
MISCONCEPTION_SOURCE_BANK_QUESTION = "bank_question"
MISCONCEPTION_SOURCE_CONVERSATION = "conversation"


class ProfileNotFoundError(LookupError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _int_bool(v: Any) -> bool:
    return bool(int(v or 0))


async def get_or_create_profile(
    db: AsyncSession, profile_id: str = DEFAULT_PROFILE_ID
) -> Mapping[str, Any]:
    row = (
        await db.execute(
            text("SELECT * FROM learner_profiles WHERE id = :id"), {"id": profile_id}
        )
    ).mappings().first()
    if row is not None:
        return row
    now = _now()
    await db.execute(
        text(
            "INSERT OR IGNORE INTO learner_profiles "
            "(id, background_summary, socratic_mode, updated_at, revision) "
            "VALUES (:id, '', 1, :now, 0)"
        ),
        {"id": profile_id, "now": now},
    )
    row = (
        await db.execute(
            text("SELECT * FROM learner_profiles WHERE id = :id"), {"id": profile_id}
        )
    ).mappings().first()
    if row is None:
        raise ProfileNotFoundError("学习者画像初始化失败")
    return row


async def _source_info(db: AsyncSession, source_type: str, source_id: str) -> tuple[str, str]:
    if not source_type or not source_id:
        return "", ""
    try:
        if source_type == MISCONCEPTION_SOURCE_EXERCISE:
            ex = (
                await db.execute(
                    text("SELECT title, document_id FROM exercises WHERE id = :id"),
                    {"id": source_id},
                )
            ).mappings().first()
            if ex is None:
                return "", ""
            label = f"闯关练习：{str(ex.get('title') or '')[:40]}"
            href = ""
            doc = (
                await db.execute(
                    text("SELECT course_id FROM documents WHERE id = :id"),
                    {"id": str(ex.get("document_id") or "")},
                )
            ).mappings().first()
            if doc is not None:
                href = f"/courses/{doc.get('course_id')}"
            return label, href
        if source_type == MISCONCEPTION_SOURCE_BANK_QUESTION:
            q = (
                await db.execute(
                    text("SELECT title, bank_id FROM bank_questions WHERE id = :id"),
                    {"id": source_id},
                )
            ).mappings().first()
            if q is None:
                return "", ""
            label = f"题库题目：{str(q.get('title') or '')[:40]}"
            href = f"/bank/{q.get('bank_id')}" if q.get("bank_id") else ""
            return label, href
        if source_type == MISCONCEPTION_SOURCE_CONVERSATION:
            conv = (
                await db.execute(
                    text("SELECT annotation_id FROM conversations WHERE id = :id"),
                    {"id": source_id},
                )
            ).mappings().first()
            if conv is not None and conv.get("annotation_id"):
                ann = (
                    await db.execute(
                        text("SELECT exact, document_id FROM annotations WHERE id = :id"),
                        {"id": str(conv["annotation_id"])},
                    )
                ).mappings().first()
                if ann is not None:
                    label = f"划线问答：{str(ann.get('exact') or '')[:40]}"
                    href = f"/read/{ann.get('document_id')}" if ann.get("document_id") else ""
                    return label, href
            return "划线问答", ""
    except Exception:  # noqa: BLE001
        logger.debug("解析盲区来源失败：%s/%s", source_type, source_id, exc_info=True)
    return "", ""


async def misconception_out(db: AsyncSession, row: Mapping[str, Any]) -> dict[str, Any]:
    source_type = str(row.get("source_type") or "")
    source_id = str(row.get("source_id") or "")
    label, href = await _source_info(db, source_type, source_id)
    return {
        "id": str(row["id"]),
        "topic": str(row.get("topic") or ""),
        "tag": str(row.get("tag") or ""),
        "evidence": str(row.get("evidence") or ""),
        "created_at": str(row.get("created_at") or ""),
        "scope": str(row.get("scope") or "general"),
        "source_type": source_type,
        "source_id": source_id,
        "source_label": label,
        "source_href": href,
    }


async def list_active_misconceptions(
    db: AsyncSession, *, limit: int = 20, scope: Optional[str] = None
) -> list[dict[str, Any]]:
    clauses = ["status = 'active'"]
    params: dict[str, Any] = {"limit": int(limit)}
    if scope:
        clauses.append("(scope = :scope OR scope = 'general')")
        params["scope"] = scope
    rows = (
        await db.execute(
            text(
                "SELECT * FROM learner_misconceptions WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at DESC, id DESC LIMIT :limit"
            ),
            params,
        )
    ).mappings().all()
    return [await misconception_out(db, r) for r in rows]


async def profile_out(
    db: AsyncSession, profile: Mapping[str, Any], *, misconception_limit: int = 20
) -> dict[str, Any]:
    misconceptions = await list_active_misconceptions(db, limit=misconception_limit)
    return {
        "id": str(profile["id"]),
        "background_summary": str(profile.get("background_summary") or ""),
        "socratic_mode": _int_bool(profile.get("socratic_mode", 1)),
        "updated_at": str(profile.get("updated_at") or ""),
        "misconceptions": misconceptions,
    }


async def update_profile(
    db: AsyncSession,
    *,
    background_summary: Optional[str] = None,
    socratic_mode: Optional[bool] = None,
) -> Mapping[str, Any]:
    profile = await get_or_create_profile(db)
    updates: dict[str, Any] = {}
    if background_summary is not None:
        updates["background_summary"] = background_summary.strip()
    if socratic_mode is not None:
        updates["socratic_mode"] = 1 if socratic_mode else 0
    updates["revision"] = int(profile.get("revision") or 0) + 1
    updates["updated_at"] = _now()
    sets = ", ".join(f"{k} = :{k}" for k in updates)
    await db.execute(
        text(f"UPDATE learner_profiles SET {sets} WHERE id = :id"),
        {**updates, "id": str(profile["id"])},
    )
    return await get_or_create_profile(db, str(profile["id"]))


async def reset_profile(db: AsyncSession) -> Mapping[str, Any]:
    profile = await get_or_create_profile(db)
    await db.execute(
        text(
            "UPDATE learner_profiles SET background_summary = '', socratic_mode = 1, "
            "revision = :rev, updated_at = :now WHERE id = :id"
        ),
        {
            "rev": int(profile.get("revision") or 0) + 1,
            "now": _now(),
            "id": str(profile["id"]),
        },
    )
    await db.execute(text("DELETE FROM learner_misconceptions"))
    return await get_or_create_profile(db, str(profile["id"]))


async def resolve_misconception(db: AsyncSession, misconception_id: str) -> None:
    row = (
        await db.execute(
            text("SELECT * FROM learner_misconceptions WHERE id = :id"),
            {"id": misconception_id},
        )
    ).mappings().first()
    if row is None:
        raise ProfileNotFoundError("认知盲区记录不存在")
    await db.execute(
        text(
            "UPDATE learner_misconceptions SET status = 'resolved', resolved_at = :now "
            "WHERE id = :id"
        ),
        {"now": _now(), "id": misconception_id},
    )


async def auto_resolve_for_source(
    db: AsyncSession, source_type: str, source_id: str
) -> int:
    if not source_type or not source_id:
        return 0
    result = await db.execute(
        text(
            "UPDATE learner_misconceptions SET status = 'resolved', resolved_at = :now "
            "WHERE source_type = :st AND source_id = :sid AND status = 'active'"
        ),
        {"now": _now(), "st": str(source_type)[:20], "sid": str(source_id)[:64]},
    )
    return int(result.rowcount or 0)


async def add_misconception(
    db: AsyncSession,
    *,
    topic: str,
    tag: str = "理解偏差",
    evidence: str = "",
    scope: str = "general",
    source_type: str = "",
    source_id: str = "",
) -> Optional[str]:
    """新增活跃盲区（同 scope/topic/tag 历史存在则不重复创建）。"""
    topic_clean = (topic or "").strip()[:100]
    if not topic_clean:
        return None
    tag_clean = (tag or "理解偏差").strip()[:100]
    scope_clean = (scope or "general").strip()[:20]
    existing = (
        await db.execute(
            text(
                "SELECT id FROM learner_misconceptions WHERE scope = :scope "
                "AND topic = :topic AND tag = :tag"
            ),
            {"scope": scope_clean, "topic": topic_clean, "tag": tag_clean},
        )
    ).first()
    if existing is not None:
        return None
    mid = uuid.uuid4().hex
    await db.execute(
        text(
            "INSERT INTO learner_misconceptions "
            "(id, topic, tag, evidence, status, resolved_at, scope, source_type, "
            " source_id, created_at) "
            "VALUES (:id, :topic, :tag, :evidence, 'active', NULL, :scope, :st, :sid, :now)"
        ),
        {
            "id": mid,
            "topic": topic_clean,
            "tag": tag_clean,
            "evidence": (evidence or "")[:128],
            "scope": scope_clean,
            "st": (source_type or "")[:20],
            "sid": (source_id or "")[:64],
            "now": _now(),
        },
    )
    return mid


__all__ = [
    "DEFAULT_PROFILE_ID",
    "MISCONCEPTION_SOURCE_BANK_QUESTION",
    "MISCONCEPTION_SOURCE_CONVERSATION",
    "MISCONCEPTION_SOURCE_EXERCISE",
    "ProfileNotFoundError",
    "add_misconception",
    "auto_resolve_for_source",
    "get_or_create_profile",
    "list_active_misconceptions",
    "misconception_out",
    "profile_out",
    "reset_profile",
    "resolve_misconception",
    "update_profile",
]
