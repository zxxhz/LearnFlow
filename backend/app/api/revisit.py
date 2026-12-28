"""原关卡复做 API（v0.6.4 §5.6.1）：辅助标记、手动加入、跳过、历史与汇总。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models import Exercise
from app.services import revisit as revisit_service

router = APIRouter(prefix="/revisit", tags=["revisit"])


class AssistBody(BaseModel):
    # hint / answer / favorite
    kind: str


@router.post("/exercises/{exercise_id}/assist")
async def mark_assist(exercise_id: str, body: AssistBody, db: AsyncSession = Depends(get_db)):
    """记录学习者使用了提示/查看答案/收藏 → 加入或标记复做计划。"""
    ex = await db.get(Exercise, exercise_id)
    if ex is None:
        raise HTTPException(status_code=404, detail="练习题不存在")
    if body.kind not in ("hint", "answer", "favorite"):
        raise HTTPException(status_code=400, detail="不支持的辅助类型")
    plan = await revisit_service.record_assist_marker(db, ex, body.kind)
    await db.commit()
    if plan is None:
        return {"ok": True, "in_pool": False}
    return {
        "ok": True,
        "in_pool": plan.status != "consolidated",
        "status": plan.status,
        "next_date": plan.next_date,
    }


@router.post("/exercises/{exercise_id}/add")
async def add_to_pool(exercise_id: str, db: AsyncSession = Depends(get_db)):
    """学习者手动加入复做池。"""
    try:
        plan = await revisit_service.add_manual(db, exercise_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    await db.commit()
    return {
        "ok": True,
        "status": plan.status if plan else "waiting",
        "next_date": plan.next_date if plan else "",
    }


@router.post("/exercises/{exercise_id}/skip")
async def skip_today(exercise_id: str, db: AsyncSession = Depends(get_db)):
    """跳过今天的复做提示（不阻塞新课；逾期保留）。"""
    plan = await revisit_service.skip_today(db, exercise_id)
    await db.commit()
    if plan is None:
        raise HTTPException(status_code=404, detail="该关卡未入复做池")
    return {"ok": True, "skipped_date": plan.skipped_date}


@router.get("/exercises/{exercise_id}/history")
async def history(exercise_id: str, db: AsyncSession = Depends(get_db)):
    return {
        "items": await revisit_service.history_for_exercise(db, exercise_id),
        "plan": (await _plan_dict(db, exercise_id)),
    }


async def _plan_dict(db: AsyncSession, exercise_id: str) -> dict | None:
    plan = await revisit_service.get_plan(db, exercise_id)
    if plan is None:
        return None
    return {
        "status": plan.status,
        "next_date": plan.next_date,
        "streak": int(plan.streak or 0),
        "interval_days": int(plan.interval_days or 1),
        "source": plan.source,
        "last_done_date": plan.last_done_date,
    }


@router.get("/summary")
async def summary(db: AsyncSession = Depends(get_db)):
    """记忆状态与巩固结果汇总。"""
    return await revisit_service.memory_summary(db)


@router.get("/today")
async def today(limit: int = 5, db: AsyncSession = Depends(get_db)):
    """到期复做推荐（首页「今天」用）：默认每日最多 5 道，加练可传更大 limit。"""
    return await revisit_service.today_recommendations(db, limit=max(1, min(50, limit)))
