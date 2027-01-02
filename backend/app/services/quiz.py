"""随堂小测（PRD §5.10 延伸）：跨知识点组卷，只出可自动判定的题型，复用练习判定。"""
import asyncio
import json
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Course, Document, Exercise, KnowledgePoint, Quiz
from app.models.exercise import (
    EXERCISE_CHOICE,
    EXERCISE_CODE,
    EXERCISE_FILL,
    SELF_VERIFIED_NONE,
)
from app.schemas.exercise import ExerciseDraftItem, ExerciseDraftSet, QuizOut
from app.services.exercise import (  # noqa: SLF001 复用内部装配与自验
    _SelfFixOutput,
    _attach_meta,
    _selfverify_code,
)
from app.services.llm import create_adapter_from_settings
from app.services.prompt import render_prompt
from app.services.sections_text import get_section_text

logger = logging.getLogger(__name__)


async def _kp_texts(db: AsyncSession, kp: KnowledgePoint, cap: int = 1200) -> str:
    texts = []
    for sid in json.loads(kp.section_ids) if kp.section_ids else []:
        text = await get_section_text(db, await db.get(Document, kp.document_id), sid)
        if text:
            texts.append(text)
    joined = "\n\n".join(texts) or kp.summary or "（无教材原文）"
    return joined[:cap]


# 同章组卷互斥（v0.5.2 体检 P2）：两个并发 /quizzes/generate 各自只清理进入时
# 记录的旧 quiz id，后提交者看不到先提交者新建的 quiz → 同章节两套并行小测。
# 进程内字典锁与 _bank_lock 同款模式（单 uvicorn worker 拓扑）。
_quiz_locks: dict[str, asyncio.Lock] = {}


def _quiz_lock(document_id: str) -> asyncio.Lock:
    lock = _quiz_locks.get(document_id)
    if lock is None:
        lock = asyncio.Lock()
        _quiz_locks[document_id] = lock
    return lock


async def generate_quiz(
    db: AsyncSession, document_id: str, kp_ids: list[str], language: str, per_kp: int
) -> Quiz:
    async with _quiz_lock(document_id):
        return await _generate_quiz_locked(db, document_id, kp_ids, language, per_kp)


async def _generate_quiz_locked(
    db: AsyncSession, document_id: str, kp_ids: list[str], language: str, per_kp: int
) -> Quiz:
    document = await db.get(Document, document_id)
    if document is None:
        raise LookupError("章节不存在")
    kps = []
    for kid in kp_ids:
        kp = await db.get(KnowledgePoint, kid)
        if kp is None or kp.document_id != document_id:
            raise LookupError("知识点不属于该章节")
        kps.append(kp)
    if not kps:
        raise ValueError("请至少选择一个知识点")
    course = await db.get(Course, document.course_id)

    # 同章旧小测连带题目与作答一并清掉（保留普通练习不受影响）。
    # 只先读出 id：删除必须推迟到 LLM 返回之后——
    # 写事务横跨数十秒的 LLM 调用会占死 SQLite 单写者，
    # 期间其它请求（心跳/作答/画像）全部 database is locked
    old_quiz_ids = (
        await db.scalars(select(Quiz.id).where(Quiz.document_id == document_id))
    ).all()

    kp_blocks = []
    for i, kp in enumerate(kps):
        kp_blocks.append(
            f"### 知识点 {i + 1}：{kp.title}\n摘要：{kp.summary or '（无摘要）'}\n教材原文：\n{await _kp_texts(db, kp)}"
        )
    total = len(kps) * per_kp

    from app.services.exercise import detect_course_discipline
    discipline = detect_course_discipline(course.topic if course else "", course.title if course else "")
    effective_language = language if discipline == "coding" else "无（非编程课）"

    system = render_prompt(
        "quiz_gen",
        COURSE_TOPIC=course.topic if course else "",
        COURSE_TITLE=course.title if course else "",
        KP_BLOCKS="\n\n".join(kp_blocks),
        KP_TITLES="、".join(kp.title for kp in kps),
        LANGUAGE=effective_language,
        TOTAL=str(total),
    )
    adapter = await create_adapter_from_settings(db, scene="generation")
    drafts: ExerciseDraftSet = await adapter.chat_json(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": "请根据上述课程内容与要求生成随堂小测题目，严格以 JSON 格式输出。"},
        ],
        ExerciseDraftSet,
    )

    # 先在内存中校验并完成代码题自验，再开启写事务删除旧小测并落库，
    # 防止生成/校验失败时误删旧小测或在共享 Session 上残留未提交的删除操作
    verified_items: list[tuple[ExerciseDraftItem, KnowledgePoint, int]] = []
    for item in drafts.exercises:
        if item.kind not in (EXERCISE_CHOICE, EXERCISE_FILL, EXERCISE_CODE):
            continue
        if discipline != "coding" and item.kind == EXERCISE_CODE:
            logger.warning("非编程课程小测中忽略 LLM 误生成的代码关卡: %s", item.title)
            continue
        if not item.is_complete():
            logger.warning("skip incomplete quiz item: kind=%s title=%s", item.kind, item.title)
            continue

        vflag = SELF_VERIFIED_NONE
        if item.kind == EXERCISE_CODE and item.reference_code.strip():
            async def _quiz_fixer(problem: str, _item=item) -> dict[str, str] | None:
                try:
                    fix_prompt = render_prompt(
                        "exercise_selffix",
                        KIND="code",
                        TASK=_item.task[:6000],
                        LANGUAGE=_item.resolved_language(language),
                        REFERENCE_CODE=_item.reference_code or "（无）",
                        EXPECTED_OUTPUT=_item.expected_output or "（无）",
                        REFERENCE_ANSWER="（无）",
                        PROBLEM=problem,
                    )
                    out = await adapter.chat_json(
                        [{"role": "user", "content": fix_prompt}], _SelfFixOutput
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning("quiz code self-fix LLM failed: %s", e)
                    return None
                return {
                    "reference_code": out.reference_code,
                    "expected_output": out.expected_output,
                }

            res = await _selfverify_code(
                item.resolved_language(language),
                item.reference_code,
                item.expected_output,
                _quiz_fixer,
            )
            if res is None:
                logger.warning("quiz code item dropped by self-verify: title=%s", item.title)
                continue
            code2, exp2, vflag = res
            item = item.model_copy(update={"reference_code": code2, "expected_output": exp2})

        # kp_index 越界时钳制到有效范围（取模会把题静默归到错误知识点，污染薄弱榜）
        if item.kp_index >= 1:
            kp_idx = min(item.kp_index, len(kps)) - 1
            if item.kp_index > len(kps):
                logger.warning("quiz item kp_index=%d 超出知识点数 %d，已钳制", item.kp_index, len(kps))
        else:
            kp_idx = len(verified_items) % len(kps)
        verified_items.append((item, kps[kp_idx], vflag))

    if not verified_items:
        raise ValueError("生成的小测题不完整，请重试")

    # 校验全部通过后再开启短写事务（仅清理进入时记录的旧小测，防并发生成时清场）
    try:
        for qid in old_quiz_ids:
            await _delete_quiz_rows(db, qid)
        if old_quiz_ids:
            await db.execute(Quiz.__table__.delete().where(Quiz.id.in_(old_quiz_ids)))

        quiz = Quiz(
            document_id=document_id,
            course_id=document.course_id,
            kp_ids=json.dumps(kp_ids, ensure_ascii=False),
            title=f"随堂小测 · {document.title}",
        )
        db.add(quiz)
        await db.flush()

        for item, kp, vflag in verified_items:
            db.add(
                Exercise(
                    knowledge_point_id=kp.id,
                    document_id=document_id,
                    kind=item.kind,
                    title=item.title[:200],
                    task_md=item.task,
                    language=item.resolved_language(language) if item.kind == EXERCISE_CODE else "",
                    skeleton_code=item.skeleton_code if item.kind == EXERCISE_CODE else "",
                    expected_output=item.expected_output if item.kind == EXERCISE_CODE else "",
                    reference_code=item.reference_code if item.kind == EXERCISE_CODE else "",
                    options=json.dumps(item.options, ensure_ascii=False) if item.kind == EXERCISE_CHOICE else "",
                    answer=item.stored_answer(),
                    quiz_id=quiz.id,
                    self_verified=vflag,
                )
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return quiz


async def _delete_quiz_rows(db: AsyncSession, quiz_id: str) -> None:
    from app.models import ExerciseAttempt

    ex_ids = [
        e.id for e in (await db.scalars(select(Exercise.id).where(Exercise.quiz_id == quiz_id))).all()
    ]
    if ex_ids:
        await db.execute(
            ExerciseAttempt.__table__.delete().where(ExerciseAttempt.exercise_id.in_(ex_ids))
        )
    await db.execute(Exercise.__table__.delete().where(Exercise.quiz_id == quiz_id))


async def cleanup_empty_quizzes(db: AsyncSession, quiz_ids: list[str]) -> int:
    """清理已无任何题目的 Quiz 壳行（章节重建连带删题后遗留），返回删除数。

    Quiz 无独立的 study 关联表（仅 Exercise.quiz_id 回指，作答已随题删除），无额外级联。
    """
    if not quiz_ids:
        return 0
    candidates = {q for q in quiz_ids if q}
    if not candidates:
        return 0
    remaining = set(
        await db.scalars(select(Exercise.quiz_id).where(Exercise.quiz_id.in_(candidates)))
    )
    removed = 0
    for qid in candidates - remaining:
        quiz = await db.get(Quiz, qid)
        if quiz is not None:
            await db.delete(quiz)
            removed += 1
    return removed


async def list_quizzes(db: AsyncSession, document_id: str) -> list[QuizOut]:
    quizzes = (
        await db.scalars(
            select(Quiz).where(Quiz.document_id == document_id).order_by(Quiz.created_at.desc())
        )
    ).all()
    out: list[QuizOut] = []
    for q in quizzes:
        items = (
            await db.scalars(
                select(Exercise)
                .where(Exercise.quiz_id == q.id)
                .order_by(Exercise.created_at, Exercise.knowledge_point_id)
            )
        ).all()
        attached = await _attach_meta(db, list(items))
        correct = sum(1 for e in attached if e.latest_attempt and e.latest_attempt.passed is True)
        out.append(
            QuizOut(
                id=q.id,
                document_id=q.document_id,
                course_id=q.course_id,
                title=q.title,
                kp_ids=json.loads(q.kp_ids) if q.kp_ids else [],
                created_at=q.created_at,
                items=attached,
                total=len(attached),
                correct=correct,
            )
        )
    return out


async def delete_quiz(db: AsyncSession, quiz_id: str) -> None:
    quiz = await db.get(Quiz, quiz_id)
    if quiz is None:
        raise LookupError("小测不存在")
    from app.models import ExerciseAttempt
    from app.services.bank import _record_tombstones

    ex_ids = list(
        (await db.scalars(select(Exercise.id).where(Exercise.quiz_id == quiz_id))).all()
    )
    att_ids = (
        list(
            (
                await db.scalars(
                    select(ExerciseAttempt.id).where(ExerciseAttempt.exercise_id.in_(ex_ids))
                )
            ).all()
        )
        if ex_ids
        else []
    )
    await _record_tombstones(db, "exercise", ex_ids)
    await _record_tombstones(db, "exercise_attempt", att_ids)
    await _record_tombstones(db, "quiz", [quiz_id])
    await _delete_quiz_rows(db, quiz_id)
    await db.delete(quiz)
    await db.commit()
