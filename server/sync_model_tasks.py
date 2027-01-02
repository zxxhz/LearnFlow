"""同步模型调用（选段修订/图片转写）的任务与步骤意图记录。

这些调用不是课程逐章后台任务：任务不绑定 course_id，避免干扰课程进度 SSE 与
生成任务状态机；但每次实际模型调用仍通过 ``ModelCaller`` 写入 model_attempts，
并可按任务/步骤关联查询用量与恢复为 interrupted。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import text

from server.admin_db import now_iso
from server.generation_store import create_step, create_task
from server.tenant_db import tenant_engine_pool
from server.workspace import ServerLearningWorkspace

logger = logging.getLogger("server.sync_model_tasks")


async def start_sync_model_task(
    workspace: ServerLearningWorkspace,
    *,
    kind: str,
    operation: str,
    request_json: dict[str, Any] | None = None,
    chapter_index: int = 0,
) -> tuple[str, str]:
    now = now_iso()
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        task_id = await create_task(
            db,
            kind=kind,
            course_id="",
            input_version=1,
            dedupe_key="",
            session_gen=workspace.session_gen,
            status="running",
            request_json=request_json or {},
            started_at=now,
        )
        step_id = await create_step(
            db,
            task_id=task_id,
            course_id="",
            document_id="",
            chapter_index=chapter_index,
            operation=operation,
            input_version=1,
            round=1,
            status="running",
        )
        await db.commit()
    return task_id, step_id


async def finish_sync_model_task(
    workspace: ServerLearningWorkspace,
    task_id: str,
    step_id: str,
    *,
    error: Optional[str] = None,
) -> None:
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            now = now_iso()
            step_status = "failed" if error else "done"
            task_status = "failed" if error else "done"
            await db.execute(
                text(
                    "UPDATE task_steps SET status = :status, error = :error, "
                    "updated_at = :now WHERE id = :id"
                ),
                {"status": step_status, "error": error, "now": now, "id": step_id},
            )
            await db.execute(
                text(
                    "UPDATE generation_tasks SET status = :status, error = :error, "
                    "updated_at = :now, finished_at = :now WHERE id = :id"
                ),
                {"status": task_status, "error": error, "now": now, "id": task_id},
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("记录同步模型任务收尾失败：%s", task_id, exc_info=True)


def account_still_valid(user_id: str, session_gen: int) -> bool:
    from server.admin_db import admin_db

    user = admin_db.get_api_user_by_id(user_id)
    if not user or not user.get("enabled") or user.get("deleting"):
        return False
    try:
        return int(user.get("session_gen") or 1) == int(session_gen)
    except (TypeError, ValueError):
        return False


__all__ = [
    "account_still_valid",
    "finish_sync_model_task",
    "start_sync_model_task",
]
