import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.exercise import (
    ExerciseAttemptOut,
    ExerciseGenerateRequest,
    ExerciseOut,
    ExerciseSubmitRequest,
)
from app.services import exercise as exercise_service
from app.services.llm.errors import LLMError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/exercises", tags=["exercise"])


@router.post("/generate", response_model=list[ExerciseOut])
async def generate(body: ExerciseGenerateRequest, db: AsyncSession = Depends(get_db)):
    try:
        rows = await exercise_service.generate_for_kp(
            db, body.knowledge_point_id, body.language, body.count
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except LLMError:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 统一走 _attach_meta：补齐 unlocked 链路与 kp_title，并对未通关题目脱敏答案
    return await exercise_service._attach_meta(db, rows)


@router.get("", response_model=list[ExerciseOut])
async def list_exercises(document_id: str, db: AsyncSession = Depends(get_db)):
    return await exercise_service.list_for_document(db, document_id)


@router.get("/wrongbook", response_model=list[ExerciseOut])
async def wrongbook(db: AsyncSession = Depends(get_db)):
    """错题本：最近一次作答未通过的题（跨课程，含小测题）。"""
    return await exercise_service.wrongbook(db)


@router.post("/{exercise_id}/submit", response_model=ExerciseAttemptOut)
async def submit(exercise_id: str, body: ExerciseSubmitRequest, db: AsyncSession = Depends(get_db)):
    try:
        attempt = await exercise_service.submit(
            db, exercise_id, body.content, is_doubtful=body.is_doubtful,
            used_hint=body.used_hint, used_answer=body.used_answer,
            used_history=body.used_history, revisit_mode=body.revisit_mode,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except LLMError:
        raise
    return ExerciseAttemptOut.model_validate(attempt)


@router.post("/{exercise_id}/hard-bone")
async def toggle_hard_bone(exercise_id: str, db: AsyncSession = Depends(get_db)):
    """切换题目的“硬骨头”标记：标记后允许先跳过继续后续章节，在首页待攻克置顶（§4）。"""
    try:
        is_hard = await exercise_service.toggle_hard_bone(db, exercise_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, "is_hard_bone": is_hard}


@router.post("/{exercise_id}/bridge", response_model=list[ExerciseOut])
async def generate_bridge(exercise_id: str, db: AsyncSession = Depends(get_db)):
    """为攻坚受阻的难题生成 1-2 道微小支线搭桥小题（§4）。"""
    try:
        bridges = await exercise_service.generate_bridge_exercises(db, exercise_id)
        return await exercise_service._attach_meta(db, bridges)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except LLMError:
        # LLM 业务错误（未配置/限流等）交全局处理器给中文提示
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("生成支线小题失败: exercise=%s", exercise_id)
        raise HTTPException(status_code=500, detail="生成支线小题失败，请稍后重试")


@router.delete("/{exercise_id}")
async def remove(exercise_id: str, db: AsyncSession = Depends(get_db)):
    try:
        await exercise_service.delete_exercise(db, exercise_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True}
