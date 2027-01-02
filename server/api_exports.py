"""云端单课导出路由：export.md / export.html / export-notes.md。"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Response

from server.course_store import fetch_course
from server.export_store import course_html, course_markdown, course_notes_markdown
from server.workspace import get_current_server_workspace

router = APIRouter(tags=["exports"])


def _disposition(filename: str, fallback: str) -> str:
    encoded = quote(filename)
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _safe_title_filename(title: str, default: str = "course") -> str:
    cleaned = "".join(ch for ch in str(title or "") if ch.isalnum() or ch in "-_ ").strip()
    return cleaned or default


@router.get("/api/courses/{course_id}/export.md")
async def export_course_markdown(course_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        content = await course_markdown(workspace, db, course)
        safe = _safe_title_filename(course["title"])
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": _disposition(f"{safe}.md", "course.md")},
    )


@router.get("/api/courses/{course_id}/export.html")
async def export_course_html(course_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        page = await course_html(workspace, db, course)
        safe = _safe_title_filename(course["title"])
    return Response(
        content=page,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": _disposition(f"{safe}.html", "course.html")},
    )


@router.get("/api/courses/{course_id}/export-notes.md")
async def export_course_notes(course_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        course = await fetch_course(db, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="课程不存在")
        notes = await course_notes_markdown(workspace, db, course)
        safe = _safe_title_filename(course["title"])
    return Response(
        content=notes,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": _disposition(
                f"{safe}_学习笔记.md", "course-notes.md"
            )
        },
    )
