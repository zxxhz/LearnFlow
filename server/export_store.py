"""云端单课与账号导出（只读租户 learnflow.db / files，不含凭据）。"""
from __future__ import annotations

import html as html_mod
import io
import json
import re
import zipfile
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.mindmap import export_tree_to_markdown

from server.admin_db import now_iso
from server.annotations_store import annotation_out
from server.course_store import (
    course_out,
    document_out,
    fetch_courses,
    fetch_documents,
    read_document_markdown,
)
from server.workspace import ServerLearningWorkspace

_HTML_TMPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/github-markdown-css@5/github-markdown-light.css">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css">
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/contrib/auto-render.min.js"
  onload="renderMathInElement(document.body,{delimiters:[{left:'$$',right:'$$',display:true},{left:'$',right:'$',display:false}]});"></script>
<style>
  body { background:#f6f8fa; margin:0; padding:24px 0; }
  .markdown-body { max-width: 860px; margin: 0 auto; background:#fff; padding:48px 56px; border-radius:8px; box-shadow:0 1px 4px rgba(0,0,0,.08); }
  hr.chapter { margin: 48px 0; border:none; border-top:2px dashed #d0d7de; }
  @media print { body { background:#fff; padding:0; } .markdown-body { box-shadow:none; padding:0; max-width:none; } }
</style>
</head>
<body>
<article class="markdown-body">
__BODY__
</article>
</body>
</html>
"""


async def _done_documents(db: AsyncSession, course_id: str) -> list[Mapping[str, Any]]:
    docs = await fetch_documents(db, course_id)
    return [d for d in docs if (d.get("status") or "done") == "done"]


async def course_markdown(
    workspace: ServerLearningWorkspace, db: AsyncSession, course: Mapping[str, Any]
) -> str:
    parts = [f"# {course['title']}\n"]
    for d in await _done_documents(db, course["id"]):
        markdown = await read_document_markdown(workspace, db, d)
        parts.append(
            f"\n\n---\n\n## 第 {d['chapter_index']} 章 {d['title']}\n\n"
            f"{markdown.strip()}"
        )
    return "".join(parts) + "\n"


async def course_html(
    workspace: ServerLearningWorkspace, db: AsyncSession, course: Mapping[str, Any]
) -> str:
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": False, "typographer": True}).enable("table")
    parts = [f"<h1>{html_mod.escape(str(course['title']))}</h1>"]
    for d in await _done_documents(db, course["id"]):
        markdown = await read_document_markdown(workspace, db, d)
        parts.append(
            f"<hr class='chapter'><h2>第 {d['chapter_index']} 章 · "
            f"{html_mod.escape(str(d['title']))}</h2>"
        )
        parts.append(md.render(markdown))
    body = "\n".join(parts)
    escaped_title = html_mod.escape(str(course["title"]))
    return re.sub(
        r"__(TITLE|BODY)__",
        lambda m: escaped_title if m.group(1) == "TITLE" else body,
        _HTML_TMPL,
    )


async def course_notes_markdown(
    workspace: ServerLearningWorkspace, db: AsyncSession, course: Mapping[str, Any]
) -> str:
    docs = await _done_documents(db, course["id"])
    parts = [
        f"# 《{course['title']}》个人学习笔记与重点批注汇编\n\n",
        f"> 主题：{course.get('topic') or ''} | 涵盖章节：{len(docs)} 章\n\n",
        "## 目录大纲\n\n",
    ]
    for d in docs:
        parts.append(f"- 第 {d['chapter_index']} 章：{d['title']}\n")
    parts.append("\n---\n")
    for d in docs:
        parts.append(f"\n## 第 {d['chapter_index']} 章 {d['title']}\n")
        if d.get("summary"):
            parts.append(f"> **本章要点摘要**：{str(d['summary']).strip()}\n\n")
        anns = list(
            (
                await db.execute(
                    text(
                        "SELECT * FROM annotations WHERE document_id = :id "
                        "AND status = 'active' ORDER BY created_at ASC, id ASC"
                    ),
                    {"id": d["id"]},
                )
            ).mappings().all()
        )
        if not anns:
            parts.append("*(本章暂无划线与随笔批注)*\n\n")
            continue
        parts.append(f"### 🖍 本章划线与笔记（共 {len(anns)} 处）\n\n")
        for idx, ann in enumerate(anns, 1):
            parts.append(f"#### {idx}. 标注内容\n")
            parts.append(f"> {ann['exact']}\n\n")
            parts.append(f"- **高亮颜色**：`{ann['color']}`\n")
            if ann.get("note") and str(ann["note"]).strip():
                parts.append(f"- **📝 我的随笔批注**：{str(ann['note']).strip()}\n")
            parts.append("\n")
    return "".join(parts)


def _safe_export_name(value: Any, fallback: str = "untitled") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(value or "")).strip()
    cleaned = cleaned.strip(".")
    if not cleaned:
        return fallback
    return cleaned[:80]


def _loads_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else []


def _loads_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _export_bool_rows(rows: list[Mapping[str, Any]], bool_cols: tuple[str, ...]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        for col in bool_cols:
            if col in item and item[col] is not None:
                item[col] = bool(int(item[col]))
        out.append(item)
    return out


async def _export_rows(
    db: AsyncSession, sql: str, params: Optional[dict[str, Any]] = None
) -> list[Mapping[str, Any]]:
    return list((await db.execute(text(sql), params or {})).mappings().all())


async def build_account_export(
    workspace: ServerLearningWorkspace,
    db: AsyncSession,
    *,
    user_id: str,
    user_name: str,
) -> dict[str, Any]:
    """导出当前租户学习数据（课程/批注/练习/题库/复做/画像）；不含设置与密钥。"""
    course_rows = await fetch_courses(db)
    courses_out: list[dict[str, Any]] = []
    documents_out: list[dict[str, Any]] = []
    annotations_out: list[dict[str, Any]] = []
    for course in course_rows:
        courses_out.append(course_out(course))
        for doc in await fetch_documents(db, course["id"]):
            markdown = await read_document_markdown(workspace, db, doc)
            item = document_out(doc)
            item["content_md"] = markdown
            item["markdown"] = markdown
            documents_out.append(item)
        ann_rows = (
            await db.execute(
                text(
                    "SELECT a.* FROM annotations a "
                    "JOIN documents d ON d.id = a.document_id "
                    "WHERE d.course_id = :cid "
                    "ORDER BY a.created_at ASC, a.id ASC"
                ),
                {"cid": course["id"]},
            )
        ).mappings().all()
        annotations_out.extend(annotation_out(row) for row in ann_rows)

    # ---- 批次 3：课程练习 / 小测 / 复做 / 学习时长 ----
    exercises_out = _export_bool_rows(
        await _export_rows(
            db,
            "SELECT id, knowledge_point_id, document_id, kind, title, task_md, language, "
            "skeleton_code, expected_output, reference_answer, options, answer, quiz_id, "
            "order_index, hints, reference_code, is_hard_bone, parent_exercise_id, "
            "self_verified, teaching_files, created_at FROM exercises "
            "ORDER BY document_id, knowledge_point_id, order_index, created_at, id",
        ),
        ("is_hard_bone",),
    )
    exercise_attempts_out = _export_bool_rows(
        await _export_rows(
            db,
            "SELECT id, exercise_id, content, status, exit_code, stdout, stderr, "
            "duration_ms, passed, is_doubtful, feedback, created_at, is_revoked, updated_at "
            "FROM exercise_attempts ORDER BY created_at, id",
        ),
        ("passed", "is_doubtful", "is_revoked"),
    )
    quizzes_raw = await _export_rows(
        db,
        "SELECT id, document_id, course_id, kp_ids, title, created_at FROM quizzes "
        "ORDER BY created_at, id",
    )
    quizzes_out = []
    for q in quizzes_raw:
        item = dict(q)
        item["kp_ids"] = _loads_list(q.get("kp_ids"))
        quizzes_out.append(item)
    revisit_plans_out = _export_bool_rows(
        await _export_rows(
            db,
            "SELECT id, exercise_id, document_id, knowledge_point_id, source, status, "
            "next_date, interval_days, streak, last_done_date, skipped_date, is_manual, "
            "updated_at, created_at FROM revisit_plans ORDER BY created_at, id",
        ),
        ("is_manual",),
    )
    revisit_events_out = _export_bool_rows(
        await _export_rows(
            db,
            "SELECT id, plan_id, exercise_id, day, result, used_hint, used_answer, "
            "used_history, content, stdout, stderr, gap_days, status_after, created_at "
            "FROM revisit_events ORDER BY created_at, id",
        ),
        ("used_hint", "used_answer", "used_history"),
    )
    study_days_out = [
        dict(r)
        for r in await _export_rows(
            db, "SELECT day, seconds, updated_at FROM study_days ORDER BY day"
        )
    ]

    # ---- 批次 3：独立题库 ----
    bank_courses_out = [
        dict(r)
        for r in await _export_rows(
            db,
            "SELECT id, name, description, linked_course_id, sort_order, created_at, updated_at "
            "FROM bank_courses ORDER BY sort_order, created_at, id",
        )
    ]
    question_banks_out = [
        dict(r)
        for r in await _export_rows(
            db,
            "SELECT id, name, source_file, question_count, ai_prompt, bank_course_id, "
            "chapter_order, sort_order, document_id, created_at, updated_at "
            "FROM question_banks ORDER BY bank_course_id, chapter_order, sort_order, created_at, id",
        )
    ]
    bank_questions_raw = await _export_rows(
        db,
        "SELECT id, bank_id, seq, qtype, title, options, answer, answer_raw, difficulty, "
        "explanation, ai_explanation, images, knowledge_point_id, is_favorite, is_key, "
        "is_slain, created_at, updated_at FROM bank_questions ORDER BY bank_id, seq, id",
    )
    bank_questions_out = []
    for q in bank_questions_raw:
        item = dict(q)
        item["options"] = _loads_list(q.get("options"))
        item["images"] = _loads_list(q.get("images"))
        for col in ("is_favorite", "is_key", "is_slain"):
            item[col] = bool(int(item.get(col) or 0))
        bank_questions_out.append(item)
    bank_attempts_out = _export_bool_rows(
        await _export_rows(
            db,
            "SELECT id, bank_id, question_id, content, passed, is_doubtful, is_revoked, "
            "created_at, updated_at FROM bank_attempts ORDER BY created_at, id",
        ),
        ("passed", "is_doubtful", "is_revoked"),
    )

    # ---- 批次 3：学习者画像与认知盲区 ----
    profile_row = (
        await db.execute(
            text("SELECT * FROM learner_profiles WHERE id = 'local'")
        )
    ).mappings().first()
    learner_profile = None
    if profile_row is not None:
        learner_profile = {
            "id": str(profile_row["id"]),
            "background_summary": str(profile_row.get("background_summary") or ""),
            "socratic_mode": bool(int(profile_row.get("socratic_mode", 1) or 0)),
            "updated_at": str(profile_row.get("updated_at") or ""),
            "revision": int(profile_row.get("revision") or 0),
        }
    misconceptions_out = [
        dict(r)
        for r in await _export_rows(
            db,
            "SELECT id, topic, tag, evidence, status, resolved_at, scope, source_type, "
            "source_id, created_at FROM learner_misconceptions ORDER BY created_at, id",
        )
    ]

    # ---- 批次 4：本人思维导图与助教会话消息 ----
    mindmaps_out: list[dict[str, Any]] = []
    for row in await _export_rows(
        db, "SELECT * FROM mind_maps ORDER BY updated_at DESC, id"
    ):
        mindmaps_out.append(
            {
                "id": str(row["id"]),
                "title": str(row.get("title") or ""),
                "topic": str(row.get("topic") or ""),
                "root": _loads_dict(row.get("root")),
                "settings": _loads_dict(row.get("settings")),
                "source": str(row.get("source") or "manual"),
                "course_id": row.get("course_id"),
                "version": int(row.get("version") or 1),
                "created_at": str(row.get("created_at") or ""),
                "updated_at": str(row.get("updated_at") or ""),
            }
        )
    conversations_out = [
        {
            "id": str(r["id"]),
            "kind": str(r.get("kind") or ""),
            "annotation_id": r.get("annotation_id"),
            "context_type": str(r.get("context_type") or ""),
            "context_id": str(r.get("context_id") or ""),
            "created_at": str(r.get("created_at") or ""),
        }
        for r in await _export_rows(
            db, "SELECT * FROM conversations ORDER BY created_at, id"
        )
    ]
    messages_out = [
        {
            "id": str(r["id"]),
            "conversation_id": str(r["conversation_id"]),
            "role": str(r.get("role") or ""),
            "content": str(r.get("content") or ""),
            "meta": _loads_dict(r.get("meta")),
            "created_at": str(r.get("created_at") or ""),
        }
        for r in await _export_rows(
            db, "SELECT * FROM messages ORDER BY created_at, id"
        )
    ]

    return {
        "format_version": 1,
        "exported_at": now_iso(),
        "workspace_id": workspace.workspace_id,
        "user": {"id": user_id, "name": user_name},
        "courses": courses_out,
        "documents": documents_out,
        "annotations": annotations_out,
        "exercises": exercises_out,
        "exercise_attempts": exercise_attempts_out,
        "quizzes": quizzes_out,
        "revisit_plans": revisit_plans_out,
        "revisit_events": revisit_events_out,
        "study_days": study_days_out,
        "bank_courses": bank_courses_out,
        "question_banks": question_banks_out,
        "bank_questions": bank_questions_out,
        "bank_attempts": bank_attempts_out,
        "learner_profile": learner_profile,
        "learner_misconceptions": misconceptions_out,
        "mindmaps": mindmaps_out,
        "conversations": conversations_out,
        "messages": messages_out,
    }


def build_account_export_zip(payload: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("backup.json", json.dumps(payload, ensure_ascii=False, indent=2))
        courses_by_id = {
            str(c.get("id")): c
            for c in (payload.get("courses") or [])
            if isinstance(c, dict) and c.get("id")
        }
        used_paths: set[str] = set()
        for doc in payload.get("documents") or []:
            if not isinstance(doc, dict):
                continue
            cid = str(doc.get("course_id") or "")
            course = courses_by_id.get(cid, {})
            course_dir = _safe_export_name(course.get("title"), "未分类课程")
            chapter = int(doc.get("chapter_index") or 0)
            doc_title = _safe_export_name(doc.get("title"), str(doc.get("id") or "chapter"))
            rel = f"courses/{course_dir}/第{chapter:02d}章_{doc_title}.md"
            if rel in used_paths:
                rel = f"courses/{course_dir}/第{chapter:02d}章_{doc_title}_{str(doc.get('id') or '')[:6]}.md"
            used_paths.add(rel)
            content = str(doc.get("content_md") or doc.get("markdown") or "")
            zf.writestr(rel, content)
        for mm in payload.get("mindmaps") or []:
            if not isinstance(mm, dict):
                continue
            mm_title = _safe_export_name(mm.get("title"), "思维导图")
            mm_id = str(mm.get("id") or "")
            rel = f"mindmaps/{mm_title}.md"
            if rel in used_paths:
                rel = f"mindmaps/{mm_title}_{mm_id[:6]}.md"
            used_paths.add(rel)
            root = mm.get("root") if isinstance(mm.get("root"), dict) else {}
            if root:
                zf.writestr(rel, export_tree_to_markdown(root) + "\n")
    return buf.getvalue()
