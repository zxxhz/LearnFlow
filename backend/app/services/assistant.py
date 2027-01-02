"""统一「AI 助教」服务（v0.5.0+）：全站唯一的答疑 Agent。

三层记忆组装：
- L0 常驻：已学知识骨架目录（build_learned_knowledge_index，含 course_id/doc_id）+ 分学科认知画像；
- L1 按需：意图感知的工具路由（select_tool_schemas），原生流式 Tool Calling + 短会话执行；
- L2 现场：当前场景上下文（含精确资源 ID、章节摘要/小节目录/正文概览、DB 核验的通过状态）+ 带工具记录的历史。

同一章节内「看讲义」与「做练习」共用 document 会话，上下文自然延续；
练习/题库未通过时强制上苏格拉底护栏（服务端查库判定，不信前端判题字段）。
"""
import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict, deque
from contextlib import suppress
from typing import Any, AsyncIterator

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import async_session_factory
from app.models import (
    BankAttempt,
    BankCourse,
    BankQuestion,
    Conversation,
    Course,
    Document,
    Exercise,
    ExerciseAttempt,
    KnowledgePoint,
    Message,
    QuestionBank,
    Section,
)
from app.models.conversation import CONVERSATION_KIND_ASSISTANT
from app.models.exercise import EXERCISE_CODE
from app.services.agent_tools import stream_agent_with_tools
from app.services.agent_tools.registry import select_tool_schemas
from app.services.context import build_learned_knowledge_index
from app.services.execution.runner import run_code
from app.services.exercise import normalize_output
from app.services.profile import (
    discipline_for_document,
    discipline_for_text,
    format_profile_for_prompt,
    get_or_create_profile,
)
from app.services.prompt import render_prompt
from app.services.sections_text import get_section_text, load_document_markdown

logger = logging.getLogger(__name__)

ASSISTANT_CONTEXT_TYPES = ("document", "bank_question", "global")
ASSISTANT_SCENE_KINDS = ("reading", "exercise", "bank", "global")

# ===== 模型自主敏感工具的一次性授权（v0.5.1+）=====
CONFIRM_TIMEOUT_SECONDS = 180
# Future 队列元素：(future, tool_name, confirm_seq)，支持按 seq 精确落决定
_pending_tool_confirms: "dict[str, deque[tuple[asyncio.Future[bool], str, int]]]" = {}
_sandbox_allowed_conversations: set[str] = set()

# 练习沙箱运行结果 LRU 缓存：同一份代码连续追问概念时不再重复编译运行
_EXERCISE_RUN_CACHE_LIMIT = 200
_exercise_run_cache: "OrderedDict[tuple[str, str, str], dict[str, Any]]" = OrderedDict()

# 画像演进冷却记录：同一会话 60s 内最多触发一次后台提炼，减少并发 CAS 浪费
_EVOLVE_COOLDOWN_SECONDS = 60.0
_last_evolve_at: dict[str, float] = {}
_OPS_ONLY_TOOLS = {
    "list_backups",
    "create_backup",
    "check_app_update",
    "get_sync_status",
    "trigger_sync",
    "delete_resource",
    "update_resource_title",
    "list_courses",
    "list_banks",
    "list_mindmaps",
}

# 苏格拉底护栏文本：注入练习/题库未通过场景（防泄题）
_GUARDRAIL_SOCRATIC = """## 场景护栏（最高优先级，覆盖其他一切准则）
学员当前这道题**尚未通过**，此刻他需要的是自己想明白，而不是被告知答案：
1. **绝对禁止给出完整可运行的答案代码、最终计算结果或选项字母**，最后一步必须留给他亲手改出来；
2. 可以引用他代码/作答里的某一行，直接指出「问题出在这一行」；可以讲思路、画导图、翻旧知类比、跑沙箱演示**别的例子**；
3. 单点聚焦：只抓一个最前置或最致命的卡点（编译语法 > 崩溃 > 核心逻辑 > 输出格式），抛出一个引导他下一步动手的反问。"""

_GUARDRAIL_FREE_GUIDED = (
    "（学员当前处于讲解/讨论/已通关场景，可自由完整解答；结合画像偏好可先讲思路再给结论，不必隐瞒答案。）"
)
_GUARDRAIL_FREE_DIRECT = (
    "（学员当前处于讲解/讨论/已通关场景，且偏好直接高效：请直接、清晰、完整地给出解答。）"
)


async def get_or_create_assistant_session(
    db: AsyncSession, context_type: str, context_id: str
) -> Conversation:
    """按归属域幂等取回助教会话：同一章节/同一道题/全局永远只有一条连续会话流。"""
    if context_type not in ASSISTANT_CONTEXT_TYPES:
        raise ValueError(f"不支持的会话归属域：{context_type}")
    norm_context_id = (context_id or "").strip() or "global"
    conv = (
        await db.scalars(
            select(Conversation)
            .where(
                Conversation.kind == CONVERSATION_KIND_ASSISTANT,
                Conversation.context_type == context_type,
                Conversation.context_id == norm_context_id,
            )
            .order_by(Conversation.created_at)
            .limit(1)
        )
    ).first()
    if conv is not None:
        return conv
    conv = Conversation(
        kind=CONVERSATION_KIND_ASSISTANT,
        annotation_id=None,
        context_type=context_type,
        context_id=norm_context_id,
    )
    db.add(conv)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        conv = (
            await db.scalars(
                select(Conversation)
                .where(
                    Conversation.kind == CONVERSATION_KIND_ASSISTANT,
                    Conversation.context_type == context_type,
                    Conversation.context_id == norm_context_id,
                )
                .order_by(Conversation.created_at)
                .limit(1)
            )
        ).first()
        if conv is None:
            raise
        return conv
    await db.refresh(conv)
    return conv


async def clear_assistant_messages(db: AsyncSession, conv_id: str) -> int:
    """清空助教会话下全部消息并重置本会话沙箱自动授权状态。"""
    from app.services.bank import _record_tombstones
    ids = await db.scalars(select(Message.id).where(Message.conversation_id == conv_id))
    await _record_tombstones(db, "message", list(ids))
    res = await db.execute(delete(Message).where(Message.conversation_id == conv_id))
    await db.commit()
    _sandbox_allowed_conversations.discard(conv_id)
    _last_evolve_at.pop(conv_id, None)
    return int(res.rowcount or 0)


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def _run_exercise_code_cached(exercise_id: str, language: str, code: str) -> dict[str, Any]:
    lang = (language or "python").lower()
    digest = hashlib.sha256(code.encode("utf-8", errors="replace")).hexdigest()
    key = (exercise_id, lang, digest)
    cached = _exercise_run_cache.get(key)
    if cached is not None:
        _exercise_run_cache.move_to_end(key)
        return cached
    res = await run_code(lang, code)
    _exercise_run_cache[key] = res
    if len(_exercise_run_cache) > _EXERCISE_RUN_CACHE_LIMIT:
        _exercise_run_cache.popitem(last=False)
    return res


def _format_tool_trace_note(meta_raw: str | None) -> str:
    """把持久化在 Message.meta.tool_calls 的工具记录折叠成紧凑回放摘要，保留跨轮 ID 记忆。"""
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


async def _reading_scene_block(db: AsyncSession, scene: dict[str, Any]) -> str:
    parts: list[str] = ["【场景：阅读讲义提问】"]
    document_id = str(scene.get("document_id") or "")
    doc = await db.get(Document, document_id) if document_id else None
    if doc is not None:
        course = await db.get(Course, doc.course_id)
        course_label = f"《{course.title}》" if course is not None else "（未知课程）"
        parts.append(f"课程：{course_label}　章节：第{doc.chapter_index}章《{doc.title}》")
        section_id = str(scene.get("section_id") or "").strip()
        id_items = []
        if course is not None:
            id_items.append(f"course_id={course.id}")
        id_items.append(f"document_id={doc.id}")
        if section_id:
            id_items.append(f"section_id={section_id}")
        parts.append("当前资源标识：" + ", ".join(id_items))

        if (doc.summary or "").strip():
            parts.append(f"本章摘要：{_clip(doc.summary, 300)}")

        sections = (
            await db.scalars(
                select(Section)
                .where(Section.document_id == doc.id)
                .order_by(Section.order_index)
            )
        ).all()
        if sections:
            sec_lines = []
            current_heading = ""
            for s in sections[:15]:
                try:
                    hp = json.loads(s.heading_path) if s.heading_path else []
                except Exception:  # noqa: BLE001
                    hp = []
                heading = " > ".join(str(x) for x in hp) or f"小节{s.order_index + 1}"
                if section_id and s.id == section_id:
                    current_heading = heading
                    sec_lines.append(f"- [{s.id}] {heading} ←（当前位置）")
                else:
                    sec_lines.append(f"- [{s.id}] {heading}")
            if current_heading:
                parts.append(f"所在小节：{current_heading}")
            parts.append("本章小节目录：\n" + "\n".join(sec_lines))

        selected = str(scene.get("selected_text") or "").strip()
        if selected:
            parts.append(f"学员划选引用的片段：\n{_clip(selected, 500)}")
            if section_id:
                sec_text = await get_section_text(db, doc, section_id)
                if sec_text:
                    parts.append(f"该小节原文（供参照语境）：\n{_clip(sec_text, 1800)}")
        elif section_id:
            sec_text = await get_section_text(db, doc, section_id)
            if sec_text:
                parts.append(f"当前所在小节原文：\n{_clip(sec_text, 1800)}")
            else:
                full_md = load_document_markdown(doc)
                if full_md:
                    parts.append(f"本章正文概览（截断）：\n{_clip(full_md, 2400)}")
        else:
            full_md = load_document_markdown(doc)
            if full_md:
                parts.append(
                    "本章正文概览（截断；如需精读某节可调 read_document 并传入上方 section_id）：\n"
                    + _clip(full_md, 2400)
                )
    else:
        parts.append("（文档上下文缺失，就学员的问题直接回答）")
    return "\n".join(parts)


async def _exercise_scene_block(
    db: AsyncSession, scene: dict[str, Any]
) -> tuple[str, str]:
    """返回 (场景块, 护栏)。以数据库真实通过记录为准，防客户端伪造 judge_status 绕过护栏。"""
    exercise_id = str(scene.get("exercise_id") or "")
    ex = await db.get(Exercise, exercise_id) if exercise_id else None
    if ex is None:
        return "【场景：练习辅导】（练习题上下文缺失，就学员的问题直接回答。）", _GUARDRAIL_FREE_GUIDED

    kp = (
        await db.get(KnowledgePoint, ex.knowledge_point_id)
        if ex.knowledge_point_id
        else None
    )
    doc = await db.get(Document, ex.document_id) if ex.document_id else None
    course = await db.get(Course, doc.course_id) if doc is not None else None

    # 服务端查库核验真实通过记录，不再轻信前端传来的 judge_status
    passed_attempt = (
        await db.scalars(
            select(ExerciseAttempt.id)
            .where(ExerciseAttempt.exercise_id == ex.id, ExerciseAttempt.passed.is_(True))
            .limit(1)
        )
    ).first()
    db_passed = passed_attempt is not None

    parts = [
        f"【场景：课后练习辅导】（课程：《{course.title}》 第{doc.chapter_index}章《{doc.title}》）"
        if course and doc
        else "【场景：课后练习辅导】"
    ]
    id_items = [f"exercise_id={ex.id}"]
    if ex.document_id:
        id_items.append(f"document_id={ex.document_id}")
    if ex.knowledge_point_id:
        id_items.append(f"knowledge_point_id={ex.knowledge_point_id}")
    if course is not None:
        id_items.append(f"course_id={course.id}")
    parts.append("当前资源标识：" + ", ".join(id_items))
    parts.append(f"服务端核验通过状态：{'已通过' if db_passed else '尚未通过'}")
    if kp is not None:
        parts.append(f"关联知识点：{kp.title}")
    parts.append(f"题型：{ex.kind}　题目标题：{ex.title}")
    parts.append(f"题目要求：\n{_clip(ex.task_md, 1200)}")
    if ex.kind == EXERCISE_CODE:
        parts.append(f"目标输出（逐字符一致）：\n{_clip(ex.expected_output, 400)}")
        code = str(scene.get("user_code") or "").strip()
        if not code:
            parts.append("学员当前代码：（还没写，正在思考起步思路）")
        else:
            parts.append(f"学员当前代码：\n```{ex.language or ''}\n{_clip(code, 3000)}\n```")
            run_res = await _run_exercise_code_cached(ex.id, ex.language or "python", code)
            status = run_res.get("status")
            if status == "success":
                same = normalize_output(run_res.get("stdout", "")) == normalize_output(
                    ex.expected_output
                )
                exec_status = (
                    "运行成功，输出与目标完全一致（逻辑已正确）"
                    if same
                    else "运行成功退出，但输出与目标不一致"
                )
            else:
                exec_status = f"运行失败：{status}（退出码 {run_res.get('exit_code')}）"
            out_parts = []
            if run_res.get("stdout"):
                out_parts.append(f"[stdout]\n{run_res['stdout'][:800]}")
            if run_res.get("stderr"):
                out_parts.append(f"[stderr]\n{run_res['stderr'][:800]}")
            parts.append(
                f"实时判题状态：{exec_status}\n" + ("\n".join(out_parts) or "（无输出）")
            )
        guardrail = _GUARDRAIL_FREE_GUIDED if db_passed else _GUARDRAIL_SOCRATIC
    else:
        ans = str(scene.get("user_answer") or "").strip()
        parts.append(f"学员当前作答：{_clip(ans, 800) if ans else '（还没作答）'}")
        if db_passed:
            parts.append(f"参考答案（供对照讲评）：{_clip(ex.reference_answer or ex.answer, 400)}")
            guardrail = _GUARDRAIL_FREE_GUIDED
        else:
            guardrail = _GUARDRAIL_SOCRATIC
    return "\n".join(parts), guardrail


async def _bank_scene_block(db: AsyncSession, scene: dict[str, Any]) -> tuple[str, str]:
    question_id = str(scene.get("bank_question_id") or "")
    q = await db.get(BankQuestion, question_id) if question_id else None
    if q is None:
        return "【场景：题库刷题】（题目上下文缺失，就学员的问题直接回答。）", _GUARDRAIL_FREE_GUIDED

    bank = await db.get(QuestionBank, q.bank_id)
    bank_course = (
        await db.get(BankCourse, bank.bank_course_id)
        if bank is not None and getattr(bank, "bank_course_id", "")
        else None
    )

    # 服务端查库核验该题最新有效作答，防客户端伪造 judge_status 骗答案
    latest_attempt = (
        await db.scalars(
            select(BankAttempt)
            .where(BankAttempt.question_id == q.id, BankAttempt.is_revoked.is_(False))
            .order_by(BankAttempt.created_at.desc())
            .limit(1)
        )
    ).first()
    db_passed = bool(latest_attempt is not None and latest_attempt.passed)

    parts = [f"【场景：题库刷题】（题库第 {q.seq} 题，题型：{q.qtype}，难度：{q.difficulty or '未知'}）"]
    id_items = [f"bank_question_id={q.id}", f"bank_id={q.bank_id}"]
    if bank_course is not None:
        id_items.append(f"bank_course_id={bank_course.id}")
        parts.append(f"所属题库课程：《{bank_course.name}》　章节题库：《{bank.name if bank else ''}》")
    elif bank is not None:
        parts.append(f"所属题库：《{bank.name}》")
    parts.append("当前资源标识：" + ", ".join(id_items))
    parts.append(f"服务端核验通过状态：{'已通过' if db_passed else ('未通过' if latest_attempt is not None else '未提交')}")
    parts.append(f"题面：\n{_clip(q.title, 1200)}")
    if q.options and q.options not in ("[]", ""):
        try:
            opts = json.loads(q.options)
            letters = "ABCDEFGH"
            opt_lines = [
                f"{letters[i]}. {o}" for i, o in enumerate(opts) if str(o).strip()
            ]
            if opt_lines:
                parts.append("选项：\n" + "\n".join(opt_lines))
        except Exception:  # noqa: BLE001
            pass

    user_answer = str(scene.get("user_answer") or "").strip()
    if not user_answer and latest_attempt is not None:
        user_answer = str(latest_attempt.content or "").strip()
    if user_answer:
        status_label = "通过" if db_passed else ("未通过" if latest_attempt is not None else "未提交")
        parts.append(f"学员的作答：{_clip(user_answer, 800)}（判题：{status_label}）")
    if db_passed:
        parts.append(f"正确答案：{q.answer_raw or q.answer}")
        if (q.explanation or q.ai_explanation).strip():
            parts.append(f"已有解析（可深挖或纠偏）：{_clip(q.explanation or q.ai_explanation, 800)}")
        return "\n".join(parts), _GUARDRAIL_FREE_GUIDED
    return "\n".join(parts), _GUARDRAIL_SOCRATIC


async def build_assistant_messages(
    db: AsyncSession, conv: Conversation, scene: dict[str, Any]
) -> tuple[list[dict], str, str, str]:
    """组装助教消息序列。返回 (messages, evolve_scope, document_id, guardrail_mode)。"""
    kind = str(scene.get("kind") or "global")
    if kind not in ASSISTANT_SCENE_KINDS:
        kind = "global"

    exclude_doc_id = ""
    evolve_scope = "general"
    guardrail = _GUARDRAIL_FREE_GUIDED

    if kind == "reading":
        scene_block = await _reading_scene_block(db, scene)
        document_id = str(scene.get("document_id") or "")
        if document_id:
            doc = await db.get(Document, document_id)
            if doc is not None:
                exclude_doc_id = doc.id
                evolve_scope = await discipline_for_document(db, doc)
    elif kind == "exercise":
        scene_block, guardrail = await _exercise_scene_block(db, scene)
        exercise_id = str(scene.get("exercise_id") or "")
        ex = await db.get(Exercise, exercise_id) if exercise_id else None
        if ex is not None and ex.document_id:
            doc = await db.get(Document, ex.document_id)
            if doc is not None:
                exclude_doc_id = doc.id
                evolve_scope = await discipline_for_document(db, doc)
    elif kind == "bank":
        scene_block, guardrail = await _bank_scene_block(db, scene)
        question_id = str(scene.get("bank_question_id") or "")
        q = await db.get(BankQuestion, question_id) if question_id else None
        if q is not None:
            bank = await db.get(QuestionBank, q.bank_id)
            if bank is not None:
                evolve_scope = discipline_for_text(bank.name)
    else:
        scene_block = "【场景：全局提问】（学员在任意页面呼出助教，可能是跨课程问题、学习规划或概念闲问。结合画像与知识目录回答。）"

    # 协调 socratic_mode 与场景护栏：未通过题强制苏格拉底；其余场景按偏好清晰说明
    if guardrail is not _GUARDRAIL_SOCRATIC:
        try:
            profile = await get_or_create_profile(db)
            guardrail = _GUARDRAIL_FREE_GUIDED if profile.socratic_mode else _GUARDRAIL_FREE_DIRECT
        except LookupError:
            guardrail = _GUARDRAIL_FREE_GUIDED

    learned_index = await build_learned_knowledge_index(db, exclude_document_id=exclude_doc_id or None)
    profile_text = await format_profile_for_prompt(db, scope=evolve_scope)
    system = render_prompt(
        "assistant_agent",
        LEARNED_INDEX=learned_index,
        LEARNER_PROFILE=profile_text,
        SCENE_BLOCK=scene_block,
        GUARDRAIL=guardrail,
    )

    history = (
        await db.scalars(
            select(Message)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc())
            .limit(30)
        )
    ).all()
    messages = [{"role": "system", "content": system}]
    for m in reversed(history):
        content = _clip(m.content, 4000)
        if m.role == "assistant":
            trace_note = _format_tool_trace_note(getattr(m, "meta", None))
            if trace_note:
                content = content + trace_note
        messages.append({"role": m.role, "content": content})
    guardrail_mode = "socratic" if guardrail is _GUARDRAIL_SOCRATIC else "free"
    return messages, evolve_scope, exclude_doc_id, guardrail_mode


async def resolve_scene_scope(db: AsyncSession, scene: dict[str, Any]) -> str:
    """轻量解析画像演进学科域：只做归属查询，绝不触发沙箱运行或全文组装。"""
    kind = str(scene.get("kind") or "global")
    if kind == "reading":
        document_id = str(scene.get("document_id") or "")
        doc = await db.get(Document, document_id) if document_id else None
        return await discipline_for_document(db, doc) if doc is not None else "general"
    if kind == "exercise":
        exercise_id = str(scene.get("exercise_id") or "")
        ex = await db.get(Exercise, exercise_id) if exercise_id else None
        if ex is not None and ex.document_id:
            doc = await db.get(Document, ex.document_id)
            if doc is not None:
                return await discipline_for_document(db, doc)
        return "general"
    if kind == "bank":
        question_id = str(scene.get("bank_question_id") or "")
        q = await db.get(BankQuestion, question_id) if question_id else None
        if q is not None:
            bank = await db.get(QuestionBank, q.bank_id)
            if bank is not None:
                return discipline_for_text(bank.name)
        return "general"
    return "general"


def should_evolve_profile(
    conv_id: str,
    user_content: str,
    reply_text: str,
    tools_used: list[str] | None = None,
) -> bool:
    """画像演进门控：过滤寒暄/短回复/纯运维指令，并做同会话 60s 冷却节流。"""
    if len((user_content or "").strip()) < 8 or len((reply_text or "").strip()) < 40:
        return False
    used = [t for t in (tools_used or []) if t]
    if used and all(t in _OPS_ONLY_TOOLS for t in used):
        return False
    now = time.monotonic()
    last = _last_evolve_at.get(conv_id, 0.0)
    if last and (now - last) < _EVOLVE_COOLDOWN_SECONDS:
        return False
    _last_evolve_at[conv_id] = now
    return True


def _is_tool_auto_approved(conv_id: str, tool_name: str) -> bool:
    """仅 run_sandbox_code 允许会话级免确认（写类/破坏性工具永远需逐次确认）。"""
    return tool_name == "run_sandbox_code" and conv_id in _sandbox_allowed_conversations


def _make_confirm_callback(conv_id: str):
    """敏感工具的授权回调。"""

    async def confirm(name: str, args: dict, seq: int) -> bool:
        if _is_tool_auto_approved(conv_id, name):
            return True
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        entry = (fut, name, int(seq))
        _pending_tool_confirms.setdefault(conv_id, deque()).append(entry)
        try:
            return await asyncio.wait_for(fut, timeout=CONFIRM_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.info("工具授权等待超时（conv=%s tool=%s seq=%s），跳过工具执行", conv_id, name, seq)
            return False
        finally:
            q = _pending_tool_confirms.get(conv_id)
            if q is not None:
                with suppress(ValueError):
                    q.remove(entry)
                if not q:
                    _pending_tool_confirms.pop(conv_id, None)

    return confirm


def resolve_tool_confirm(
    conv_id: str,
    approve: bool,
    remember: bool,
    confirm_seq: int | None = None,
) -> bool:
    """落学员的授权决定。传入 confirm_seq 时精确匹配对应请求；未传时兼容 FIFO 队首。"""
    q = _pending_tool_confirms.get(conv_id)
    if not q:
        return False
    entry = None
    if confirm_seq is not None:
        for item in q:
            if item[2] == confirm_seq:
                entry = item
                break
        if entry is None:
            return False
    else:
        entry = q[0]
    fut, tool_name, _seq = entry
    if fut.done():
        return False
    if approve and remember and tool_name == "run_sandbox_code":
        _sandbox_allowed_conversations.add(conv_id)
    fut.set_result(bool(approve))
    with suppress(ValueError):
        q.remove(entry)
    if not q:
        _pending_tool_confirms.pop(conv_id, None)
    return True


async def stream_assistant_reply(
    db: AsyncSession | None,
    conv: Conversation,
    scene: dict[str, Any],
    adapter,
    *,
    prepared: tuple[list[dict], str, str, list[dict]] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """运行统一助教 Agent 并流式产出 SSE 事件字典。

    prepared：可选的预组装元组 (messages, exclude_doc, guardrail_mode, tools)；
    传入后生成器不再依赖外层请求级 db，工具执行使用独立短会话 db_factory。
    """
    if prepared is not None:
        messages, exclude_doc, guardrail_mode, tools = prepared
    else:
        if db is None:
            yield {"type": "error", "detail": "助教上下文组装缺少数据库连接"}
            return
        try:
            messages, _scope, exclude_doc, guardrail_mode = await build_assistant_messages(db, conv, scene)
        except Exception:  # noqa: BLE001
            logger.exception("助教上下文组装失败")
            yield {"type": "error", "detail": "助教上下文组装失败，请稍后重试"}
            return
        recent_users = [
            str(m.get("content") or "") for m in messages if m.get("role") == "user"
        ]
        tools = select_tool_schemas(
            str(conv.context_type or "global"),
            recent_users[-1] if recent_users else "",
            recent_users[:-1],
        )

    agent_stream = stream_agent_with_tools(
        adapter,
        messages,
        db=None,
        db_factory=async_session_factory,
        tools=tools,
        max_tool_steps=6,
        context={"exclude_document_id": exclude_doc, "guardrail": guardrail_mode},
        confirm_sensitive=_make_confirm_callback(conv.id),
        is_auto_approved=lambda fn: _is_tool_auto_approved(conv.id, fn),
    )
    try:
        async for evt in agent_stream:
            if evt.get("type") == "tool_result" and isinstance(evt.get("result"), dict):
                result = evt["result"]
                if result.get("hits"):
                    refs = []
                    for hit in result["hits"]:
                        refs.extend(hit.get("references") or [])
                    if refs:
                        yield {"type": "reference", "references": refs}
                elif result.get("references"):
                    yield {"type": "reference", "references": result["references"]}
            yield evt
    except Exception as e:  # noqa: BLE001
        logger.exception("助教流式生成异常")
        detail = getattr(e, "message", None) or "助教服务暂时不可用，请稍后再试"
        yield {"type": "error", "detail": detail}
        return
    finally:
        try:
            await agent_stream.aclose()
        except Exception:
            pass


def build_evolution_interaction(
    user_content: str, reply_text: str, scene: dict[str, Any]
) -> tuple[str, str]:
    """画像演进的 (context, interaction) 文本对。"""
    kind = str(scene.get("kind") or "global")
    if kind == "exercise":
        context = f"练习辅导场景，学员提问：{user_content[:200]}"
    elif kind == "bank":
        context = f"题库刷题场景，学员提问：{user_content[:200]}"
    elif kind == "reading":
        context = f"讲义阅读提问：{user_content[:200]}（划选：{str(scene.get('selected_text') or '')[:120]}）"
    else:
        context = f"全局提问：{user_content[:200]}"
    return context, f"学生提问：{user_content}\n助教解答：{reply_text[:300]}"


__all__ = [
    "ASSISTANT_CONTEXT_TYPES",
    "ASSISTANT_SCENE_KINDS",
    "CONFIRM_TIMEOUT_SECONDS",
    "build_assistant_messages",
    "build_evolution_interaction",
    "clear_assistant_messages",
    "get_or_create_assistant_session",
    "resolve_scene_scope",
    "resolve_tool_confirm",
    "should_evolve_profile",
    "stream_assistant_reply",
]
