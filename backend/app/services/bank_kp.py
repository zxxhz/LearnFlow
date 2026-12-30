"""题库错题 × 知识点关联：可关联目标列表、薄弱知识点报告、AI 自动关联。

独立成文件以避免在 services/bank.py（体量大、热点多）上堆改动。
`BankQuestion.knowledge_point_id` 为普通字符串列，不建外键：查询时现查
KnowledgePoint / Document / Course，文档或课程删除后目标列表自动跳过孤儿，
候选列表与薄弱点报告仅包含当前关联学习课程的知识点。
"""
from __future__ import annotations

import logging

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bank import (
    QUESTION_ESSAY,
    QUESTION_JUDGE,
    QUESTION_MULTI,
    QUESTION_SINGLE,
    BankAttempt,
    BankCourse,
    BankQuestion,
    QuestionBank,
)
from app.models.base import utcnow_iso
from app.models.course import Course
from app.models.document import Document
from app.models.knowledge_point import KnowledgePoint
from app.services.bank import _bank_lock, _format_ai_fill_options, wrong_question_ids
from app.services.llm import create_adapter_from_settings

logger = logging.getLogger(__name__)

# AI 自动关联时单次提示词最多携带的知识点目标数（超出截断并在 errors 中说明）
MAX_AI_TARGETS = 300
# 候选题目输入截断上限，避免单题题干/解析过长挤占上下文
MAX_PROMPT_TITLE = 1200
MAX_PROMPT_EXPLANATION = 400


def _unlinked_cond():
    return or_(BankQuestion.knowledge_point_id.is_(None), BankQuestion.knowledge_point_id == "")


async def linked_course_id(db: AsyncSession, bank_id: str) -> str:
    return await db.scalar(
        select(BankCourse.linked_course_id)
        .join(QuestionBank, QuestionBank.bank_course_id == BankCourse.id)
        .where(QuestionBank.id == bank_id)
    ) or ""


def course_points(course_id: str):
    return (
        select(KnowledgePoint.id)
        .join(Document, KnowledgePoint.document_id == Document.id)
        .join(Course, Document.course_id == Course.id)
        .where(Course.id == course_id, Course.id != "")
    )


async def can_link(db: AsyncSession, bank_id: str, kp_id: str) -> bool:
    course_id = await linked_course_id(db, bank_id)
    return bool(await db.scalar(course_points(course_id).where(KnowledgePoint.id == kp_id)))


async def list_knowledge_point_targets(db: AsyncSession, course_id: str) -> list[dict]:
    if not course_id:
        return []
    rows = (
        await db.execute(
            course_points(course_id).add_columns(
                KnowledgePoint.title,
                Document.id.label("document_id"),
                Document.title.label("document_title"),
                Course.id.label("course_id"),
                Course.title.label("course_title"),
            )
            .order_by(
                Document.chapter_index,
                Document.id,
                KnowledgePoint.created_at,
                KnowledgePoint.title,
                KnowledgePoint.id,
            )
        )
    ).all()
    return [
        {
            "id": r.id,
            "title": r.title,
            "document_id": r.document_id,
            "document_title": r.document_title,
            "course_id": r.course_id,
            "course_title": r.course_title,
        }
        for r in rows
    ]


async def list_chapter_options(db: AsyncSession) -> list[dict]:
    """所有可挂靠的章节（Document → Course 联表，跳过孤儿与 archived 课程）。"""
    rows = (
        await db.execute(
            select(
                Document.id.label("document_id"),
                Document.title.label("document_title"),
                Document.chapter_index,
                Course.id.label("course_id"),
                Course.title.label("course_title"),
            )
            .join(Course, Document.course_id == Course.id)
            .where(Course.status != "archived")
            .order_by(Course.title, Course.id, Document.chapter_index, Document.id)
        )
    ).all()
    return [
        {
            "document_id": r.document_id,
            "document_title": r.document_title,
            "chapter_index": int(r.chapter_index or 0),
            "course_id": r.course_id,
            "course_title": r.course_title,
        }
        for r in rows
    ]


async def resolve_chapter_info(db: AsyncSession, document_ids: list[str]) -> dict[str, dict]:
    """批量取挂靠章节的展示信息：{document_id: {document_title, course_title, chapter_label}}。"""
    ids = [str(x) for x in document_ids if x]
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(
                Document.id,
                Document.title,
                Document.chapter_index,
                Course.title.label("course_title"),
            )
            .join(Course, Document.course_id == Course.id)
            .where(Document.id.in_(ids))
        )
    ).all()
    out: dict[str, dict] = {}
    for r in rows:
        out[str(r.id)] = {
            "document_title": r.title,
            "course_title": r.course_title,
            "chapter_label": f"第 {int(r.chapter_index or 0)} 章 · {r.title}",
        }
    return out


async def normalize_document_id(db: AsyncSession, document_id: str) -> str:
    """校验挂靠章节存在；空串表示解除挂靠；不存在抛 ValueError。"""
    did = (document_id or "").strip()[:32]
    if not did:
        return ""
    doc = await db.get(Document, did)
    if doc is None:
        raise ValueError("章节不存在或已被删除")
    return did


async def knowledge_report(db: AsyncSession, bank_id: str) -> list[dict]:
    """本题库按已关联知识点聚合的薄弱报告（仅统计 knowledge_point_id 非空的题）。"""
    course_id = await linked_course_id(db, bank_id)
    if not course_id:
        return []
    q_rows = (
        await db.execute(
            select(BankQuestion.id, BankQuestion.knowledge_point_id).where(
                BankQuestion.bank_id == bank_id,
                BankQuestion.knowledge_point_id.in_(course_points(course_id)),
            )
        )
    ).all()
    kp_id_by_q: dict[str, str] = {str(r.id): str(r.knowledge_point_id) for r in q_rows}
    total_by_kp: dict[str, int] = {}
    for kp_id in kp_id_by_q.values():
        total_by_kp[kp_id] = total_by_kp.get(kp_id, 0) + 1
    if not total_by_kp:
        return []

    # 每题最近一次未撤回作答（窗口函数 rn=1）
    rn = func.row_number().over(
        partition_by=BankAttempt.question_id, order_by=BankAttempt.created_at.desc()
    ).label("rn")
    ranked = (
        select(
            BankAttempt.question_id.label("qid"),
            BankAttempt.passed.label("ok"),
            BankAttempt.is_doubtful.label("doubt"),
            rn,
        )
        .where(BankAttempt.bank_id == bank_id, BankAttempt.is_revoked.is_(False))
        .subquery()
    )
    latest_rows = (
        await db.execute(
            select(ranked.c.qid, ranked.c.ok, ranked.c.doubt).where(ranked.c.rn == 1)
        )
    ).all()
    latest_by_q: dict[str, tuple[bool, bool]] = {
        str(r.qid): (bool(r.ok), bool(r.doubt)) for r in latest_rows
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

    kp_rows = (
        await db.execute(
            select(KnowledgePoint.id, KnowledgePoint.title).where(
                KnowledgePoint.id.in_(list(total_by_kp.keys()))
            )
        )
    ).all()
    titles = {str(r.id): r.title for r in kp_rows}

    items: list[dict] = []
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


class _AiLinkResult(BaseModel):
    seq: int = 0
    knowledge_point_id: str = ""


_AI_LINK_SYSTEM_PROMPT = (
    "你是学习规划助手，负责把题库题目关联到最匹配的课程知识点。\n"
    "要求：\n"
    "1. 只能从用户给出的知识点列表中选择一个最相关的知识点 id，原样输出，不要编造或改写。\n"
    "2. 若确实没有任何相关知识点，knowledge_point_id 输出空字符串。\n"
    "3. 只输出 JSON 对象：{\"seq\": 题目序号, \"knowledge_point_id\": \"...\"}，"
    "不要输出其他文字或代码块标记。"
)

_TYPE_LABEL = {
    QUESTION_SINGLE: "单选题",
    QUESTION_MULTI: "多选题",
    QUESTION_JUDGE: "判断题",
    QUESTION_ESSAY: "简答/主观题",
}


def _format_targets_for_prompt(targets: list[dict]) -> str:
    return "\n".join(
        f"- id={t['id']} | 课程：{t['course_title']} | 章节：{t['document_title']} "
        f"| 知识点：{t['title']}"
        for t in targets
    )


async def _count_unlinked(db: AsyncSession, bank_id: str) -> int:
    count = (
        await db.execute(
            select(func.count(BankQuestion.id)).where(
                BankQuestion.bank_id == bank_id, _unlinked_cond()
            )
        )
    ).scalar_one()
    return int(count or 0)


async def ai_link_knowledge_points(
    db: AsyncSession,
    bank: QuestionBank,
    scope: str = "wrong_unlinked",
    limit: int = 20,
) -> dict:
    """LLM 自动把题目关联到知识点（逐题串行，单题失败不中断）。

    - wrong_unlinked：当前错题池中尚未关联知识点的题
    - unlinked：全库尚未关联知识点的题
    - wrong：当前错题池全部题（允许改绑）
    返回 {linked, failed, remaining, errors}；remaining 为全库仍未关联题数。
    未配置 LLM 时由 create_adapter_from_settings 抛 LLMNotConfiguredError（API 转 400）。
    """
    bank_id = bank.id
    course_id = await linked_course_id(db, bank_id)
    all_targets = await list_knowledge_point_targets(db, course_id)
    target_truncated = len(all_targets) > MAX_AI_TARGETS
    targets = all_targets[:MAX_AI_TARGETS]
    target_ids = {t["id"] for t in targets}

    wrong_ids: set[str] | None = None
    if scope in ("wrong_unlinked", "wrong"):
        wrong_ids = set(await wrong_question_ids(db, bank_id))

    candidates: list[dict] = []
    if scope == "wrong_unlinked" and not wrong_ids:
        pass
    elif scope == "wrong" and not wrong_ids:
        pass
    else:
        stmt = select(
            BankQuestion.id,
            BankQuestion.seq,
            BankQuestion.qtype,
            BankQuestion.title,
            BankQuestion.options,
            BankQuestion.explanation,
            BankQuestion.knowledge_point_id,
        ).where(BankQuestion.bank_id == bank_id)
        if scope == "unlinked":
            stmt = stmt.where(_unlinked_cond())
        elif scope == "wrong_unlinked":
            assert wrong_ids is not None
            stmt = stmt.where(BankQuestion.id.in_(wrong_ids), _unlinked_cond())
        elif scope == "wrong":
            assert wrong_ids is not None
            stmt = stmt.where(BankQuestion.id.in_(wrong_ids))
        rows = (
            await db.execute(stmt.order_by(BankQuestion.seq, BankQuestion.id).limit(limit))
        ).all()
        candidates = [
            {
                "id": str(r.id),
                "seq": int(r.seq or 0),
                "qtype": r.qtype,
                "title": r.title or "",
                "options": r.options or "[]",
                "explanation": r.explanation or "",
            }
            for r in rows
        ]

    # 释放读事务，避免串行 LLM 长调用期间占用 SQLite 快照
    await db.rollback()

    if not candidates:
        remaining = await _count_unlinked(db, bank_id)
        await db.rollback()
        return {"linked": 0, "failed": 0, "remaining": remaining, "errors": []}

    if not targets:
        remaining = await _count_unlinked(db, bank_id)
        await db.rollback()
        return {
            "linked": 0,
            "failed": 0,
            "remaining": remaining,
            "errors": ["没有可关联的知识点：请先在课程文档中生成知识点后再试"],
        }

    errors: list[str] = []
    if target_truncated:
        errors.append(
            f"知识点共 {len(all_targets)} 个，超过上限 {MAX_AI_TARGETS}，"
            f"仅前 {MAX_AI_TARGETS} 个参与本次自动匹配（其余可手动关联）"
        )

    adapter = await create_adapter_from_settings(db, scene="generation")
    await db.rollback()
    targets_text = _format_targets_for_prompt(targets)
    linked = 0
    failed = 0

    for cand in candidates:
        title = cand["title"]
        if len(title) > MAX_PROMPT_TITLE:
            title = title[:MAX_PROMPT_TITLE] + "…"
        explanation = cand["explanation"].strip()
        if len(explanation) > MAX_PROMPT_EXPLANATION:
            explanation = explanation[:MAX_PROMPT_EXPLANATION] + "…"
        opts_text = _format_ai_fill_options(cand["qtype"], cand["options"])
        user_content = (
            f"可选知识点列表（共 {len(targets)} 个）：\n{targets_text}\n\n"
            f"待关联题目：\n第 {cand['seq']} 题（题型：{_TYPE_LABEL.get(cand['qtype'], cand['qtype'])}）\n"
            f"题干：{title}\n"
            f"选项：\n{opts_text}\n"
            f"已有解析：{explanation or '（无）'}\n"
            "请从上面的知识点列表中选出最匹配的一个，严格输出 JSON 对象。"
        )
        messages = [
            {"role": "system", "content": _AI_LINK_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ]
        try:
            result = await adapter.chat_json(messages, schema=_AiLinkResult)
            kp_id = (result.knowledge_point_id or "").strip()
            if result.seq and int(result.seq) != cand["seq"]:
                raise ValueError(
                    f"模型返回题号不匹配（期望第 {cand['seq']} 题，收到第 {result.seq} 题）"
                )
            if not kp_id:
                raise ValueError("模型未匹配到合适的知识点")
            if kp_id not in target_ids:
                raise ValueError("模型返回的知识点 ID 无效（不在可选知识点列表中）")
        except Exception as e:  # noqa: BLE001
            failed += 1
            msg = getattr(e, "message", None) or str(e) or type(e).__name__
            errors.append(f"第 {cand['seq']} 题：{msg}")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            continue

        try:
            async with _bank_lock(bank_id):
                fresh = await db.get(BankQuestion, cand["id"], populate_existing=True)
                if fresh is None:
                    raise ValueError("题目已被移除")
                if not await can_link(db, bank_id, kp_id):
                    raise ValueError("知识点不属于当前关联的学习课程")
                fresh.knowledge_point_id = kp_id
                fresh.updated_at = utcnow_iso()
                await db.commit()
                linked += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            msg = getattr(e, "message", None) or str(e) or type(e).__name__
            errors.append(f"第 {cand['seq']} 题：保存失败（{msg}）")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    remaining = await _count_unlinked(db, bank_id)
    await db.rollback()
    return {
        "linked": linked,
        "failed": failed,
        "remaining": remaining,
        "errors": errors,
    }
