"""云端重计算调度服务单例与统一调用辅助。"""
from __future__ import annotations

from typing import Any

from learnflow_core.recompute import (
    DEFAULT_RECOMPUTE_BUDGET,
    LocalSubprocessRecomputeScheduler,
    RecomputeKind,
    RecomputeRequest,
)

recompute_scheduler = LocalSubprocessRecomputeScheduler(DEFAULT_RECOMPUTE_BUDGET)


class RecomputeFailedError(RuntimeError):
    def __init__(self, status: str, error: str) -> None:
        super().__init__(error or status)
        self.status = status
        self.error = error or status


async def run_recompute(
    kind: RecomputeKind,
    workspace_id: str,
    data: bytes,
    meta: dict[str, Any] | None = None,
) -> Any:
    payload: dict[str, Any] = {"data": data}
    if meta:
        payload.update(meta)
    request = RecomputeRequest(
        kind=kind,
        workspace_id=str(workspace_id),
        input_size=len(data),
        payload=payload,
    )
    result = await recompute_scheduler.run(request)
    if result.status != "done":
        raise RecomputeFailedError(result.status, result.error)
    return result.output


__all__ = [
    "RecomputeFailedError",
    "recompute_scheduler",
    "run_recompute",
]
