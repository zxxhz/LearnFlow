"""云端知识点持久化查询与下游影响汇总（对齐桌面前端 DTO）。"""
from __future__ import annotations

import json
from typing import Any, Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _parse_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return []
    return parsed if isinstance(parsed, list) else []


def knowledge_point_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "document_id": row["document_id"],
        "title": row["title"],
        "summary": row.get("summary") or "",
        "section_ids": [str(s) for s in _parse_list(row.get("section_ids"))],
        "tags": [str(t) for t in _parse_list(row.get("tags"))],
        "created_at": row.get("created_at") or "",
    }


async def list_knowledge_points(
    db: AsyncSession, document_id: str
) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM knowledge_points WHERE document_id = :doc_id "
                "ORDER BY created_at ASC, id ASC"
            ),
            {"doc_id": document_id},
        )
    ).mappings().all()
    return list(rows)


async def summarize_section_practice_impact(
    db: AsyncSession, document_id: str, section_id: str
) -> list[dict[str, Any]]:
    """云端当前无练习域；返回挂在该段上的知识点（练习数记 0）。"""
    affected: list[dict[str, Any]] = []
    for row in await list_knowledge_points(db, document_id):
        item = knowledge_point_out(row)
        if section_id not in item["section_ids"]:
            continue
        affected.append(
            {
                "kp_id": item["id"],
                "kp_title": item["title"],
                "exercise_count": 0,
                "language": "python",
            }
        )
    return affected


__all__ = [
    "knowledge_point_out",
    "list_knowledge_points",
    "summarize_section_practice_impact",
]
