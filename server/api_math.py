"""云端数学公式绘图与 AI 修复（受限子进程调度 + ModelCaller 用量）。"""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from learnflow_core.math_plot import MAX_EXPRESSIONS_CHARS, validate_plot_range
from learnflow_core.prompt import render_prompt
from learnflow_core.recompute import RecomputeKind

from server.api_generation import _error_json, _model_error_response
from server.model_client import ModelCaller, ModelError
from server.recompute_service import RecomputeFailedError, run_recompute
from server.sync_model_tasks import finish_sync_model_task, start_sync_model_task
from server.tenant_config import ModelConfigError, load_llm_runtime_config
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_math")

router = APIRouter(tags=["math"])


class PlotRequest(BaseModel):
    expressions: str
    x_min: float = -10.0
    x_max: float = 10.0

    @field_validator("expressions")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        v = str(v or "")
        if not v.strip():
            raise ValueError("表达式为空")
        if len(v) > MAX_EXPRESSIONS_CHARS:
            raise ValueError(f"表达式过长（上限 {MAX_EXPRESSIONS_CHARS} 字符）")
        return v

    @field_validator("x_min", "x_max")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(float(v)):
            raise ValueError("绘图区间无效")
        return float(v)

    @field_validator("x_max")
    @classmethod
    def _range(cls, v: float, info: Any) -> float:
        x_min = float(info.data.get("x_min", -10.0))
        validate_plot_range(x_min, float(v))
        return float(v)


class PlotFixRequest(BaseModel):
    expressions: str
    error: str
    x_min: float = -10.0
    x_max: float = 10.0

    @field_validator("expressions")
    @classmethod
    def _non_empty_expr(cls, v: str) -> str:
        v = str(v or "")
        if not v.strip():
            raise ValueError("表达式为空")
        if len(v) > MAX_EXPRESSIONS_CHARS:
            raise ValueError("表达式过长")
        return v

    @field_validator("error")
    @classmethod
    def _bound_error(cls, v: str) -> str:
        return str(v or "")[:1000]

    @field_validator("x_min", "x_max")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(float(v)):
            raise ValueError("绘图区间无效")
        return float(v)

    @field_validator("x_max")
    @classmethod
    def _range(cls, v: float, info: Any) -> float:
        x_min = float(info.data.get("x_min", -10.0))
        validate_plot_range(x_min, float(v))
        return float(v)


class PlotFixOutput(BaseModel):
    expressions: str

    @field_validator("expressions")
    @classmethod
    def _valid(cls, v: str) -> str:
        v = str(v or "")
        if not v.strip():
            raise ValueError("模型未返回修正后的表达式")
        if len(v) > MAX_EXPRESSIONS_CHARS:
            raise ValueError("修正后的表达式过长")
        return v


async def _render_via_scheduler(
    workspace: Any, expressions: str, x_min: float, x_max: float
) -> str:
    try:
        output = await run_recompute(
            RecomputeKind.MATH_RENDER,
            workspace.workspace_id,
            expressions.encode("utf-8"),
            {"x_min": float(x_min), "x_max": float(x_max)},
        )
    except RecomputeFailedError as exc:
        msg = (exc.error or "").strip()
        if exc.status == "timeout" or "硬超时" in msg:
            raise HTTPException(
                status_code=400, detail="数学表达式计算超时，请简化函数"
            ) from exc
        if "排队超时" in msg or "资源繁忙" in msg:
            raise HTTPException(
                status_code=503, detail="数学绘图服务繁忙，请稍后重试"
            ) from exc
        if "预算上限" in msg:
            raise HTTPException(status_code=400, detail=msg) from exc
        raise HTTPException(status_code=400, detail=msg or "绘图失败，请稍后重试") from exc
    svg = output.get("svg") if isinstance(output, dict) else None
    if not isinstance(svg, str) or not svg.strip():
        raise HTTPException(status_code=400, detail="绘图失败，请稍后重试")
    return svg


@router.post("/api/math/render")
async def render_math(body: PlotRequest):
    workspace = get_current_server_workspace()
    svg = await _render_via_scheduler(
        workspace, body.expressions, body.x_min, body.x_max
    )
    return {"svg": svg}


@router.post("/api/math/fix")
async def fix_math_plot(body: PlotFixRequest):
    workspace = get_current_server_workspace()
    try:
        config = await load_llm_runtime_config(workspace, scene="chat")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    prompt = render_prompt(
        "plot_fix",
        ORIGINAL_EXPRESSIONS=body.expressions[:MAX_EXPRESSIONS_CHARS],
        ERROR_MESSAGE=body.error[:1000],
    )
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="math_fix",
        operation="math_fix",
        request_json={"expressions_len": len(body.expressions)},
    )
    caller = ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=task_id,
        step_id=step_id,
        config=config,
        operation="math_fix",
        round=1,
    )
    try:
        fixed = await caller.call_json(
            [{"role": "user", "content": prompt}],
            PlotFixOutput.model_validate,
            max_retries=2,
        )
    except asyncio.CancelledError:
        await finish_sync_model_task(workspace, task_id, step_id, error="数学表达式修复请求已取消")
        raise
    except ModelError as exc:
        await finish_sync_model_task(workspace, task_id, step_id, error=exc.message)
        return _error_json(exc.http_status, exc.code, exc.message)
    except Exception:  # noqa: BLE001
        await finish_sync_model_task(workspace, task_id, step_id, error="数学表达式修复模型调用失败")
        raise
    await finish_sync_model_task(workspace, task_id, step_id)
    try:
        svg = await _render_via_scheduler(
            workspace, fixed.expressions, body.x_min, body.x_max
        )
    except HTTPException as exc:
        raise HTTPException(
            status_code=400, detail=f"AI 修正后仍无法绘图：{exc.detail}"
        ) from exc
    return {"expressions": fixed.expressions, "svg": svg}


__all__ = ["router"]
