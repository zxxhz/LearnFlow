"""云端课程生命周期：安全删除（停止在途生成、防止迟到复活、写同步墓碑与解除关联）。"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from sqlalchemy import text

from server.admin_db import now_iso
from server.course_store import cleanup_course_dir
from server.generation_store import (
    delete_staged_file,
    emit_event,
    fetch_steps,
    publish_event,
)
from server.workspace import ServerLearningWorkspace

logger = logging.getLogger("server.course_lifecycle")

DELETE_REASON = "课程已删除，生成任务已取消"


def _chunks(items: list[str], size: int = 500) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _placeholders(prefix: str, items: list[str]) -> tuple[str, dict[str, str]]:
    sql = ",".join(f":{prefix}{i}" for i in range(len(items)))
    params = {f"{prefix}{i}": v for i, v in enumerate(items)}
    return sql, params


async def _record_tombstone(db: Any, kind: str, entity_id: str, deleted_at: str) -> None:
    await db.execute(
        text(
            "INSERT INTO tombstones (entity_type, entity_id, deleted_at) "
            "VALUES (:k, :id, :at) ON CONFLICT(entity_type, entity_id) "
            "DO UPDATE SET deleted_at = excluded.deleted_at"
        ),
        {"k": kind, "id": str(entity_id), "at": deleted_at},
    )


async def _record_tombstones(
    db: Any, kind: str, ids: list[str], deleted_at: str
) -> None:
    for entity_id in ids:
        if entity_id:
            await _record_tombstone(db, kind, entity_id, deleted_at)


async def _ids(db: Any, sql: str, params: dict[str, Any]) -> list[str]:
    return [str(x) for x in (await db.execute(text(sql), params)).scalars().all()]


async def delete_course_lifecycle(
    workspace: ServerLearningWorkspace, course_id: str
) -> bool:
    """删除课程。返回 False 表示课程不存在（含已彻底删除）。

    三阶段避免长事务与在途生成竞态：
    1) 短事务把课程标为 archived 并持久化取消所有活动任务/步骤/attempt；
    2) 取消并等待调度器在途协程、清理暂存文件；
    3) 短事务清理全部关联数据、解除外链并写同步墓碑，最后删除课程行与目录。
    课程在阶段 1 即 archived，所有读接口与生成提交均视其不存在；迟到结果即使
    进入提交路径也会因任务已取消或课程不存在而中止，不会复活课程。
    """
    uid = workspace.workspace_id
    deleted_at = now_iso()
    task_ids: list[str] = []
    staged_paths: list[str] = []
    events: list[dict[str, Any]] = []

    # 阶段 1：标记删除中 + 取消活动任务（短事务）
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        row = (
            await db.execute(
                text("SELECT id FROM courses WHERE id = :id"), {"id": course_id}
            )
        ).first()
        if row is None:
            await db.rollback()
            return False
        now = now_iso()
        await db.execute(
            text(
                "UPDATE courses SET status = 'archived', updated_at = :now "
                "WHERE id = :id"
            ),
            {"now": now, "id": course_id},
        )
        tasks = list(
            (
                await db.execute(
                    text(
                        "SELECT * FROM generation_tasks WHERE course_id = :cid "
                        "AND status IN ('pending', 'running')"
                    ),
                    {"cid": course_id},
                )
            )
            .mappings()
            .all()
        )
        for task in tasks:
            tid = str(task["id"])
            task_ids.append(tid)
            steps = await fetch_steps(db, tid)
            for step in steps:
                if step["status"] in ("pending", "running", "staged"):
                    if step.get("output_file_path"):
                        staged_paths.append(str(step["output_file_path"]))
                    await db.execute(
                        text(
                            "UPDATE task_steps SET status = 'cancelled', error = :err, "
                            "output_file_path = NULL, updated_at = :now WHERE id = :id"
                        ),
                        {"err": DELETE_REASON, "now": now, "id": step["id"]},
                    )
            await db.execute(
                text(
                    "UPDATE model_attempts SET status = 'cancelled', finished_at = :now, "
                    "error = :err WHERE task_id = :tid AND status = 'running'"
                ),
                {"now": now, "err": DELETE_REASON, "tid": tid},
            )
            await db.execute(
                text(
                    "UPDATE generation_tasks SET status = 'cancelled', error = :err, "
                    "updated_at = :now, finished_at = :now WHERE id = :id"
                ),
                {"err": DELETE_REASON, "now": now, "id": tid},
            )
            events.append(
                await emit_event(
                    db,
                    tid,
                    "task_cancelled",
                    {
                        "status": "cancelled",
                        "course_id": course_id,
                        "detail": DELETE_REASON,
                    },
                )
            )
        await db.commit()

    # 阶段 2：真正取消在途协程并等待退出，再清理暂存文件（不持事务）
    for evt in events:
        publish_event(uid, evt)
    if task_ids:
        from server.generation_runner import generation_scheduler

        await generation_scheduler.cancel_tasks(uid, task_ids)
    for rel_path in staged_paths:
        delete_staged_file(workspace, rel_path)

    # 阶段 3：删除关联数据 + 墓碑 + 解绑外链（短事务）
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        exists = (
            await db.execute(
                text("SELECT id FROM courses WHERE id = :id"), {"id": course_id}
            )
        ).first()
        if exists is None:
            await db.rollback()
            cleanup_course_dir(workspace, course_id)
            return True
        now = now_iso()
        doc_ids = await _ids(
            db, "SELECT id FROM documents WHERE course_id = :cid", {"cid": course_id}
        )
        kp_ids: list[str] = []
        ann_ids: list[str] = []
        quiz_ids: list[str] = []
        conv_ids: list[str] = []
        msg_ids: list[str] = []
        if doc_ids:
            ph, params = _placeholders("d", doc_ids)
            kp_ids = await _ids(
                db,
                f"SELECT id FROM knowledge_points WHERE document_id IN ({ph})",
                params,
            )
            ann_ids = await _ids(
                db, f"SELECT id FROM annotations WHERE document_id IN ({ph})", params
            )
            quiz_ids = await _ids(
                db, f"SELECT id FROM quizzes WHERE document_id IN ({ph})", params
            )
            ann_conv_ids = await _ids(
                db,
                f"SELECT id FROM conversations WHERE annotation_id IN "
                f"(SELECT id FROM annotations WHERE document_id IN ({ph}))",
                params,
            )
            doc_conv_ids = await _ids(
                db,
                f"SELECT id FROM conversations WHERE kind = 'assistant' "
                f"AND context_type = 'document' AND context_id IN ({ph})",
                params,
            )
            conv_ids = list(dict.fromkeys(ann_conv_ids + doc_conv_ids))
        ex_ids: list[str] = []
        if doc_ids:
            ph, params = _placeholders("d", doc_ids)
            ex_ids.extend(
                await _ids(
                    db, f"SELECT id FROM exercises WHERE document_id IN ({ph})", params
                )
            )
        if kp_ids:
            ph, params = _placeholders("k", kp_ids)
            ex_ids.extend(
                await _ids(
                    db,
                    f"SELECT id FROM exercises WHERE knowledge_point_id IN ({ph})",
                    params,
                )
            )
        ex_ids = list(dict.fromkeys(ex_ids))
        attempt_ids: list[str] = []
        plan_ids: list[str] = []
        event_ids: list[str] = []
        if ex_ids:
            ph, params = _placeholders("e", ex_ids)
            attempt_ids = await _ids(
                db,
                f"SELECT id FROM exercise_attempts WHERE exercise_id IN ({ph})",
                params,
            )
            plan_ids = await _ids(
                db, f"SELECT id FROM revisit_plans WHERE exercise_id IN ({ph})", params
            )
            event_ids = await _ids(
                db, f"SELECT id FROM revisit_events WHERE exercise_id IN ({ph})", params
            )
        if conv_ids:
            ph, params = _placeholders("c", conv_ids)
            msg_ids = await _ids(
                db, f"SELECT id FROM messages WHERE conversation_id IN ({ph})", params
            )

        # 解除外链，保持课程外引用一致
        await db.execute(
            text(
                "UPDATE mind_maps SET source = 'manual', course_id = NULL, "
                "updated_at = :now WHERE course_id = :cid"
            ),
            {"now": now, "cid": course_id},
        )
        await db.execute(
            text(
                "UPDATE bank_courses SET linked_course_id = '', updated_at = :now "
                "WHERE linked_course_id = :cid"
            ),
            {"now": now, "cid": course_id},
        )
        if doc_ids:
            ph, params = _placeholders("d", doc_ids)
            await db.execute(
                text(
                    f"UPDATE question_banks SET document_id = '', updated_at = :now "
                    f"WHERE document_id IN ({ph})"
                ),
                {**params, "now": now},
            )
        if kp_ids:
            ph, params = _placeholders("k", kp_ids)
            await db.execute(
                text(
                    f"UPDATE bank_questions SET knowledge_point_id = '', updated_at = :now "
                    f"WHERE knowledge_point_id IN ({ph})"
                ),
                {**params, "now": now},
            )

        # 删除关联数据（先子表后主表）
        if conv_ids:
            for chunk in _chunks(conv_ids):
                ph, params = _placeholders("c", chunk)
                await db.execute(
                    text(
                        f"DELETE FROM assistant_tool_calls WHERE conversation_id IN ({ph})"
                    ),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM messages WHERE conversation_id IN ({ph})"),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM conversations WHERE id IN ({ph})"), params
                )
        if ann_ids:
            for chunk in _chunks(ann_ids):
                ph, params = _placeholders("a", chunk)
                await db.execute(
                    text(f"DELETE FROM conversations WHERE annotation_id IN ({ph})"),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM annotations WHERE id IN ({ph})"), params
                )
        if kp_ids:
            for chunk in _chunks(kp_ids):
                ph, params = _placeholders("k", chunk)
                await db.execute(
                    text(f"DELETE FROM knowledge_points WHERE id IN ({ph})"), params
                )
        if ex_ids:
            for chunk in _chunks(ex_ids):
                ph, params = _placeholders("e", chunk)
                await db.execute(
                    text(f"DELETE FROM revisit_events WHERE exercise_id IN ({ph})"),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM revisit_plans WHERE exercise_id IN ({ph})"),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM exercise_attempts WHERE exercise_id IN ({ph})"),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM exercises WHERE id IN ({ph})"), params
                )
        if quiz_ids:
            for chunk in _chunks(quiz_ids):
                ph, params = _placeholders("q", chunk)
                await db.execute(
                    text(f"DELETE FROM quizzes WHERE id IN ({ph})"), params
                )
        if doc_ids:
            for chunk in _chunks(doc_ids):
                ph, params = _placeholders("d", chunk)
                await db.execute(
                    text(f"DELETE FROM fts_sections WHERE document_id IN ({ph})"),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM sections WHERE document_id IN ({ph})"), params
                )
                await db.execute(
                    text(f"DELETE FROM document_versions WHERE document_id IN ({ph})"),
                    params,
                )
                await db.execute(
                    text(f"DELETE FROM documents WHERE id IN ({ph})"), params
                )
        await db.execute(text("DELETE FROM courses WHERE id = :id"), {"id": course_id})

        # 同步墓碑（与桌面删除口径一致，额外覆盖会话/消息防止旧快照复活）
        await _record_tombstones(db, "course", [course_id], deleted_at)
        await _record_tombstones(db, "document", doc_ids, deleted_at)
        await _record_tombstones(db, "annotation", ann_ids, deleted_at)
        await _record_tombstones(db, "knowledge_point", kp_ids, deleted_at)
        await _record_tombstones(db, "exercise", ex_ids, deleted_at)
        await _record_tombstones(db, "exercise_attempt", attempt_ids, deleted_at)
        await _record_tombstones(db, "revisit_plan", plan_ids, deleted_at)
        await _record_tombstones(db, "revisit_event", event_ids, deleted_at)
        await _record_tombstones(db, "quiz", quiz_ids, deleted_at)
        await _record_tombstones(db, "conversation", conv_ids, deleted_at)
        await _record_tombstones(db, "message", msg_ids, deleted_at)
        await db.commit()

    cleanup_course_dir(workspace, course_id)
    return True


__all__ = ["DELETE_REASON", "delete_course_lifecycle"]
