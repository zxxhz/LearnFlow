"""原关卡隔天复做服务（PRD §5.6.1，v0.6.4）。

核心规则（本地调度，不调用 LLM，不恢复旧复习模块）：
- 入池：原关卡曾答错、使用提示、查看答案或被主动收藏时加入复做池；同关卡只保留一条计划；
  首次独立通过的关卡默认不加入，学习者可手动加入。
- 入口：首页「今天」按到期时间优先推荐，每个本地日默认最多 5 道，逾期保留；可主动加练或跳过。
- 调度：首次安排在入池次日；每次从实际复做日算起，间隔依次 1、3、7、14 天。
  首次提交即通过且未查看提示、答案或历史解答 = 独立通过；失败或借助辅助后通过重置连续计数，次日再做；
  同日重复作答不重复推进计划。
- 出池：连续 3 次独立通过且最后一次实际间隔至少 7 天即出池（consolidated）。
- 展示与统计：保留复做历史，区分独立通过/辅助通过/失败，汇总巩固结果；单独展示待复做/需加强/已巩固；
  掌握度沿用 §5.6 计算方式，不随时间自然衰减；题库正确率口径不变。
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Exercise, ExerciseAttempt
from app.models.exercise import EXERCISE_CODE
from app.models.revisit import (
    REVISIT_CONSOLIDATE_LAST_GAP,
    REVISIT_CONSOLIDATE_STREAK,
    REVISIT_CONSOLIDATED,
    REVISIT_DAILY_RECOMMEND,
    REVISIT_INTERVALS,
    REVISIT_NEED_FIX,
    REVISIT_RESULT_ASSISTED,
    REVISIT_RESULT_FAILED,
    REVISIT_RESULT_INDEPENDENT,
    REVISIT_WAITING,
    RevisitEvent,
    RevisitPlan,
)
from app.models.base import utcnow_iso
from app.services.prefs import local_today

logger = logging.getLogger(__name__)

_PLAN_STATUSES = (REVISIT_WAITING, REVISIT_NEED_FIX, REVISIT_CONSOLIDATED)
_SOURCE_WRONG = "wrong"
_SOURCE_HINT = "hint"
_SOURCE_ANSWER = "answer"
_SOURCE_FAVORITE = "favorite"
_SOURCE_MANUAL = "manual"


def _today() -> date:
    return local_today()


def _parse_day(s: str) -> date | None:
    try:
        return date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def _next_interval(streak: int) -> int:
    """连续独立通过 streak 次后，下一次复做间隔（天）。"""
    idx = max(0, min(streak, len(REVISIT_INTERVALS) - 1))
    return REVISIT_INTERVALS[idx]


async def get_plan(db: AsyncSession, exercise_id: str) -> RevisitPlan | None:
    return (
        await db.scalars(
            select(RevisitPlan).where(RevisitPlan.exercise_id == exercise_id).limit(1)
        )
    ).first()


async def _event_badges(db: AsyncSession, exercise_id: str) -> dict:
    """复做展示用扩展字段（与技术无关的 4 个标记）。"""
    plan = await get_plan(db, exercise_id)
    if plan is None:
        return {}
    done_count = (
        await db.scalar(select(func.count()).select_from(RevisitEvent).where(RevisitEvent.exercise_id == exercise_id))
    ) or 0
    return {
        "revisit_status": plan.status,
        "revisit_next_date": plan.next_date,
        "revisit_streak": int(plan.streak or 0),
        "revisit_interval_days": int(plan.interval_days or 1),
        "revisit_done_count": int(done_count),
        "revisit_in_pool": plan.status != REVISIT_CONSOLIDATED,
    }


async def ensure_plan(
    db: AsyncSession,
    exercise: Exercise,
    source: str,
    *,
    manual: bool = False,
    today: date | None = None,
) -> RevisitPlan | None:
    """入池/更新计划：同一关卡只保留一条计划；已巩固的计划不再重排（除非老师手动）。"""
    if exercise is None or exercise.quiz_id:
        return None  # 小测题不进复做池
    today = today or _today()
    plan = await get_plan(db, exercise.id)
    if plan is None:
        plan = RevisitPlan(
            exercise_id=exercise.id,
            document_id=exercise.document_id or "",
            knowledge_point_id=exercise.knowledge_point_id or "",
            source=source,
            status=REVISIT_WAITING,
            next_date=(today + timedelta(days=1)).isoformat(),
            interval_days=1,
            streak=0,
            last_done_date="",
            skipped_date="",
            is_manual=manual,
        )
        db.add(plan)
        await db.flush()
        return plan
    if plan.status == REVISIT_CONSOLIDATED and not manual:
        return plan  # 已巩固不因旧的失败记录重新入池（需学习者手动加入）
    if plan.status == REVISIT_CONSOLIDATED and manual:
        plan.status = REVISIT_WAITING
        plan.streak = 0
        plan.interval_days = 1
        plan.next_date = (today + timedelta(days=1)).isoformat()
        plan.last_done_date = ""
        plan.skipped_date = ""
        plan.source = source
    if source and plan.source != source:
        # 首次入池原因保留；仅当尚未复做过且非手动时补充更具体的来源
        if plan.streak == 0 and not plan.is_manual:
            plan.source = source
    plan.updated_at = utcnow_iso()
    await db.flush()
    return plan


async def record_assist_marker(
    db: AsyncSession, exercise: Exercise, kind: str
) -> RevisitPlan | None:
    """学习者对关卡使用了辅助（hint/answer/favorite）→ 加入或标记复做池。

    - 曾答错：最近一次 attempt 未通过 → 入池（第 0 天）
    - 使用提示/查看答案：入池或重置连续计数（复做时借助辅助通过视为辅助通过）
    - 主动收藏：手动加入（不自动推进）
    首次独立通过的关卡默认不加入：这里只在「已通过过」的关卡被收藏时加入。
    """
    if exercise is None or exercise.quiz_id:
        return None
    now = _today()
    if kind == "favorite":
        plan = await ensure_plan(db, exercise, _SOURCE_FAVORITE, manual=True, today=now)
        return plan
    if kind in ("hint", "answer"):
        # 使用辅助标记：若已有计划，仅记录来源；未入池的关卡加入池（首次独立通过后查看答案也按方案入池）
        plan = await ensure_plan(db, exercise, kind, today=now)
        if plan is not None and plan.status != REVISIT_CONSOLIDATED:
            plan.updated_at = utcnow_iso()
        return plan
    return None


async def on_attempt_finished(
    db: AsyncSession,
    exercise: Exercise,
    passed: bool,
    *,
    used_hint: bool = False,
    used_answer: bool = False,
    used_history: bool = False,
    content: str = "",
    stdout: str = "",
    stderr: str = "",
) -> RevisitPlan | None:
    """单次提交结束后的复做调度（只针对普通关卡，不改变原有解锁/统计）。

    - 失败：入池 / 重置连续计数 → 次日再做（need_fix）
    - 独立通过（无辅助、此前未在复做池且非复做中）：默认不入池（首次独立通过不加）
    - 已有计划且今日到期：写入 RevisitEvent；独立通过推进 streak/间隔，辅助通过重置 → 次日再做
    - 同日重复作答不重复推进计划
    """
    if exercise is None or exercise.quiz_id:
        return None
    now = _today()
    plan = await get_plan(db, exercise.id)
    assisted = bool(used_hint or used_answer or used_history)

    if not passed:
        if plan is None:
            plan = await ensure_plan(db, exercise, _SOURCE_WRONG, today=now)
            # 首次入池（答错当日为第 0 天），次日复做；本次失败是否算一次复做事件？不计入 streak
            return plan
        if plan.status == REVISIT_CONSOLIDATED:
            return plan
        if plan.last_done_date == now.isoformat() and plan.status == REVISIT_NEED_FIX:
            return plan  # 同日重复失败不重复推进
        plan.status = REVISIT_NEED_FIX
        plan.streak = 0
        plan.interval_days = 1
        plan.next_date = (now + timedelta(days=1)).isoformat()
        plan.last_done_date = now.isoformat()
        plan.skipped_date = ""
        plan.updated_at = utcnow_iso()
        db.add(
            RevisitEvent(
                plan_id=plan.id,
                exercise_id=exercise.id,
                day=now.isoformat(),
                result=REVISIT_RESULT_FAILED,
                used_hint=bool(used_hint),
                used_answer=bool(used_answer),
                used_history=bool(used_history),
                content=(content or "")[:20000],
                stdout=(stdout or "")[:8000],
                stderr=(stderr or "")[:8000],
                gap_days=_gap_days(plan, now),
                status_after=plan.status,
            )
        )
        await db.flush()
        return plan

    # 提交通过
    if plan is None:
        return None  # 首次独立通过默认不入池
    if plan.status == REVISIT_CONSOLIDATED:
        return plan
    # 仅在复做到期日或逾期时推进计划；未到期不推进（同日重复作答也不重复推进）
    due = _parse_day(plan.next_date)
    if day_not_due(plan, due, now):
        return plan
    if plan.last_done_date == now.isoformat() and plan.status in (REVISIT_WAITING, REVISIT_NEED_FIX) and plan.streak > 0:
        # 同日已记录过复做通过
        return plan
    gap = _gap_days(plan, now)
    if assisted:
        plan.status = REVISIT_NEED_FIX
        plan.streak = 0
        plan.interval_days = 1
        plan.next_date = (now + timedelta(days=1)).isoformat()
        plan.last_done_date = now.isoformat()
        plan.skipped_date = ""
        result = REVISIT_RESULT_ASSISTED
    else:
        plan.streak = int(plan.streak or 0) + 1
        plan.last_done_date = now.isoformat()
        plan.skipped_date = ""
        result = REVISIT_RESULT_INDEPENDENT
        if (
            plan.streak >= REVISIT_CONSOLIDATE_STREAK
            and gap >= REVISIT_CONSOLIDATE_LAST_GAP
        ):
            plan.status = REVISIT_CONSOLIDATED
            plan.next_date = ""
        else:
            plan.interval_days = _next_interval(plan.streak)
            plan.next_date = (now + timedelta(days=plan.interval_days)).isoformat()
            plan.status = REVISIT_WAITING
    plan.updated_at = utcnow_iso()
    db.add(
        RevisitEvent(
            plan_id=plan.id,
            exercise_id=exercise.id,
            day=now.isoformat(),
            result=result,
            used_hint=bool(used_hint),
            used_answer=bool(used_answer),
            used_history=bool(used_history),
            content=(content or "")[:20000],
            stdout=(stdout or "")[:8000],
            stderr=(stderr or "")[:8000],
            gap_days=gap,
            status_after=plan.status,
        )
    )
    await db.flush()
    return plan


def day_not_due(plan: RevisitPlan, due: date | None, now: date) -> bool:
    if due is None:
        return False
    return due > now


def _gap_days(plan: RevisitPlan, now: date) -> int:
    """本次复做距上次实际复做（或首次入池）的实际间隔天数。"""
    last = _parse_day(plan.last_done_date)
    if last is None:
        # 首次复做：入池次日开始；按距创建日计算
        created = _parse_day(plan.created_at)
        return max(1, (now - created).days) if created else 1
    return max(1, (now - last).days)


async def skip_today(db: AsyncSession, exercise_id: str) -> RevisitPlan | None:
    plan = await get_plan(db, exercise_id)
    if plan is None or plan.status == REVISIT_CONSOLIDATED:
        return plan
    now = _today()
    plan.skipped_date = now.isoformat()
    plan.updated_at = utcnow_iso()
    await db.flush()
    return plan


async def add_manual(db: AsyncSession, exercise_id: str) -> RevisitPlan | None:
    ex = await db.get(Exercise, exercise_id)
    if ex is None:
        raise LookupError("练习题不存在")
    plan = await ensure_plan(db, ex, _SOURCE_MANUAL, manual=True)
    return plan


async def today_recommendations(
    db: AsyncSession, *, limit: int = REVISIT_DAILY_RECOMMEND
) -> dict:
    """首页「今天」复做推荐：到期优先，逾期保留；每个本地日默认最多 5 道（加练可传更大 limit）。"""
    now = _today()
    states = (
        await db.scalars(
            select(RevisitPlan).where(RevisitPlan.status.in_((REVISIT_WAITING, REVISIT_NEED_FIX)))
        )
    ).all()
    due: list[RevisitPlan] = []
    for plan in states:
        due_day = _parse_day(plan.next_date)
        if due_day is None:
            due.append(plan)
        elif due_day <= now and plan.skipped_date != now.isoformat():
            due.append(plan)
    # 到期优先：早到期在前；同到期日按上次完成/创建先后
    due.sort(key=lambda p: (p.next_date or "", p.last_done_date or "", p.created_at or ""))
    picked = due[: max(1, limit)]
    ex_ids = [p.exercise_id for p in picked]
    exercises = {
        e.id: e
        for e in (await db.scalars(select(Exercise).where(Exercise.id.in_(ex_ids)))).all()
    } if ex_ids else {}
    items = []
    for p in picked:
        ex = exercises.get(p.exercise_id)
        if ex is None:
            continue
        items.append(
            {
                "exercise_id": ex.id,
                "document_id": ex.document_id,
                "title": ex.title,
                "kind": ex.kind,
                "language": ex.language,
                "status": p.status,
                "next_date": p.next_date,
                "streak": int(p.streak or 0),
                "interval_days": int(p.interval_days or 1),
                "source": p.source,
            }
        )
    return {
        "items": items,
        "due_total": len(due),
        "daily_limit": max(1, limit),
        "remaining": max(0, len(due) - len(items)),
    }


async def memory_summary(db: AsyncSession) -> dict:
    """记忆状态与巩固结果汇总（首页/看板展示）。"""
    plans = (await db.scalars(select(RevisitPlan))).all()
    today_str = _today().isoformat()
    waiting = need_fix = consolidated = due_today = 0
    for p in plans:
        if p.status == REVISIT_CONSOLIDATED:
            consolidated += 1
        else:
            due_day = _parse_day(p.next_date)
            if p.status == REVISIT_WAITING:
                waiting += 1
            elif p.status == REVISIT_NEED_FIX:
                need_fix += 1
            if due_day is not None and due_day <= _parse_day(today_str):
                due_today += 1
    ev_rows = (
        await db.execute(
            select(RevisitEvent.result, func.count()).group_by(RevisitEvent.result)
        )
    ).all()
    counts = {r: int(n) for r, n in ev_rows}
    return {
        "waiting": waiting,
        "need_fix": need_fix,
        "consolidated": consolidated,
        "due_today": due_today,
        "total_plans": len(plans),
        "events_total": int(sum(counts.values())),
        "independent_pass": counts.get(REVISIT_RESULT_INDEPENDENT, 0),
        "assisted_pass": counts.get(REVISIT_RESULT_ASSISTED, 0),
        "failed": counts.get(REVISIT_RESULT_FAILED, 0),
    }


async def history_for_exercise(db: AsyncSession, exercise_id: str, limit: int = 30) -> list[dict]:
    rows = (
        await db.scalars(
            select(RevisitEvent)
            .where(RevisitEvent.exercise_id == exercise_id)
            .order_by(RevisitEvent.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": e.id,
            "day": e.day,
            "result": e.result,
            "used_hint": bool(e.used_hint),
            "used_answer": bool(e.used_answer),
            "used_history": bool(e.used_history),
            "gap_days": int(e.gap_days or 0),
            "status_after": e.status_after,
            "created_at": e.created_at,
        }
        for e in rows
    ]
