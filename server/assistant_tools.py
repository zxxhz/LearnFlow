"""云端 AI 助教工具执行器（仅云端学习工具，租户 learnflow.db 真实落库）。

- 读工具直接执行，不触碰桌面/系统/文件/旧 relay.db/HTTP 隧道。
- 写工具必须经确认卡放行；确认时重校验账号会话代次、目标资源与版本，
  并通过 idempotency_keys 按 tool_call_id 去重，避免重复写入。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Mapping, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.assistant_tools import (
    CLOUD_READ_TOOLS,
    CLOUD_SENSITIVE_TOOLS,
    get_cloud_invalidation_keys,
)
from learnflow_core.workspace import WorkspaceError

from server import annotations_store, bank_store, insights_store, practice_store, profile_store
from server.admin_db import now_iso
from server.assistant_context import get_section_text
from server.assistant_store import (
    SKIPPED_TOOL_RESULT,
    expire_tool_call,
    fetch_conversation,
    find_pending_tool_call,
    finish_tool_call,
)
from server.course_store import (
    canonical_digest,
    fetch_course,
    fetch_courses,
    fetch_document,
    fetch_documents,
    fetch_sections,
    get_idempotency,
    insert_idempotency_placeholder,
    read_document_markdown,
    update_idempotency,
)
from server.generation_store import (
    fetch_active_task_for_course,
    fetch_latest_task_for_course,
)

logger = logging.getLogger("server.assistant_tools")

ALLOWED_ANNOTATION_COLORS = {"yellow", "green", "blue", "pink"}
ALLOWED_ANNOTATION_STATUS = {"active", "orphan"}


class CloudToolError(RuntimeError):
    """工具参数或目标校验失败（转成 tool_result.error，不抛给 HTTP 层）。"""


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _ref(label: str, href: str) -> dict[str, str]:
    return {"label": label, "href": href}


def _require_str(args: Mapping[str, Any], key: str, label: str) -> str:
    value = str(args.get(key) or "").strip()
    if not value:
        raise CloudToolError(f"缺少 {label}")
    return value


def _normalize_chapters(chapters: Any) -> list[dict[str, Any]]:
    if not isinstance(chapters, list) or not chapters:
        raise CloudToolError("chapters 必须是非空章节列表")
    normalized: list[dict[str, Any]] = []
    for ch in chapters[:40]:
        if not isinstance(ch, dict):
            continue
        title = str(ch.get("title") or "").strip()
        if not title:
            continue
        points_raw = ch.get("points") or []
        points = (
            [str(p).strip() for p in points_raw if str(p).strip()]
            if isinstance(points_raw, list)
            else []
        )
        normalized.append({"index": len(normalized) + 1, "title": title, "points": points})
    if not normalized:
        raise CloudToolError("章节列表里没有有效章标题")
    return normalized


# ====================================================
# 读工具
# ====================================================
async def _read_lookup_learned_section(
    db: AsyncSession, args: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    keyword = _require_str(args, "keyword", "检索关键词")
    exclude_doc = str(context.get("exclude_document_id") or "")
    like = f"%{keyword}%"
    params: dict[str, Any] = {"kw": like}
    exclude_clause = ""
    if exclude_doc:
        exclude_clause = " AND s.document_id != :exclude_doc"
        params["exclude_doc"] = exclude_doc
    rows = (
        await db.execute(
            text(
                "SELECT s.id AS section_id, s.document_id, s.heading_path, s.text_excerpt, "
                "       d.title AS document_title, d.chapter_index "
                "FROM sections s JOIN documents d ON d.id = s.document_id "
                "WHERE d.status = 'done' "
                "AND (d.title LIKE :kw OR COALESCE(d.summary, '') LIKE :kw "
                "     OR s.text_excerpt LIKE :kw OR s.heading_path LIKE :kw "
                "     OR EXISTS (SELECT 1 FROM knowledge_points kp WHERE kp.document_id = d.id "
                "         AND (kp.title LIKE :kw OR kp.summary LIKE :kw)))"
                + exclude_clause
                + " ORDER BY s.document_id ASC, s.order_index ASC LIMIT 40"
            ),
            params,
        )
    ).mappings().all()
    hits: list[dict[str, Any]] = []
    seen_docs: set[str] = set()
    for row in rows:
        doc_id = str(row["document_id"])
        if doc_id in seen_docs:
            continue
        try:
            hp = json.loads(row.get("heading_path") or "[]")
        except Exception:  # noqa: BLE001
            hp = []
        heading = " > ".join(str(x) for x in hp)
        excerpt = _clip(row.get("text_excerpt"), 500)
        if not excerpt:
            continue
        seen_docs.add(doc_id)
        hits.append(
            {
                "document_id": doc_id,
                "document_title": str(row.get("document_title") or ""),
                "chapter_index": int(row.get("chapter_index") or 0),
                "heading": heading,
                "excerpt": excerpt,
                "references": [
                    _ref(
                        f"关联已学：《{row.get('document_title') or ''}》"
                        + (f" · {heading}" if heading else ""),
                        f"/read/{doc_id}?section={row['section_id']}",
                    )
                ],
            }
        )
        if len(hits) >= 3:
            break
    if not hits:
        return {"status": "not_found", "message": f"没有在已学课程中检索到与「{keyword}」相关的章节"}
    return {"status": "success", "hits": hits}


async def _read_lookup_past_mistakes(
    db: AsyncSession, args: dict[str, Any]
) -> dict[str, Any]:
    keyword = _require_str(args, "keyword", "检索关键词")
    like = f"%{keyword}%"
    hits: list[dict[str, Any]] = []
    ex_rows = (
        await db.execute(
            text(
                "WITH ranked AS ("
                "  SELECT a.*, ROW_NUMBER() OVER ("
                "    PARTITION BY a.exercise_id ORDER BY a.created_at DESC, a.id DESC"
                "  ) AS rn FROM exercise_attempts a WHERE a.is_revoked = 0"
                "), latest AS (SELECT * FROM ranked WHERE rn = 1) "
                "SELECT l.content AS att_content, l.created_at AS att_created_at, "
                "       e.id AS ex_id, e.title AS ex_title, e.task_md AS ex_task, "
                "       e.knowledge_point_id AS kp_id, d.id AS doc_id, d.title AS doc_title "
                "FROM latest l JOIN exercises e ON e.id = l.exercise_id "
                "LEFT JOIN documents d ON d.id = e.document_id "
                "LEFT JOIN knowledge_points kp ON kp.id = e.knowledge_point_id "
                "WHERE (l.passed = 0 OR l.is_doubtful = 1) "
                "AND (e.title LIKE :kw OR e.task_md LIKE :kw OR l.content LIKE :kw "
                "     OR COALESCE(kp.title, '') LIKE :kw) "
                "ORDER BY l.created_at DESC LIMIT 6"
            ),
            {"kw": like},
        )
    ).mappings().all()
    for row in ex_rows:
        doc_id = str(row.get("doc_id") or "")
        kp_id = str(row.get("kp_id") or "")
        href = f"/read/{doc_id}?section={kp_id}" if doc_id else ""
        doc_title = str(row.get("doc_title") or "")
        hits.append(
            {
                "source": "course_exercise",
                "title": str(row.get("ex_title") or ""),
                "course": doc_title,
                "task_excerpt": _clip(row.get("ex_task"), 220),
                "user_answer_excerpt": _clip(row.get("att_content"), 220),
                "created_at": str(row.get("att_created_at") or ""),
                "references": [
                    _ref(
                        f"历史错题：{row.get('ex_title') or ''}"
                        + (f"（《{doc_title}》）" if doc_title else ""),
                        href,
                    )
                ],
            }
        )
        if len(hits) >= 3:
            break
    if len(hits) < 3:
        bank_rows = (
            await db.execute(
                text(
                    "WITH ranked AS ("
                    "  SELECT a.*, ROW_NUMBER() OVER ("
                    "    PARTITION BY a.question_id ORDER BY a.created_at DESC, a.id DESC"
                    "  ) AS rn FROM bank_attempts a WHERE a.is_revoked = 0"
                    "), latest AS (SELECT * FROM ranked WHERE rn = 1) "
                    "SELECT l.content AS att_content, l.created_at AS att_created_at, "
                    "       q.id AS q_id, q.seq AS q_seq, q.title AS q_title, "
                    "       q.answer AS q_answer, q.answer_raw AS q_answer_raw "
                    "FROM latest l JOIN bank_questions q ON q.id = l.question_id "
                    "WHERE (l.passed = 0 OR l.is_doubtful = 1) "
                    "AND (q.title LIKE :kw OR q.ai_explanation LIKE :kw "
                    "     OR q.explanation LIKE :kw) "
                    "ORDER BY l.created_at DESC LIMIT 6"
                ),
                {"kw": like},
            )
        ).mappings().all()
        for row in bank_rows:
            seq = int(row.get("q_seq") or 0)
            answer = str(row.get("q_answer_raw") or row.get("q_answer") or "")
            hits.append(
                {
                    "source": "bank_question",
                    "title": f"题库第 {seq} 题",
                    "course": "",
                    "task_excerpt": _clip(row.get("q_title"), 220),
                    "user_answer_excerpt": f"学员作答：{row.get('att_content') or ''}（正确答案：{answer}）",
                    "created_at": str(row.get("att_created_at") or ""),
                    "references": [
                        _ref(f"历史错题：题库第 {seq} 题", "/bank")
                    ],
                }
            )
            if len(hits) >= 3:
                break
    if not hits:
        return {"status": "not_found", "message": f"没有检索到与「{keyword}」相关的历史错题"}
    return {"status": "success", "hits": hits}


async def _read_search_learned_content(
    db: AsyncSession, args: dict[str, Any]
) -> dict[str, Any]:
    query = _require_str(args, "query", "检索词")
    rows = await insights_store.search_all(db, query, limit=8, kind="document")
    if not rows:
        return {"status": "not_found", "message": f"没有检索到与「{query}」相关的已学内容"}
    hits = []
    for r in rows[:6]:
        snippet = str(r.get("snippet") or "").replace("<mark>", "【").replace("</mark>", "】")
        hits.append(
            {
                "course": r.get("course_title", ""),
                "document_id": r.get("document_id", ""),
                "document_title": r.get("document_title", ""),
                "heading": r.get("heading", ""),
                "snippet": _clip(snippet, 400),
                "references": [
                    _ref(
                        f"原文：《{r.get('document_title', '')}》 · {r.get('heading', '')}",
                        f"/read/{r.get('document_id', '')}?section={r.get('section_id', '')}",
                    )
                ],
            }
        )
    return {"status": "success", "hits": hits}


async def _read_list_courses(db: AsyncSession) -> dict[str, Any]:
    rows = await fetch_courses(db)
    out = []
    for course in rows:
        docs = await fetch_documents(db, str(course["id"]))
        done_docs = sorted(
            (d for d in docs if (d.get("status") or "done") == "done"),
            key=lambda d: int(d.get("chapter_index") or 0),
        )
        out.append(
            {
                "id": str(course["id"]),
                "title": str(course.get("title") or ""),
                "status": str(course.get("status") or "ready"),
                "chapters_done": len(done_docs),
                "chapters_total": len(docs),
                "first_document_id": str(done_docs[0]["id"]) if done_docs else None,
            }
        )
    if not out:
        return {"status": "empty", "message": "学员还没有任何课程"}
    return {"status": "success", "courses": out}


async def _read_get_course_detail(
    db: AsyncSession, args: dict[str, Any]
) -> dict[str, Any]:
    course_id = _require_str(args, "course_id", "课程 ID")
    course = await fetch_course(db, course_id)
    if course is None:
        raise CloudToolError(f"未找到课程 {course_id}")
    docs = await fetch_documents(db, course_id)
    chapters = [
        {
            "document_id": str(d["id"]),
            "chapter_index": int(d.get("chapter_index") or 0),
            "title": str(d.get("title") or ""),
            "status": str(d.get("status") or "done"),
        }
        for d in docs
    ]
    refs = [
        _ref(f"阅读：第{c['chapter_index']}章《{c['title']}》", f"/read/{c['document_id']}")
        for c in chapters
        if c["status"] == "done"
    ][:6]
    return {
        "status": "success",
        "course": {
            "id": str(course["id"]),
            "title": str(course.get("title") or ""),
            "status": str(course.get("status") or "ready"),
        },
        "chapters": chapters,
        "references": refs,
    }


async def _read_read_document(
    workspace: Any, db: AsyncSession, args: dict[str, Any]
) -> dict[str, Any]:
    document_id = _require_str(args, "document_id", "文档 ID")
    section_id = str(args.get("section_id") or "").strip()
    doc = await fetch_document(db, document_id)
    if doc is None:
        raise CloudToolError(f"未找到章节文档 {document_id}")
    sections = await fetch_sections(db, document_id)
    sec_list = []
    for s in sections:
        try:
            hp = json.loads(s.get("heading_path") or "[]")
        except Exception:  # noqa: BLE001
            hp = []
        sec_list.append(
            {"section_id": str(s["id"]), "heading": " > ".join(str(x) for x in hp)}
        )
    doc_info = {
        "id": str(doc["id"]),
        "title": str(doc.get("title") or ""),
        "chapter_index": int(doc.get("chapter_index") or 0),
    }
    if section_id:
        content = await get_section_text(workspace, db, doc, section_id)
        return {
            "status": "success",
            "document": doc_info,
            "section_id": section_id,
            "content": _clip(content, 6000),
            "references": [
                _ref(f"原文：《{doc.get('title') or ''}》", f"/read/{doc['id']}?section={section_id}")
            ],
        }
    full = await read_document_markdown(workspace, db, doc)
    return {
        "status": "success",
        "document": doc_info,
        "sections": sec_list,
        "content": _clip(full, 6000),
        "note": "正文超长时已截断；需要某小节完整原文可用 section_id 精确读取",
        "references": [_ref(f"原文：《{doc.get('title') or ''}》", f"/read/{doc['id']}")],
    }


async def _read_list_exercises(
    db: AsyncSession, args: dict[str, Any]
) -> dict[str, Any]:
    document_id = _require_str(args, "document_id", "文档 ID")
    if await fetch_document(db, document_id) is None:
        raise CloudToolError("文档不存在")
    rows = await practice_store.list_exercises_for_document(db, document_id)
    out = []
    for it in rows:
        latest = it.get("latest_attempt") or {}
        passed = latest.get("passed") if isinstance(latest, dict) and latest else None
        out.append(
            {
                "id": str(it["id"]),
                "title": str(it.get("title") or ""),
                "kind": str(it.get("kind") or ""),
                "kp_title": str(it.get("kp_title") or ""),
                "passed": passed,
                "hard_bone": bool(it.get("is_hard_bone")),
            }
        )
    if not out:
        return {"status": "empty", "message": "该章还没有练习关卡"}
    return {"status": "success", "exercises": out}


async def _read_list_wrong_questions(db: AsyncSession) -> dict[str, Any]:
    rows = await practice_store.list_wrongbook(db)
    out = [
        {
            "id": str(it["id"]),
            "title": str(it.get("title") or ""),
            "kind": str(it.get("kind") or ""),
            "kp_title": str(it.get("kp_title") or ""),
            "document_id": str(it.get("document_id") or ""),
        }
        for it in rows[:12]
    ]
    if not out:
        return {"status": "empty", "message": "错题本是空的，学员最近没有未通过的练习"}
    return {
        "status": "success",
        "wrong_exercises": out,
        "references": [_ref("打开错题本", "/wrongbook")],
    }


async def _read_get_study_report(db: AsyncSession) -> dict[str, Any]:
    report = await insights_store.dashboard_summary(db)
    report.pop("heatmap", None)
    report.pop("study_days", None)
    return {"status": "success", "report": report}


async def _read_get_learner_profile(db: AsyncSession) -> dict[str, Any]:
    profile = await profile_store.get_or_create_profile(db)
    await db.commit()
    rows = await profile_store.list_active_misconceptions(db, limit=10)
    return {
        "status": "success",
        "background": _clip(profile.get("background_summary"), 800),
        "socratic_enabled": bool(int(profile.get("socratic_mode") or 0)),
        "misconceptions": [
            {
                "id": str(m["id"]),
                "topic": str(m.get("topic") or ""),
                "tag": str(m.get("tag") or ""),
                "evidence": _clip(m.get("evidence"), 200),
                "source_href": str(m.get("source_href") or ""),
            }
            for m in rows
        ],
    }


async def _read_list_banks(db: AsyncSession) -> dict[str, Any]:
    banks = await bank_store.list_banks(db)
    courses = await bank_store.list_bank_courses(db)
    if not banks and not courses:
        return {
            "status": "empty",
            "message": "还没有任何题库",
            "bank_courses": [],
            "banks": [],
        }
    course_out = [
        {
            "id": str(c["id"]),
            "name": str(c.get("name") or ""),
            "description": _clip(c.get("description"), 160),
            "linked_course_id": str(c.get("linked_course_id") or ""),
            "chapter_count": int(c.get("chapter_count") or 0),
            "bank_ids": [str(ch["id"]) for ch in (c.get("chapters") or [])],
        }
        for c in courses
    ]
    bank_out = [
        {
            "id": str(b["id"]),
            "name": str(b.get("name") or ""),
            "question_count": int(b.get("question_count") or 0),
            "bank_course_id": str(b.get("bank_course_id") or ""),
            "bank_course_name": str(b.get("bank_course_name") or ""),
            "chapter_order": int(b.get("chapter_order") or 0),
            "stats": b.get("stats") or {},
        }
        for b in banks
    ]
    return {
        "status": "success",
        "bank_courses": course_out,
        "banks": bank_out,
        "references": [_ref("打开题库", "/bank")],
    }


async def _read_draw_bank_round(
    db: AsyncSession, args: dict[str, Any]
) -> dict[str, Any]:
    bank_id = _require_str(args, "bank_id", "题库 ID")
    mode = str(args.get("mode") or "all").strip()
    if mode not in ("all", "new", "wrong"):
        raise CloudToolError("mode 只能是 all / new / wrong")
    try:
        size = int(args.get("size") or 5)
    except (TypeError, ValueError):
        size = 5
    size = max(1, min(size, 20))
    bank = await bank_store.fetch_bank(db, bank_id)
    if bank is None:
        raise CloudToolError(f"未找到题库 {bank_id}")
    questions, pool_size = await bank_store.draw_round(db, [bank_id], mode, size)
    out = []
    for q in questions:
        opts = q.get("options")
        try:
            parsed_opts = json.loads(opts) if isinstance(opts, str) and opts else []
        except Exception:  # noqa: BLE001
            parsed_opts = []
        out.append(
            {
                "question_id": str(q["id"]),
                "seq": int(q.get("seq") or 0),
                "qtype": str(q.get("qtype") or ""),
                "title": _clip(q.get("title"), 800),
                "options": parsed_opts if isinstance(parsed_opts, list) else [],
            }
        )
    return {
        "status": "success" if out else "empty",
        "mode": mode,
        "pool_size": int(pool_size),
        "questions": out,
        "references": [_ref(f"进入题库《{bank.get('name') or ''}》刷题", f"/bank/{bank_id}")],
    }


async def _read_list_annotations(
    db: AsyncSession, args: dict[str, Any]
) -> dict[str, Any]:
    document_id = _require_str(args, "document_id", "文档 ID")
    if await fetch_document(db, document_id) is None:
        raise CloudToolError("文档不存在")
    rows = await annotations_store.list_annotations(db, document_id)
    out = [
        {
            "id": str(a["id"]),
            "exact": _clip(a.get("exact"), 120),
            "color": str(a.get("color") or "yellow"),
            "note": _clip(a.get("note"), 200),
            "status": str(a.get("status") or "active"),
        }
        for a in rows
    ]
    return {"status": "success" if out else "empty", "annotations": out}


async def _read_inspect_exercise(
    db: AsyncSession, args: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    exercise_id = _require_str(args, "exercise_id", "练习题 ID")
    ex = await practice_store.fetch_exercise(db, exercise_id)
    if ex is None:
        raise CloudToolError(f"未找到 ID 为 {exercise_id} 的关卡")
    if str(context.get("guardrail") or "") == "socratic":
        return {
            "id": str(ex["id"]),
            "title": str(ex.get("title") or ""),
            "kind": str(ex.get("kind") or ""),
            "task": str(ex.get("task_md") or ""),
            "language": str(ex.get("language") or ""),
            "reference_hidden": True,
            "note": "学员当前练习未通过（启发式辅导场景），参考实现、预期输出与渐进提示已按防泄题策略隐藏；请基于题面与学员作答点拨思路。",
        }
    try:
        hints = json.loads(ex.get("hints") or "[]")
    except Exception:  # noqa: BLE001
        hints = []
    return {
        "id": str(ex["id"]),
        "title": str(ex.get("title") or ""),
        "kind": str(ex.get("kind") or ""),
        "task": str(ex.get("task_md") or ""),
        "language": str(ex.get("language") or ""),
        "expected_output": str(ex.get("expected_output") or ""),
        "reference_code": str(ex.get("reference_code") or ""),
        "hints": hints if isinstance(hints, list) else [],
    }


async def _read_render_math_plot(
    workspace: Any, args: dict[str, Any]
) -> dict[str, Any]:
    from learnflow_core.recompute import RecomputeKind
    from server.recompute_service import RecomputeFailedError, run_recompute

    expressions = _require_str(args, "expressions", "函数表达式")
    try:
        x_min = float(args.get("x_min", -10))
        x_max = float(args.get("x_max", 10))
    except (TypeError, ValueError) as exc:
        raise CloudToolError("x_min / x_max 必须是数字") from exc
    if x_min >= x_max:
        raise CloudToolError("x_min 必须小于 x_max")
    try:
        output = await run_recompute(
            RecomputeKind.MATH_RENDER,
            workspace.workspace_id,
            expressions.encode("utf-8"),
            {"x_min": x_min, "x_max": x_max},
        )
    except RecomputeFailedError as exc:
        raise CloudToolError(exc.error or "数学绘图失败，请检查表达式") from exc
    svg = output.get("svg") if isinstance(output, dict) else None
    if not isinstance(svg, str) or not svg.strip():
        raise CloudToolError("数学绘图未返回有效 SVG")
    return {
        "status": "success",
        "expressions": expressions,
        "x_min": x_min,
        "x_max": x_max,
        "plots": [{"svg": svg, "expressions": expressions}],
    }


async def _read_list_mindmaps(db: AsyncSession) -> dict[str, Any]:
    from server import mindmap_store

    rows = await mindmap_store.list_mindmaps(db)
    items = []
    for row in rows[:50]:
        root_raw = row.get("root") or "{}"
        node_count = 0
        try:
            root = json.loads(root_raw) if isinstance(root_raw, str) else root_raw

            def _count(node: Any) -> int:
                if not isinstance(node, dict):
                    return 0
                children = node.get("children")
                if not isinstance(children, list):
                    return 1
                return 1 + sum(_count(c) for c in children)

            node_count = _count(root)
        except Exception:  # noqa: BLE001
            node_count = 0
        items.append(
            {
                "id": str(row.get("id") or ""),
                "title": str(row.get("title") or ""),
                "course_id": str(row.get("course_id") or ""),
                "node_count": node_count,
                "updated_at": str(row.get("updated_at") or ""),
            }
        )
    return {
        "count": len(items),
        "mindmaps": items,
        "references": [_ref("打开思维导图", "/mindmap")] if items else [],
    }


async def _read_get_mindmap(db: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    from server import mindmap_store

    mindmap_id = _require_str(args, "mindmap_id", "思维导图 ID")
    row = await mindmap_store.fetch_mindmap(db, mindmap_id)
    if row is None:
        raise CloudToolError("思维导图不存在")
    root_raw = row.get("root") or "{}"
    try:
        root = json.loads(root_raw) if isinstance(root_raw, str) else root_raw
    except Exception:  # noqa: BLE001
        root = {}

    def _trim(node: Any, depth: int = 0) -> Any:
        if not isinstance(node, dict) or depth > 5:
            return None
        children = []
        if isinstance(node.get("children"), list) and depth < 5:
            for c in node["children"][:30]:
                trimmed = _trim(c, depth + 1)
                if trimmed is not None:
                    children.append(trimmed)
        return {
            "id": str(node.get("id") or ""),
            "label": _clip(node.get("label") or node.get("title") or "", 120),
            "children": children,
        }

    return {
        "id": str(row.get("id") or ""),
        "title": str(row.get("title") or ""),
        "version": int(row.get("version") or 1),
        "root": _trim(root),
        "references": [_ref(f"打开导图：{row.get('title') or ''}", f"/mindmap/{mindmap_id}")],
    }


async def _execute_read(
    db: AsyncSession,
    workspace: Any,
    name: str,
    args: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    if name == "lookup_learned_section":
        return await _read_lookup_learned_section(db, args, context)
    if name == "lookup_past_mistakes":
        return await _read_lookup_past_mistakes(db, args)
    if name == "search_learned_content":
        return await _read_search_learned_content(db, args)
    if name == "list_courses":
        return await _read_list_courses(db)
    if name == "get_course_detail":
        return await _read_get_course_detail(db, args)
    if name == "read_document":
        return await _read_read_document(workspace, db, args)
    if name == "list_exercises":
        return await _read_list_exercises(db, args)
    if name == "list_wrong_questions":
        return await _read_list_wrong_questions(db)
    if name == "get_study_report":
        return await _read_get_study_report(db)
    if name == "get_learner_profile":
        return await _read_get_learner_profile(db)
    if name == "list_banks":
        return await _read_list_banks(db)
    if name == "draw_bank_round":
        return await _read_draw_bank_round(db, args)
    if name == "list_annotations":
        return await _read_list_annotations(db, args)
    if name == "inspect_exercise":
        return await _read_inspect_exercise(db, args, context)
    if name == "render_math_plot":
        return await _read_render_math_plot(workspace, args)
    if name == "list_mindmaps":
        return await _read_list_mindmaps(db)
    if name == "get_mindmap":
        return await _read_get_mindmap(db, args)
    raise CloudToolError(f"未开放的云端读工具：{name}")


async def execute_cloud_read_tool(
    workspace: Any,
    name: str,
    args: dict[str, Any],
    context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if name not in CLOUD_READ_TOOLS:
        return {"error": f"云端 AI 助教不支持该工具：{name}"}
    try:
        async with workspace.session() as db:
            return await _execute_read(db, workspace, name, args or {}, context or {})
    except CloudToolError as exc:
        return {"error": str(exc)}
    except WorkspaceError as exc:
        return {"error": str(exc)}
    except HTTPException as exc:
        return {"error": str(exc.detail)}
    except Exception as exc:  # noqa: BLE001
        logger.exception("云端助教读工具执行异常：%s", name)
        return {"error": f"工具执行失败：{exc}"}


# ====================================================
# 写工具目标校验 / 版本快照
# ====================================================
async def _describe_target(
    workspace: Any,
    db: AsyncSession,
    name: str,
    args: dict[str, Any],
) -> dict[str, str]:
    if name == "create_annotation":
        document_id = _require_str(args, "document_id", "文档 ID")
        section_id = _require_str(args, "section_id", "小节 ID")
        exact = str(args.get("exact") or "").strip()
        if not exact:
            raise CloudToolError("划线原文为空")
        color = str(args.get("color") or "yellow")
        if color not in ALLOWED_ANNOTATION_COLORS:
            raise CloudToolError("高亮色只能是 yellow / green / blue / pink")
        doc = await fetch_document(db, document_id)
        if doc is None:
            raise CloudToolError("文档不存在")
        sec = (
            await db.execute(
                text("SELECT 1 FROM sections WHERE document_id = :did AND id = :sid"),
                {"did": document_id, "sid": section_id},
            )
        ).first()
        if sec is None:
            raise CloudToolError("文档或小节不存在（section_id 来自 read_document 返回）")
        text_content = await get_section_text(workspace, db, doc, section_id)
        if exact not in text_content:
            raise CloudToolError(
                "划线原文与小节文本不完全一致，请用 read_document 核对后逐字引用（含标点）"
            )
        return {
            "resource_type": "document",
            "resource_id": document_id,
            "version": f"v{int(doc.get('version') or 1)}",
        }

    if name == "update_annotation":
        annotation_id = _require_str(args, "annotation_id", "划线 ID")
        has_color = args.get("color") is not None
        has_status = args.get("status") is not None
        has_note = "note" in args and args.get("note") is not None
        if not (has_color or has_status or has_note):
            raise CloudToolError("没有提供任何要修改的字段（color/note/status）")
        if has_color and str(args.get("color")) not in ALLOWED_ANNOTATION_COLORS:
            raise CloudToolError("高亮色只能是 yellow / green / blue / pink")
        if has_status and str(args.get("status")) not in ALLOWED_ANNOTATION_STATUS:
            raise CloudToolError("状态只能是 active / orphan")
        ann = await annotations_store.fetch_annotation(db, annotation_id)
        if ann is None:
            raise CloudToolError("标注不存在")
        return {
            "resource_type": "annotation",
            "resource_id": annotation_id,
            "version": f"v{int(ann.get('version') or 1)}|{ann.get('updated_at') or ''}",
        }

    if name == "update_course_outline":
        course_id = _require_str(args, "course_id", "课程 ID")
        _normalize_chapters(args.get("chapters"))
        course = await fetch_course(db, course_id)
        if course is None:
            raise CloudToolError(f"未找到课程 {course_id}")
        if str(course.get("status") or "") == "generating":
            raise CloudToolError("课程正在生成中，暂不能修改大纲；请等生成完成后再试")
        active = await fetch_active_task_for_course(db, course_id)
        if active is not None:
            raise CloudToolError("生成任务正在进行中，无法修改大纲")
        latest = await fetch_latest_task_for_course(
            db, course_id, kinds=("course_generate", "chapter_regenerate")
        )
        if latest is not None and latest.get("status") == "interrupted":
            raise CloudToolError("存在中断的生成任务，请先确认重试或完成后再修改大纲")
        return {
            "resource_type": "course",
            "resource_id": course_id,
            "version": f"outline:{int(course.get('outline_version') or 1)}",
        }

    if name == "toggle_hard_bone":
        exercise_id = _require_str(args, "exercise_id", "练习题 ID")
        if "on" in args and args.get("on") is not None and not isinstance(args.get("on"), bool):
            raise CloudToolError("on 必须是布尔值")
        ex = await practice_store.fetch_exercise(db, exercise_id)
        if ex is None:
            raise CloudToolError("练习题不存在")
        return {
            "resource_type": "exercise",
            "resource_id": exercise_id,
            "version": f"hard:{int(ex.get('is_hard_bone') or 0)}",
        }

    if name == "correct_bank_question":
        question_id = _require_str(args, "question_id", "题目 ID")
        fields = [k for k in ("title", "options", "answer", "explanation") if args.get(k) is not None]
        if not fields:
            raise CloudToolError("没有提供任何要修改的题目字段")
        if args.get("options") is not None and not isinstance(args.get("options"), list):
            raise CloudToolError("options 必须是字符串数组")
        q = await bank_store.fetch_question(db, question_id)
        if q is None:
            raise CloudToolError(f"未找到题目 {question_id}")
        return {
            "resource_type": "bank_question",
            "resource_id": question_id,
            "version": f"updated:{q.get('updated_at') or ''}",
        }

    if name == "set_bank_prompt":
        bank_id = _require_str(args, "bank_id", "题库 ID")
        if args.get("prompt") is None:
            raise CloudToolError("缺少提示词内容")
        bank = await bank_store.fetch_bank(db, bank_id)
        if bank is None:
            raise CloudToolError(f"未找到题库 {bank_id}")
        return {
            "resource_type": "bank",
            "resource_id": bank_id,
            "version": f"updated:{bank.get('updated_at') or ''}",
        }

    if name == "update_learner_profile":
        background = args.get("background")
        socratic = args.get("socratic_enabled")
        if background is None and socratic is None:
            raise CloudToolError("没有提供任何要更新的字段")
        if socratic is not None and not isinstance(socratic, bool):
            raise CloudToolError("socratic_enabled 必须是布尔值")
        row = (
            await db.execute(
                text("SELECT revision FROM learner_profiles WHERE id = 'local'")
            )
        ).first()
        revision = int(row[0]) if row is not None and row[0] is not None else 0
        return {
            "resource_type": "learner_profile",
            "resource_id": "local",
            "version": f"rev:{revision}",
        }

    if name == "resolve_misconception":
        misconception_id = _require_str(args, "misconception_id", "盲区 ID")
        row = (
            await db.execute(
                text("SELECT * FROM learner_misconceptions WHERE id = :id"),
                {"id": misconception_id},
            )
        ).mappings().first()
        if row is None:
            raise CloudToolError("认知盲区记录不存在")
        if str(row.get("status") or "active") != "active":
            raise CloudToolError("该认知盲区已处理")
        return {
            "resource_type": "misconception",
            "resource_id": misconception_id,
            "version": f"status:{row.get('status') or 'active'}",
        }

    if name == "update_resource_title":
        kind = str(args.get("kind") or "")
        resource_id = _require_str(args, "id", "资源 ID")
        title = _require_str(args, "title", "新标题")
        if kind == "course":
            row = await fetch_course(db, resource_id)
            if row is None:
                raise CloudToolError("课程不存在")
            return {
                "resource_type": "course",
                "resource_id": resource_id,
                "version": f"updated:{row.get('updated_at') or ''}",
            }
        if kind == "bank":
            row = await bank_store.fetch_bank(db, resource_id)
            if row is None:
                raise CloudToolError("题库不存在")
            return {
                "resource_type": "bank",
                "resource_id": resource_id,
                "version": f"updated:{row.get('updated_at') or ''}",
            }
        if kind == "bank_course":
            row = await bank_store.fetch_bank_course(db, resource_id)
            if row is None:
                raise CloudToolError("题库课程不存在")
            return {
                "resource_type": "bank_course",
                "resource_id": resource_id,
                "version": f"updated:{row.get('updated_at') or ''}",
            }
        raise CloudToolError(f"不支持的资源类型：{kind}")

    if name == "delete_resource":
        kind = str(args.get("kind") or "")
        resource_id = _require_str(args, "id", "资源 ID")
        if kind == "bank":
            row = await bank_store.fetch_bank(db, resource_id)
            if row is None:
                raise CloudToolError("题库不存在")
            return {
                "resource_type": "bank",
                "resource_id": resource_id,
                "version": f"updated:{row.get('updated_at') or ''}",
            }
        if kind == "bank_course":
            row = await bank_store.fetch_bank_course(db, resource_id)
            if row is None:
                raise CloudToolError("题库课程不存在")
            return {
                "resource_type": "bank_course",
                "resource_id": resource_id,
                "version": f"updated:{row.get('updated_at') or ''}",
            }
        if kind == "exercise":
            row = await practice_store.fetch_exercise(db, resource_id)
            if row is None:
                raise CloudToolError("练习题不存在")
            return {
                "resource_type": "exercise",
                "resource_id": resource_id,
                "version": "digest:" + canonical_digest(dict(row)),
            }
        if kind == "quiz":
            row = (
                await db.execute(
                    text("SELECT * FROM quizzes WHERE id = :id"), {"id": resource_id}
                )
            ).mappings().first()
            if row is None:
                raise CloudToolError("小测不存在")
            return {
                "resource_type": "quiz",
                "resource_id": resource_id,
                "version": "digest:" + canonical_digest(dict(row)),
            }
        if kind == "annotation":
            row = await annotations_store.fetch_annotation(db, resource_id)
            if row is None:
                raise CloudToolError("标注不存在")
            return {
                "resource_type": "annotation",
                "resource_id": resource_id,
                "version": f"v{int(row.get('version') or 1)}|{row.get('updated_at') or ''}",
            }
        raise CloudToolError(f"不支持的资源类型：{kind}")

    raise CloudToolError(f"云端未开放该写工具：{name}")


async def prepare_cloud_tool(
    workspace: Any, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    """写工具确认前校验目标并生成版本快照与输入摘要。"""
    if name not in CLOUD_SENSITIVE_TOOLS:
        return {"error": f"不是需要确认的写工具：{name}"}
    try:
        async with workspace.session() as db:
            target = await _describe_target(workspace, db, name, args or {})
    except CloudToolError as exc:
        return {"error": str(exc)}
    except WorkspaceError as exc:
        return {"error": str(exc)}
    except HTTPException as exc:
        return {"error": str(exc.detail)}
    except Exception:  # noqa: BLE001
        logger.exception("写工具目标校验异常：%s", name)
        return {"error": "工具参数校验失败，请稍后重试"}
    digest = canonical_digest(
        {"tool": name, "args": args or {}, "target_version": target["version"]}
    )
    return {
        "resource_type": target["resource_type"],
        "resource_id": target["resource_id"],
        "version": target["version"],
        "input_digest": digest,
    }


# ====================================================
# 写工具执行（确认放行后）
# ====================================================
async def _perform_write_tool(
    db: AsyncSession,
    workspace: Any,
    name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    if name == "create_annotation":
        document_id = str(args.get("document_id") or "")
        section_id = str(args.get("section_id") or "")
        exact = str(args.get("exact") or "").strip()
        doc = await fetch_document(db, document_id)
        if doc is None:
            raise CloudToolError("文档不存在")
        text_content = await get_section_text(workspace, db, doc, section_id)
        pos = text_content.find(exact)
        if pos < 0:
            raise CloudToolError(
                "划线原文与小节文本不完全一致，请用 read_document 核对后逐字引用（含标点）"
            )
        row, conv_id = await annotations_store.create_annotation(
            db,
            document_id,
            section_id=section_id,
            exact=exact,
            prefix=text_content[max(0, pos - 30) : pos],
            suffix=text_content[pos + len(exact) : pos + len(exact) + 30],
            start_offset=pos,
            end_offset=pos + len(exact),
            color=str(args.get("color") or "yellow"),
            note=(str(args.get("note") or "").strip() or None),
        )
        return {
            "status": "success",
            "annotation_id": str(row["id"]),
            "conversation_id": conv_id,
            "references": [
                _ref(
                    f"查看《{doc.get('title') or ''}》划线",
                    f"/read/{doc['id']}?section={section_id}",
                )
            ],
        }

    if name == "update_annotation":
        annotation_id = str(args.get("annotation_id") or "")
        color = str(args["color"]) if args.get("color") is not None else None
        status = str(args["status"]) if args.get("status") is not None else None
        note = str(args["note"]) if "note" in args and args.get("note") is not None else None
        row = await annotations_store.update_annotation(
            db, annotation_id, color=color, note=note, status=status
        )
        return {
            "status": "success",
            "annotation": {
                "id": str(row["id"]),
                "color": str(row.get("color") or "yellow"),
                "note": _clip(row.get("note"), 120),
                "status": str(row.get("status") or "active"),
            },
            "references": [_ref("查看该章划线", f"/read/{row['document_id']}")],
        }

    if name == "update_course_outline":
        course_id = str(args.get("course_id") or "")
        normalized = _normalize_chapters(args.get("chapters"))
        course = await fetch_course(db, course_id)
        if course is None:
            raise CloudToolError(f"未找到课程 {course_id}")
        try:
            old_outline = json.loads(course.get("outline") or "[]")
        except Exception:  # noqa: BLE001
            old_outline = []
        if isinstance(old_outline, list) and canonical_digest(old_outline) == canonical_digest(normalized):
            return {
                "status": "success",
                "course_id": course_id,
                "chapters": [it["title"] for it in normalized],
                "note": "大纲内容未变化",
                "references": [_ref(f"打开课程《{course.get('title') or ''}》", f"/courses/{course_id}")],
            }
        new_version = int(course.get("outline_version") or 1) + 1
        now = now_iso()
        await db.execute(
            text(
                "UPDATE courses SET outline = :outline, outline_version = :version, "
                "chapter_count = :count, updated_at = :now WHERE id = :id"
            ),
            {
                "outline": json.dumps(normalized, ensure_ascii=False),
                "version": new_version,
                "count": len(normalized),
                "now": now,
                "id": course_id,
            },
        )
        return {
            "status": "success",
            "course_id": course_id,
            "chapters": [it["title"] for it in normalized],
            "note": "大纲已重写；对已生成章节的变更需重新生成本章才会生效（会重建该章派生数据）",
            "references": [_ref(f"打开课程《{course.get('title') or ''}》", f"/courses/{course_id}")],
        }

    if name == "toggle_hard_bone":
        exercise_id = str(args.get("exercise_id") or "")
        ex = await practice_store.fetch_exercise(db, exercise_id)
        if ex is None:
            raise CloudToolError("练习题不存在")
        current = int(ex.get("is_hard_bone") or 0)
        want = args.get("on")
        new_val = (1 if want else 0) if want is not None else (0 if current else 1)
        await db.execute(
            text("UPDATE exercises SET is_hard_bone = :v WHERE id = :id"),
            {"v": new_val, "id": exercise_id},
        )
        return {"status": "success", "hard_bone": bool(new_val)}

    if name == "correct_bank_question":
        question_id = str(args.get("question_id") or "")
        options = args.get("options")
        if options is not None and not isinstance(options, list):
            raise CloudToolError("options 必须是字符串数组")
        title = (str(args["title"]).strip() or None) if args.get("title") else None
        answer = (str(args["answer"]).strip().upper() or None) if args.get("answer") else None
        explanation = (str(args["explanation"]).strip() or None) if args.get("explanation") else None
        updated, _recalibrated = await bank_store.update_question(
            db,
            question_id,
            title=title,
            options=[str(o) for o in options] if options else None,
            answer=answer,
            explanation=explanation,
        )
        return {
            "status": "success",
            "question": {
                "id": str(updated["id"]),
                "seq": int(updated.get("seq") or 0),
                "title": _clip(updated.get("title"), 200),
                "answer": str(updated.get("answer_raw") or updated.get("answer") or ""),
            },
            "note": "已自动重判全部历史作答并更新错题池",
            "references": [_ref("查看题库", f"/bank/{updated.get('bank_id') or ''}")],
        }

    if name == "set_bank_prompt":
        bank_id = str(args.get("bank_id") or "")
        prompt = str(args.get("prompt") or "").strip()
        bank = await bank_store.fetch_bank(db, bank_id)
        if bank is None:
            raise CloudToolError(f"未找到题库 {bank_id}")
        await db.execute(
            text(
                "UPDATE question_banks SET ai_prompt = :prompt, updated_at = :now WHERE id = :id"
            ),
            {"prompt": prompt, "now": now_iso(), "id": bank_id},
        )
        return {
            "status": "success",
            "bank": {"id": bank_id, "name": str(bank.get("name") or "")},
            "note": "已设置为默认提示词" if not prompt else "自定义提示词已生效",
        }

    if name == "update_learner_profile":
        background = args.get("background")
        socratic = args.get("socratic_enabled")
        updated = await profile_store.update_profile(
            db,
            background_summary=(
                str(background).strip()[:2000] if background is not None else None
            ),
            socratic_mode=(bool(socratic) if socratic is not None else None),
        )
        return {
            "status": "success",
            "socratic_enabled": bool(int(updated.get("socratic_mode") or 0)),
        }

    if name == "resolve_misconception":
        misconception_id = str(args.get("misconception_id") or "")
        await profile_store.resolve_misconception(db, misconception_id)
        return {
            "status": "success",
            "note": "该盲区已标记为 resolved（保留作为演进查重依据）",
        }

    if name == "update_resource_title":
        kind = str(args.get("kind") or "")
        resource_id = str(args.get("id") or "")
        title = str(args.get("title") or "").strip()
        if not title:
            raise CloudToolError("新标题为空")
        now = now_iso()
        if kind == "course":
            row = await fetch_course(db, resource_id)
            if row is None:
                raise CloudToolError("课程不存在")
            await db.execute(
                text("UPDATE courses SET title = :title, updated_at = :now WHERE id = :id"),
                {"title": title[:200], "now": now, "id": resource_id},
            )
        elif kind == "bank":
            row = await bank_store.fetch_bank(db, resource_id)
            if row is None:
                raise CloudToolError("题库不存在")
            await db.execute(
                text(
                    "UPDATE question_banks SET name = :name, updated_at = :now WHERE id = :id"
                ),
                {"name": title[:120], "now": now, "id": resource_id},
            )
        elif kind == "bank_course":
            row = await bank_store.fetch_bank_course(db, resource_id)
            if row is None:
                raise CloudToolError("题库课程不存在")
            await db.execute(
                text(
                    "UPDATE bank_courses SET name = :name, updated_at = :now WHERE id = :id"
                ),
                {"name": title[:200], "now": now, "id": resource_id},
            )
        else:
            raise CloudToolError(f"不支持的资源类型：{kind}")
        return {"status": "success", "kind": kind, "id": resource_id, "title": title}

    if name == "delete_resource":
        kind = str(args.get("kind") or "")
        resource_id = str(args.get("id") or "")
        if kind == "bank":
            bank = await bank_store.fetch_bank(db, resource_id)
            if bank is None:
                raise CloudToolError("题库不存在")
            label = f"题库《{bank.get('name') or ''}》"
            await bank_store.delete_bank(db, workspace, resource_id)
        elif kind == "bank_course":
            bc = await bank_store.fetch_bank_course(db, resource_id)
            if bc is None:
                raise CloudToolError("题库课程不存在")
            label = f"题库课程《{bc.get('name') or ''}》"
            await bank_store.delete_bank_course(db, workspace, resource_id, delete_banks=False)
        elif kind == "exercise":
            if not await practice_store.delete_exercise_tree(db, resource_id):
                raise CloudToolError("练习题不存在")
            label = "练习题"
        elif kind == "quiz":
            await practice_store.delete_quiz_rows(db, resource_id)
            label = "小测"
        elif kind == "annotation":
            await annotations_store.delete_annotation(db, resource_id)
            label = "划线批注"
        else:
            raise CloudToolError(f"不支持的资源类型：{kind}")
        return {"status": "success", "deleted": label, "note": f"{label} 已删除"}

    raise CloudToolError(f"云端未开放该写工具：{name}")


async def execute_cloud_write_tool(
    workspace: Any, call_row: Mapping[str, Any]
) -> dict[str, Any]:
    """在确认放行后执行写工具：重校验账号/资源/版本并按 tool_call_id 去重。"""
    name = str(call_row.get("tool_name") or "")
    if name not in CLOUD_SENSITIVE_TOOLS:
        return {"error": f"云端未开放该写工具：{name}"}
    args = call_row.get("args") if isinstance(call_row.get("args"), dict) else {}
    call_id = str(call_row.get("id") or "")
    stored_type = str(call_row.get("target_resource_type") or "")
    stored_id = str(call_row.get("target_resource_id") or "")
    stored_version = str(call_row.get("target_version") or "")
    digest = str(call_row.get("input_digest") or "") or canonical_digest(
        {"tool": name, "args": args, "target_version": stored_version}
    )
    operation = f"assistant.tool.{name}"
    attempts = 0
    while True:
        attempts += 1
        try:
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                existing = await get_idempotency(db, operation, call_id)
                if existing is not None:
                    if existing["input_digest"] != digest:
                        await db.rollback()
                        return {"error": "工具调用参数与记录不一致"}
                    if existing["response_json"]:
                        payload = json.loads(existing["response_json"])
                        await db.rollback()
                        return payload
                    await db.rollback()
                    return {"error": "工具调用正在执行中，请稍后重试"}
                try:
                    current = await _describe_target(workspace, db, name, args)
                except CloudToolError as exc:
                    await db.rollback()
                    return {"error": str(exc)}
                if (
                    current["resource_type"] != stored_type
                    or current["resource_id"] != stored_id
                    or current["version"] != stored_version
                ):
                    await db.rollback()
                    return {"error": "目标资源已发生变化（版本冲突），请刷新后重试"}
                placeholder = await insert_idempotency_placeholder(
                    db, operation, call_id, digest
                )
                if placeholder is not None:
                    await db.rollback()
                    if placeholder["input_digest"] != digest:
                        return {"error": "工具调用参数与记录不一致"}
                    if placeholder["response_json"]:
                        return json.loads(placeholder["response_json"])
                    return {"error": "工具调用正在执行中，请稍后重试"}
                try:
                    payload = await _perform_write_tool(db, workspace, name, args)
                except CloudToolError as exc:
                    await db.rollback()
                    return {"error": str(exc)}
                except HTTPException as exc:
                    await db.rollback()
                    return {"error": str(exc.detail)}
                except ValueError as exc:
                    await db.rollback()
                    return {"error": str(exc)}
                except Exception:
                    await db.rollback()
                    raise
                if isinstance(payload, dict) and "error" in payload and "status" not in payload:
                    await db.rollback()
                    return payload
                await update_idempotency(
                    db,
                    operation,
                    call_id,
                    status_code=200,
                    response_json=json.dumps(payload, ensure_ascii=False),
                )
                await db.commit()
                return payload
        except OperationalError as exc:
            msg = str(exc).lower()
            if attempts < 3 and ("locked" in msg or "busy" in msg):
                await asyncio.sleep(0.05 * attempts)
                continue
            logger.warning("云端写工具执行失败：%s", name, exc_info=True)
            return {"error": "学习库暂时繁忙，请稍后重试"}
        except WorkspaceError as exc:
            return {"error": f"账号会话已失效：{exc}"}
        except Exception:  # noqa: BLE001
            logger.exception("云端写工具执行异常：%s", name)
            return {"error": "工具执行失败，请稍后重试"}


async def confirm_tool_call(
    workspace: Any,
    conversation_id: str,
    *,
    approve: bool,
    confirm_seq: Optional[int] = None,
) -> dict[str, Any]:
    """落学员确认/取消决定；确认时执行写工具并重校验账号、资源与版本。"""
    async with workspace.session() as db:
        conv = await fetch_conversation(db, conversation_id)
        if conv is None or str(conv.get("kind") or "") != "assistant":
            raise HTTPException(status_code=404, detail="AI 助教会话不存在")
        await db.execute(text("BEGIN IMMEDIATE"))
        row = await find_pending_tool_call(db, conversation_id, confirm_seq)
        if row is None:
            await db.rollback()
            raise HTTPException(status_code=409, detail="当前没有等待确认的工具执行请求")
        now = now_iso()
        if str(row.get("expires_at") or "") <= now:
            await expire_tool_call(db, str(row["id"]))
            await db.commit()
            raise HTTPException(status_code=409, detail="当前没有等待确认的工具执行请求")
        if int(row.get("session_gen") or 0) != int(workspace.session_gen or 0):
            await db.execute(
                text(
                    "UPDATE assistant_tool_calls SET status = 'cancelled', "
                    "decision = 'cancel', result_json = :result, finished_at = :now "
                    "WHERE id = :id AND status = 'pending'"
                ),
                {
                    "id": str(row["id"]),
                    "now": now,
                    "result": json.dumps(SKIPPED_TOOL_RESULT, ensure_ascii=False),
                },
            )
            await db.commit()
            raise HTTPException(status_code=409, detail="账号会话已变更，请重新发起请求")
        if not approve:
            await db.execute(
                text(
                    "UPDATE assistant_tool_calls SET status = 'denied', decision = 'deny', "
                    "result_json = :result, decided_at = :now, finished_at = :now "
                    "WHERE id = :id AND status = 'pending'"
                ),
                {
                    "id": str(row["id"]),
                    "now": now,
                    "result": json.dumps(SKIPPED_TOOL_RESULT, ensure_ascii=False),
                },
            )
            await db.commit()
            return {"ok": True, "remember": False}
        res = await db.execute(
            text(
                "UPDATE assistant_tool_calls SET status = 'executing', decision = 'approve', "
                "decided_at = :now WHERE id = :id AND status = 'pending'"
            ),
            {"id": str(row["id"]), "now": now},
        )
        if int(res.rowcount or 0) <= 0:
            await db.rollback()
            raise HTTPException(status_code=409, detail="当前没有等待确认的工具执行请求")
        await db.commit()
        call_row = {
            "id": str(row["id"]),
            "tool_name": str(row.get("tool_name") or ""),
            "args": json.loads(row.get("args_json") or "{}"),
            "target_resource_type": str(row.get("target_resource_type") or ""),
            "target_resource_id": str(row.get("target_resource_id") or ""),
            "target_version": str(row.get("target_version") or ""),
            "input_digest": str(row.get("input_digest") or ""),
        }

    result = await execute_cloud_write_tool(workspace, call_row)
    if (
        isinstance(result, dict)
        and str(result.get("error") or "").startswith("账号会话已失效")
    ):
        raise HTTPException(status_code=403, detail="账号会话已失效，请重新登录")
    is_error = isinstance(result, dict) and "error" in result and "status" not in result
    status = "failed" if is_error else "executed"
    inv = (
        []
        if is_error
        else get_cloud_invalidation_keys(
            call_row["tool_name"], call_row.get("args") or {}
        )
    )
    error_text = str(result.get("error") or "") if isinstance(result, dict) else ""
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            await finish_tool_call(
                db,
                call_row["id"],
                status=status,
                result=result if isinstance(result, dict) else {"result": result},
                invalidate=inv,
                error=error_text,
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("写工具确认结果落库失败：%s", call_row["id"], exc_info=True)
    return {"ok": True, "remember": False}


__all__ = [
    "CloudToolError",
    "confirm_tool_call",
    "execute_cloud_read_tool",
    "execute_cloud_write_tool",
    "prepare_cloud_tool",
]
