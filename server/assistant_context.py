"""云端 AI 助教上下文组装：租户知识目录、学习者画像、场景块与历史消息。"""
from __future__ import annotations

import json
import logging
from typing import Any, Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.docparser import parse_blocks
from learnflow_core.prompt import render_prompt

from server.assistant_store import ASSISTANT_CONTEXT_TYPES, recent_messages
from server.bank_store import fetch_bank, fetch_bank_course, fetch_question
from server.course_store import (
    detect_course_discipline,
    fetch_course,
    fetch_document,
    fetch_sections,
    read_document_markdown,
)
from server.practice_store import fetch_exercise, fetch_knowledge_point

logger = logging.getLogger("server.assistant_context")

ASSISTANT_SCENE_KINDS = ("reading", "exercise", "bank", "global")
LEARNED_INDEX_MAX_CHARS = 4000

_GUARDRAIL_SOCRATIC = """## 场景护栏（最高优先级，覆盖其他一切准则）
学员当前这道题**尚未通过**，此刻他需要的是自己想明白，而不是被告知答案：
1. **绝对禁止给出完整可运行的答案代码、最终计算结果或选项字母**，最后一步必须留给他亲手改出来；
2. 可以引用他代码/作答里的某一行，直接指出「问题出在这一行」；可以讲思路、画导图、翻旧知类比；
3. 单点聚焦：只抓一个最前置或最致命的卡点（编译语法 > 崩溃 > 核心逻辑 > 输出格式），抛出一个引导他下一步动手的反问。"""

_GUARDRAIL_FREE_GUIDED = (
    "（学员当前处于讲解/讨论/已通关场景，可自由完整解答；结合画像偏好可先讲思路再给结论，不必隐瞒答案。）"
)
_GUARDRAIL_FREE_DIRECT = (
    "（学员当前处于讲解/讨论/已通关场景，且偏好直接高效：请直接、清晰、完整地给出解答。）"
)


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _int_bool(value: Any) -> bool:
    try:
        return bool(int(value or 0))
    except (TypeError, ValueError):
        return bool(value)


def discipline_for_course(course: Mapping[str, Any] | None) -> str:
    if course is None:
        return "general"
    try:
        return detect_course_discipline(
            str(course.get("topic") or ""), str(course.get("title") or "")
        )
    except Exception:  # noqa: BLE001
        return "general"


def discipline_for_text(value: str) -> str:
    try:
        return detect_course_discipline(str(value or ""), str(value or ""))
    except Exception:  # noqa: BLE001
        return "general"


async def get_section_text(
    workspace: Any, db: AsyncSession, doc: Mapping[str, Any], section_id: str
) -> str:
    """按 section_id 取当前文档版本对应块全文；缺失时退化为摘要。"""
    if not section_id:
        return ""
    row = (
        await db.execute(
            text(
                "SELECT * FROM sections WHERE document_id = :did AND id = :sid"
            ),
            {"did": str(doc["id"]), "sid": section_id},
        )
    ).mappings().first()
    if row is None:
        return ""
    markdown = await read_document_markdown(workspace, db, doc)
    blocks = parse_blocks(markdown)
    order = int(row.get("order_index") or 0)
    if 0 <= order < len(blocks):
        return blocks[order].text
    return str(row.get("text_excerpt") or "")


async def _load_profile_row(db: AsyncSession) -> dict[str, Any]:
    row = (
        await db.execute(
            text("SELECT * FROM learner_profiles WHERE id = 'local'")
        )
    ).mappings().first()
    if row is None:
        return {"background_summary": "", "socratic_mode": 1, "revision": 0}
    return dict(row)


async def format_profile_for_prompt(
    db: AsyncSession, scope: str | None = None
) -> str:
    """按学科域格式化学习者画像；只读查询，不在长上下文中写库。"""
    profile = await _load_profile_row(db)
    params: dict[str, Any] = {"limit": 8}
    clauses = ["status = 'active'"]
    if scope:
        clauses.append("(scope = :scope OR scope = 'general')")
        params["scope"] = scope
    rows = (
        await db.execute(
            text(
                "SELECT topic, tag, evidence FROM learner_misconceptions WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at DESC, id DESC LIMIT :limit"
            ),
            params,
        )
    ).mappings().all()
    bg = str(profile.get("background_summary") or "").strip()
    socratic = _int_bool(profile.get("socratic_mode", 1))
    has_misc = bool(rows)
    if not bg and not has_misc:
        style_hint = "优先采用苏格拉底式启发提问，引导学生自主思考" if socratic else "直接、清晰、结构化给出解答"
        return f"\n## 教学风格偏好\n- 答疑与引导风格：{style_hint}\n"
    lines = ["\n## 学习者画像与认知背景（请结合该背景定制教学内容与深度）："]
    if bg:
        lines.append(f"- 背景特征与认知偏好：{bg}")
    style_hint = "优先采用苏格拉底式启发引导" if socratic else "直接清晰解答"
    lines.append(f"- 答疑偏好：{style_hint}")
    if rows:
        misc_desc = "、".join(
            f"{m.get('topic')}（{m.get('evidence') or m.get('tag') or ''}）"
            for m in rows
            if m.get("topic")
        )
        if misc_desc:
            lines.append(f"- 近期高频认知薄弱点/易错概念：{misc_desc}（讲解相关内容时请予以特别点拨澄清）")
    lines.append("")
    return "\n".join(lines)


async def _kp_mastery_map(db: AsyncSession) -> dict[str, str]:
    totals = dict(
        (
            await db.execute(
                text(
                    "SELECT knowledge_point_id, COUNT(*) FROM exercises "
                    "WHERE knowledge_point_id != '' AND COALESCE(quiz_id, '') = '' "
                    "GROUP BY knowledge_point_id"
                )
            )
        ).all()
    )
    passed_rows = (
        await db.execute(
            text(
                "SELECT e.knowledge_point_id, COUNT(DISTINCT e.id) "
                "FROM exercises e JOIN exercise_attempts a ON a.exercise_id = e.id "
                "WHERE a.passed = 1 AND a.is_revoked = 0 "
                "AND e.knowledge_point_id != '' AND COALESCE(e.quiz_id, '') = '' "
                "GROUP BY e.knowledge_point_id"
            )
        )
    ).all()
    passed = {str(kp_id): int(cnt) for kp_id, cnt in passed_rows}
    mastery: dict[str, str] = {}
    for kp_id, total in totals.items():
        p = passed.get(str(kp_id), 0)
        if int(total or 0) > 0 and p >= int(total or 0):
            mastery[str(kp_id)] = "已掌握"
        elif p > 0:
            mastery[str(kp_id)] = "学习中"
        else:
            mastery[str(kp_id)] = "未测"
    return mastery


async def build_learned_knowledge_index(
    workspace: Any, db: AsyncSession, exclude_document_id: str | None = None
) -> str:
    courses = list(
        (
            await db.execute(
                text(
                    "SELECT id, title, topic, scope, status, created_at FROM courses "
                    "WHERE status != 'archived' ORDER BY created_at ASC, id ASC"
                )
            )
        ).mappings().all()
    )
    if not courses:
        return "（学员还没有已就绪的课程）"
    course_ids = [str(c["id"]) for c in courses]
    params = {f"c{i}": cid for i, cid in enumerate(course_ids)}
    placeholders = ",".join(f":c{i}" for i in range(len(course_ids)))
    docs = list(
        (
            await db.execute(
                text(
                    f"SELECT id, course_id, chapter_index, title FROM documents "
                    f"WHERE status = 'done' AND course_id IN ({placeholders}) "
                    "ORDER BY course_id ASC, chapter_index ASC, id ASC"
                ),
                params,
            )
        ).mappings().all()
    )
    if not docs:
        return "（学员还没有已就绪的章节）"
    doc_ids = [str(d["id"]) for d in docs]
    dparams = {f"d{i}": did for i, did in enumerate(doc_ids)}
    dplaceholders = ",".join(f":d{i}" for i in range(len(doc_ids)))
    kps = list(
        (
            await db.execute(
                text(
                    f"SELECT id, document_id, title FROM knowledge_points "
                    f"WHERE document_id IN ({dplaceholders}) ORDER BY created_at ASC, id ASC"
                ),
                dparams,
            )
        ).mappings().all()
    )
    mastery = await _kp_mastery_map(db)
    kps_by_doc: dict[str, list[Mapping[str, Any]]] = {}
    for kp in kps:
        kps_by_doc.setdefault(str(kp["document_id"]), []).append(kp)
    docs_by_course: dict[str, list[Mapping[str, Any]]] = {}
    for d in docs:
        docs_by_course.setdefault(str(d["course_id"]), []).append(d)

    lines: list[str] = []
    total_len = 0
    truncated = False
    for course in courses:
        course_docs = docs_by_course.get(str(course["id"]), [])
        if not course_docs:
            continue
        scope_tag = f"［{course.get('scope')}］" if course.get("scope") else ""
        head = f"《{course['title']}》[course_id={course['id']}]{scope_tag}"
        lines.append(head)
        total_len += len(head) + 1
        for doc in course_docs:
            is_current = bool(exclude_document_id) and str(doc["id"]) == exclude_document_id
            marker = " ←（当前正在学）" if is_current else ""
            doc_line = f"- 第{int(doc.get('chapter_index') or 0)}章 {doc['title']} [doc_id={doc['id']}]{marker}："
            kp_list = kps_by_doc.get(str(doc["id"]), [])
            if not kp_list:
                doc_line += "（无拆解知识点）"
            else:
                parts = []
                for kp in kp_list:
                    m = mastery.get(str(kp["id"]))
                    parts.append(f"{kp['title']}（{m}）" if m else str(kp["title"]))
                doc_line += "；".join(parts)
            if total_len + len(doc_line) > LEARNED_INDEX_MAX_CHARS:
                truncated = True
                break
            lines.append(doc_line)
            total_len += len(doc_line) + 1
        if truncated:
            break
    if truncated:
        lines.append("…（其余章节从略，需要时可用 lookup_learned_section 工具检索）")
    return "\n".join(lines)


async def _reading_scene_block(
    workspace: Any, db: AsyncSession, scene: dict[str, Any]
) -> str:
    parts: list[str] = ["【场景：阅读讲义提问】"]
    document_id = str(scene.get("document_id") or "")
    doc = await fetch_document(db, document_id) if document_id else None
    if doc is None:
        parts.append("（文档上下文缺失，就学员的问题直接回答）")
        return "\n".join(parts)
    course = await fetch_course(db, str(doc.get("course_id") or ""))
    course_label = f"《{course['title']}》" if course is not None else "（未知课程）"
    parts.append(
        f"课程：{course_label}　章节：第{int(doc.get('chapter_index') or 0)}章《{doc['title']}》"
    )
    section_id = str(scene.get("section_id") or "").strip()
    id_items = []
    if course is not None:
        id_items.append(f"course_id={course['id']}")
    id_items.append(f"document_id={doc['id']}")
    if section_id:
        id_items.append(f"section_id={section_id}")
    parts.append("当前资源标识：" + ", ".join(id_items))
    if str(doc.get("summary") or "").strip():
        parts.append(f"本章摘要：{_clip(doc.get('summary'), 300)}")
    sections = await fetch_sections(db, str(doc["id"]))
    if sections:
        sec_lines = []
        current_heading = ""
        for s in sections[:15]:
            try:
                hp = json.loads(s.get("heading_path") or "[]")
            except Exception:  # noqa: BLE001
                hp = []
            heading = " > ".join(str(x) for x in hp) or f"小节{int(s.get('order_index') or 0) + 1}"
            if section_id and str(s["id"]) == section_id:
                current_heading = heading
                sec_lines.append(f"- [{s['id']}] {heading} ←（当前位置）")
            else:
                sec_lines.append(f"- [{s['id']}] {heading}")
        if current_heading:
            parts.append(f"所在小节：{current_heading}")
        parts.append("本章小节目录：\n" + "\n".join(sec_lines))
    selected = str(scene.get("selected_text") or "").strip()
    if selected:
        parts.append(f"学员划选引用的片段：\n{_clip(selected, 500)}")
        if section_id:
            sec_text = await get_section_text(workspace, db, doc, section_id)
            if sec_text:
                parts.append(f"该小节原文（供参照语境）：\n{_clip(sec_text, 1800)}")
    elif section_id:
        sec_text = await get_section_text(workspace, db, doc, section_id)
        if sec_text:
            parts.append(f"当前所在小节原文：\n{_clip(sec_text, 1800)}")
        else:
            full_md = await read_document_markdown(workspace, db, doc)
            if full_md:
                parts.append(f"本章正文概览（截断）：\n{_clip(full_md, 2400)}")
    else:
        full_md = await read_document_markdown(workspace, db, doc)
        if full_md:
            parts.append(
                "本章正文概览（截断；如需精读某节可调 read_document 并传入上方 section_id）：\n"
                + _clip(full_md, 2400)
            )
    return "\n".join(parts)


async def _exercise_scene_block(
    workspace: Any, db: AsyncSession, scene: dict[str, Any]
) -> tuple[str, str]:
    exercise_id = str(scene.get("exercise_id") or "")
    ex = await fetch_exercise(db, exercise_id) if exercise_id else None
    if ex is None:
        return "【场景：练习辅导】（练习题上下文缺失，就学员的问题直接回答。）", _GUARDRAIL_FREE_GUIDED
    kp = (
        await fetch_knowledge_point(db, str(ex.get("knowledge_point_id") or ""))
        if ex.get("knowledge_point_id")
        else None
    )
    doc = await fetch_document(db, str(ex.get("document_id") or "")) if ex.get("document_id") else None
    course = await fetch_course(db, str(doc.get("course_id") or "")) if doc is not None else None
    passed_row = (
        await db.execute(
            text(
                "SELECT 1 FROM exercise_attempts WHERE exercise_id = :eid "
                "AND passed = 1 AND is_revoked = 0 LIMIT 1"
            ),
            {"eid": str(ex["id"])},
        )
    ).first()
    db_passed = passed_row is not None
    header = (
        f"【场景：课后练习辅导】（课程：《{course['title']}》 "
        f"第{int(doc.get('chapter_index') or 0)}章《{doc['title']}》）"
        if course and doc
        else "【场景：课后练习辅导】"
    )
    parts = [header]
    id_items = [f"exercise_id={ex['id']}"]
    if ex.get("document_id"):
        id_items.append(f"document_id={ex['document_id']}")
    if ex.get("knowledge_point_id"):
        id_items.append(f"knowledge_point_id={ex['knowledge_point_id']}")
    if course is not None:
        id_items.append(f"course_id={course['id']}")
    parts.append("当前资源标识：" + ", ".join(id_items))
    parts.append(f"服务端核验通过状态：{'已通过' if db_passed else '尚未通过'}")
    if kp is not None:
        parts.append(f"关联知识点：{kp['title']}")
    parts.append(f"题型：{ex.get('kind')}　题目标题：{ex.get('title')}")
    parts.append(f"题目要求：\n{_clip(ex.get('task_md'), 1200)}")
    if str(ex.get("kind") or "") == "code":
        parts.append(f"目标输出（逐字符一致）：\n{_clip(ex.get('expected_output'), 400)}")
        code = str(scene.get("user_code") or "").strip()
        if not code:
            parts.append("学员当前代码：（还没写，正在思考起步思路）")
        else:
            parts.append(
                f"学员当前代码：\n```{ex.get('language') or ''}\n{_clip(code, 3000)}\n```"
            )
            parts.append(
                "网页端不执行代码，无法实时运行判题；请基于代码做静态分析，不要声称已运行或编造输出。"
            )
        guardrail = _GUARDRAIL_FREE_GUIDED if db_passed else _GUARDRAIL_SOCRATIC
    else:
        ans = str(scene.get("user_answer") or "").strip()
        parts.append(f"学员当前作答：{_clip(ans, 800) if ans else '（还没作答）'}")
        if db_passed:
            ref = str(ex.get("reference_answer") or ex.get("answer") or "")
            parts.append(f"参考答案（供对照讲评）：{_clip(ref, 400)}")
            guardrail = _GUARDRAIL_FREE_GUIDED
        else:
            guardrail = _GUARDRAIL_SOCRATIC
    return "\n".join(parts), guardrail


async def _bank_scene_block(
    db: AsyncSession, scene: dict[str, Any]
) -> tuple[str, str]:
    question_id = str(scene.get("bank_question_id") or "")
    q = await fetch_question(db, question_id) if question_id else None
    if q is None:
        return "【场景：题库刷题】（题目上下文缺失，就学员的问题直接回答。）", _GUARDRAIL_FREE_GUIDED
    bank = await fetch_bank(db, str(q.get("bank_id") or ""))
    bank_course = (
        await fetch_bank_course(db, str(bank.get("bank_course_id") or ""))
        if bank is not None and bank.get("bank_course_id")
        else None
    )
    latest_attempt = (
        await db.execute(
            text(
                "SELECT * FROM bank_attempts WHERE question_id = :qid "
                "AND is_revoked = 0 ORDER BY created_at DESC, id DESC LIMIT 1"
            ),
            {"qid": str(q["id"])},
        )
    ).mappings().first()
    db_passed = bool(latest_attempt is not None and _int_bool(latest_attempt.get("passed")))
    parts = [
        f"【场景：题库刷题】（题库第 {int(q.get('seq') or 0)} 题，"
        f"题型：{q.get('qtype')}，难度：{q.get('difficulty') or '未知'}）"
    ]
    id_items = [f"bank_question_id={q['id']}", f"bank_id={q['bank_id']}"]
    if bank_course is not None:
        id_items.append(f"bank_course_id={bank_course['id']}")
        parts.append(
            f"所属题库课程：《{bank_course['name']}》　章节题库：《{bank.get('name') if bank else ''}》"
        )
    elif bank is not None:
        parts.append(f"所属题库：《{bank['name']}》")
    parts.append("当前资源标识：" + ", ".join(id_items))
    parts.append(
        f"服务端核验通过状态：{'已通过' if db_passed else ('未通过' if latest_attempt is not None else '未提交')}"
    )
    parts.append(f"题面：\n{_clip(q.get('title'), 1200)}")
    options = q.get("options")
    if isinstance(options, str) and options.strip() and options.strip() != "[]":
        try:
            opts = json.loads(options)
        except Exception:  # noqa: BLE001
            opts = []
        if isinstance(opts, list) and opts:
            letters = "ABCDEFGH"
            opt_lines = [
                f"{letters[i]}. {o}" for i, o in enumerate(opts) if str(o).strip()
            ]
            if opt_lines:
                parts.append("选项：\n" + "\n".join(opt_lines))
    user_answer = str(scene.get("user_answer") or "").strip()
    if not user_answer and latest_attempt is not None:
        user_answer = str(latest_attempt.get("content") or "").strip()
    if user_answer:
        status_label = "通过" if db_passed else ("未通过" if latest_attempt is not None else "未提交")
        parts.append(f"学员的作答：{_clip(user_answer, 800)}（判题：{status_label}）")
    if db_passed:
        parts.append(f"正确答案：{q.get('answer_raw') or q.get('answer')}")
        explanation = str(q.get("explanation") or q.get("ai_explanation") or "").strip()
        if explanation:
            parts.append(f"已有解析（可深挖或纠偏）：{_clip(explanation, 800)}")
        return "\n".join(parts), _GUARDRAIL_FREE_GUIDED
    return "\n".join(parts), _GUARDRAIL_SOCRATIC


def _format_tool_trace_note(meta_raw: Any) -> str:
    if not meta_raw:
        return ""
    try:
        meta = json.loads(meta_raw) if isinstance(meta_raw, str) else meta_raw
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(meta, dict):
        return ""
    traces = meta.get("tool_calls")
    if not isinstance(traces, list) or not traces:
        return ""
    items: list[str] = []
    for t in traces[:6]:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        name = str(t["name"])
        status = str(t.get("status") or "success")
        key_ids = t.get("key_ids")
        id_part = ""
        if isinstance(key_ids, dict) and key_ids:
            id_part = ",".join(f"{k}={v}" for k, v in list(key_ids.items())[:4])
        items.append(f"{name}({id_part})→{status}" if id_part else f"{name}→{status}")
    if not items:
        return ""
    return "\n[已调用工具记录：" + "; ".join(items) + "]"


async def build_assistant_messages(
    workspace: Any,
    db: AsyncSession,
    conv: Mapping[str, Any],
    scene: dict[str, Any],
) -> tuple[list[dict[str, Any]], str, str, str]:
    """组装系统提示 + 最近 30 条历史；调用前当前用户消息已入库。"""
    kind = str(scene.get("kind") or "global")
    if kind not in ASSISTANT_SCENE_KINDS:
        kind = "global"
    exclude_doc_id = ""
    evolve_scope = "general"
    guardrail = _GUARDRAIL_FREE_GUIDED
    if kind == "reading":
        scene_block = await _reading_scene_block(workspace, db, scene)
        document_id = str(scene.get("document_id") or "")
        if document_id:
            doc = await fetch_document(db, document_id)
            if doc is not None:
                exclude_doc_id = str(doc["id"])
                evolve_scope = discipline_for_course(
                    await fetch_course(db, str(doc.get("course_id") or ""))
                )
    elif kind == "exercise":
        scene_block, guardrail = await _exercise_scene_block(workspace, db, scene)
        exercise_id = str(scene.get("exercise_id") or "")
        ex = await fetch_exercise(db, exercise_id) if exercise_id else None
        if ex is not None and ex.get("document_id"):
            doc = await fetch_document(db, str(ex.get("document_id") or ""))
            if doc is not None:
                exclude_doc_id = str(doc["id"])
                evolve_scope = discipline_for_course(
                    await fetch_course(db, str(doc.get("course_id") or ""))
                )
    elif kind == "bank":
        scene_block, guardrail = await _bank_scene_block(db, scene)
        question_id = str(scene.get("bank_question_id") or "")
        q = await fetch_question(db, question_id) if question_id else None
        if q is not None:
            bank = await fetch_bank(db, str(q.get("bank_id") or ""))
            if bank is not None:
                evolve_scope = discipline_for_text(str(bank.get("name") or ""))
    else:
        scene_block = (
            "【场景：全局提问】（学员在任意页面呼出助教，可能是跨课程问题、学习规划或概念闲问。"
            "结合画像与知识目录回答。）"
        )
    if guardrail is not _GUARDRAIL_SOCRATIC:
        profile = await _load_profile_row(db)
        socratic = _int_bool(profile.get("socratic_mode", 1))
        guardrail = _GUARDRAIL_FREE_GUIDED if socratic else _GUARDRAIL_FREE_DIRECT
    learned_index = await build_learned_knowledge_index(
        workspace, db, exclude_document_id=exclude_doc_id or None
    )
    profile_text = await format_profile_for_prompt(db, scope=evolve_scope)
    system = render_prompt(
        "assistant_agent_cloud",
        LEARNED_INDEX=learned_index,
        LEARNER_PROFILE=profile_text,
        SCENE_BLOCK=scene_block,
        GUARDRAIL=guardrail,
    )
    history = await recent_messages(db, str(conv["id"]), limit=30)
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in history:
        content = _clip(m.get("content"), 4000)
        if str(m.get("role") or "") == "assistant":
            trace_note = _format_tool_trace_note(m.get("meta"))
            if trace_note:
                content = content + trace_note
        messages.append({"role": str(m.get("role") or "user"), "content": content})
    guardrail_mode = "socratic" if guardrail is _GUARDRAIL_SOCRATIC else "free"
    return messages, evolve_scope, exclude_doc_id, guardrail_mode


__all__ = [
    "ASSISTANT_CONTEXT_TYPES",
    "ASSISTANT_SCENE_KINDS",
    "build_assistant_messages",
    "build_learned_knowledge_index",
    "discipline_for_course",
    "discipline_for_text",
    "format_profile_for_prompt",
    "get_section_text",
]
