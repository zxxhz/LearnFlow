"""云端批注 CRUD 存储（租户 learnflow.db，DTO 对齐桌面与前端）。"""
from __future__ import annotations

import uuid
from typing import Any, Mapping, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from server.admin_db import now_iso
from server.course_store import fetch_document


def new_id() -> str:
    return uuid.uuid4().hex


def annotation_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "document_id": row["document_id"],
        "section_id": row["section_id"],
        "version": int(row["version"]),
        "exact": row["exact"],
        "prefix": row.get("prefix") or "",
        "suffix": row.get("suffix") or "",
        "start_offset": int(row.get("start_offset") or 0),
        "end_offset": int(row.get("end_offset") or 0),
        "color": row.get("color") or "yellow",
        "note": row.get("note"),
        "status": row.get("status") or "active",
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
    }


async def fetch_annotation(
    db: AsyncSession, annotation_id: str
) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text("SELECT * FROM annotations WHERE id = :id"), {"id": annotation_id}
        )
    ).mappings().first()
    return row


async def list_annotations(
    db: AsyncSession, document_id: str
) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM annotations WHERE document_id = :id "
                "ORDER BY created_at ASC, id ASC"
            ),
            {"id": document_id},
        )
    ).mappings().all()
    return list(rows)


async def _section_exists(db: AsyncSession, document_id: str, section_id: str) -> bool:
    row = (
        await db.execute(
            text(
                "SELECT 1 FROM sections WHERE document_id = :doc_id AND id = :sec_id"
            ),
            {"doc_id": document_id, "sec_id": section_id},
        )
    ).first()
    return row is not None


async def create_annotation(
    db: AsyncSession,
    document_id: str,
    *,
    section_id: str,
    exact: str,
    prefix: str = "",
    suffix: str = "",
    start_offset: int = 0,
    end_offset: int = 0,
    color: str = "yellow",
    note: Optional[str] = None,
) -> tuple[Mapping[str, Any], str]:
    doc = await fetch_document(db, document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    if not exact.strip():
        raise HTTPException(status_code=400, detail="划线内容为空")
    if not await _section_exists(db, document_id, section_id):
        raise HTTPException(status_code=400, detail="划线位置无效，请刷新页面后重试")
    ann_id = new_id()
    conv_id = new_id()
    now = now_iso()
    await db.execute(
        text(
            "INSERT INTO annotations "
            "(id, document_id, section_id, version, exact, prefix, suffix, "
            " start_offset, end_offset, color, note, status, is_auto, created_at, updated_at) "
            "VALUES (:id, :doc_id, :section_id, :version, :exact, :prefix, :suffix, "
            "        :start_offset, :end_offset, :color, :note, 'active', 0, :now, :now)"
        ),
        {
            "id": ann_id,
            "doc_id": document_id,
            "section_id": section_id,
            "version": int(doc["version"]),
            "exact": exact,
            "prefix": prefix,
            "suffix": suffix,
            "start_offset": start_offset,
            "end_offset": end_offset,
            "color": color,
            "note": note,
            "now": now,
        },
    )
    await db.execute(
        text(
            "INSERT INTO conversations (id, kind, annotation_id, created_at) "
            "VALUES (:id, 'annotation', :ann_id, :now)"
        ),
        {"id": conv_id, "ann_id": ann_id, "now": now},
    )
    row = await fetch_annotation(db, ann_id)
    if row is None:
        raise HTTPException(status_code=500, detail="标注创建失败")
    return row, conv_id


async def update_annotation(
    db: AsyncSession,
    annotation_id: str,
    *,
    color: Optional[str] = None,
    note: Optional[str] = None,
    status: Optional[str] = None,
    anchor: Optional[Mapping[str, Any]] = None,
) -> Mapping[str, Any]:
    ann = await fetch_annotation(db, annotation_id)
    if ann is None:
        raise HTTPException(status_code=404, detail="标注不存在")
    updates: dict[str, Any] = {}
    if color is not None:
        updates["color"] = color
    if note is not None:
        updates["note"] = note
    if status is not None:
        updates["status"] = status
    if anchor is not None:
        section_id = str(anchor.get("section_id") or "")
        if not await _section_exists(db, ann["document_id"], section_id):
            raise HTTPException(status_code=400, detail="划线位置无效，请刷新页面后重试")
        updates.update(
            {
                "section_id": section_id,
                "exact": anchor.get("exact") or "",
                "prefix": anchor.get("prefix") or "",
                "suffix": anchor.get("suffix") or "",
                "start_offset": int(anchor.get("start_offset") or 0),
                "end_offset": int(anchor.get("end_offset") or 0),
                "status": "active",
            }
        )
    updates["updated_at"] = now_iso()
    set_clause = ", ".join(f"{col} = :{col}" for col in updates)
    await db.execute(
        text(f"UPDATE annotations SET {set_clause} WHERE id = :ann_id"),
        {**updates, "ann_id": annotation_id},
    )
    row = await fetch_annotation(db, annotation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="标注不存在")
    return row


async def delete_annotation(db: AsyncSession, annotation_id: str) -> None:
    ann = await fetch_annotation(db, annotation_id)
    if ann is None:
        raise HTTPException(status_code=404, detail="标注不存在")
    await db.execute(
        text("DELETE FROM conversations WHERE annotation_id = :id"),
        {"id": annotation_id},
    )
    await db.execute(
        text("DELETE FROM annotations WHERE id = :id"), {"id": annotation_id}
    )


async def get_or_create_conversation(db: AsyncSession, annotation_id: str) -> str:
    ann = await fetch_annotation(db, annotation_id)
    if ann is None:
        raise HTTPException(status_code=404, detail="标注不存在")
    row = (
        await db.execute(
            text("SELECT id FROM conversations WHERE annotation_id = :id"),
            {"id": annotation_id},
        )
    ).first()
    if row is not None:
        return str(row[0])
    conv_id = new_id()
    await db.execute(
        text(
            "INSERT OR IGNORE INTO conversations (id, kind, annotation_id, created_at) "
            "VALUES (:id, 'annotation', :ann_id, :now)"
        ),
        {"id": conv_id, "ann_id": annotation_id, "now": now_iso()},
    )
    row = (
        await db.execute(
            text("SELECT id FROM conversations WHERE annotation_id = :id"),
            {"id": annotation_id},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=500, detail="标注会话创建失败，请重试")
    return str(row[0])
