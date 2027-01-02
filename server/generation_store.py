"""云端生成任务持久化、进度事件序号与 SSE 订阅总线。

所有任务、步骤检查点、attempt 用量与进度事件都落在认证租户的
``learnflow.db``；事件序号与状态变更在同一短事务内提交，提交后才通知订阅者。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.imports import sha256_hex
from server.admin_db import now_iso
from server.course_store import chapter_progress, fetch_documents
from server.tenant_db import tenant_engine_pool

logger = logging.getLogger("server.generation_store")

TERMINAL_TASK_STATUSES = ("done", "failed", "cancelled", "interrupted")
ACTIVE_TASK_STATUSES = ("pending", "running")


class TaskGoneError(RuntimeError):
    """任务或所属课程已被删除/取消，迟到结果不得复活。"""


def new_id() -> str:
    return uuid.uuid4().hex


def _loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        parsed = json.loads(raw) if raw else default
    except Exception:  # noqa: BLE001
        return default
    return parsed if isinstance(parsed, type(default)) else default


def task_out(row: Mapping[str, Any], *, steps: Optional[list[Mapping[str, Any]]] = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "course_id": row["course_id"],
        "input_version": int(row.get("input_version") or 1),
        "dedupe_key": row.get("dedupe_key") or "",
        "status": row["status"],
        "error": row.get("error"),
        "last_seq": int(row.get("last_seq") or 0),
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
    }
    if steps is not None:
        payload["steps"] = [step_out(s) for s in steps]
    return payload


def step_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "course_id": row.get("course_id") or "",
        "document_id": row.get("document_id") or "",
        "chapter_index": int(row.get("chapter_index") or 0),
        "operation": row.get("operation") or "chapter",
        "input_version": int(row.get("input_version") or 1),
        "round": int(row.get("round") or 1),
        "status": row["status"],
        "attempt_count": int(row.get("attempt_count") or 0),
        "error": row.get("error"),
        "summary": row.get("summary"),
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
    }


def attempt_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "step_id": row["step_id"],
        "chapter_index": int(row.get("chapter_index") or 0),
        "operation": row.get("operation") or "",
        "round": int(row.get("round") or 1),
        "scene": row.get("scene") or "",
        "model": row.get("model") or "",
        "status": row["status"],
        "prompt_tokens": int(row.get("prompt_tokens") or 0),
        "completion_tokens": int(row.get("completion_tokens") or 0),
        "total_tokens": int(row.get("total_tokens") or 0),
        "usage_estimated": bool(row.get("usage_estimated")),
        "error": row.get("error"),
        "started_at": row.get("started_at") or "",
        "finished_at": row.get("finished_at"),
        "duration_ms": row.get("duration_ms"),
    }


# ----------------------------------------------------
# 事件总线（按租户 + 任务隔离）
# ----------------------------------------------------
class TaskEventBus:
    def __init__(self, max_queue: int = 64) -> None:
        self.max_queue = max_queue
        self._subscribers: dict[tuple[str, str], set[asyncio.Queue]] = {}

    def subscribe(self, user_id: str, task_id: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.max_queue)
        self._subscribers.setdefault((str(user_id), str(task_id)), set()).add(queue)
        return queue

    def unsubscribe(self, user_id: str, task_id: str, queue: asyncio.Queue) -> None:
        key = (str(user_id), str(task_id))
        subs = self._subscribers.get(key)
        if not subs:
            return
        subs.discard(queue)
        if not subs:
            self._subscribers.pop(key, None)

    def publish(self, user_id: str, task_id: str, event: dict[str, Any]) -> None:
        key = (str(user_id), str(task_id))
        for queue in list(self._subscribers.get(key, set())):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # 队列溢出：丢弃积压并通知 SSE 端重新查持久化快照，避免进度错乱
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                try:
                    queue.put_nowait({"type": "resync", "task_id": str(task_id)})
                except asyncio.QueueFull:
                    pass

    def close_user(self, user_id: str, reason: str = "account disabled") -> int:
        """通知某租户所有事件流立即结束（禁用/删除/轮换后不再推送进度）。"""
        uid = str(user_id)
        closed = 0
        for (sub_user, task_id), queues in list(self._subscribers.items()):
            if sub_user != uid:
                continue
            for queue in list(queues):
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                try:
                    queue.put_nowait(
                        {
                            "type": "account_closed",
                            "task_id": str(task_id),
                            "detail": reason,
                        }
                    )
                    closed += 1
                except asyncio.QueueFull:
                    pass
        return closed

    def clear(self) -> None:
        self._subscribers.clear()


task_event_bus = TaskEventBus()


# ----------------------------------------------------
# 任务 / 步骤读写
# ----------------------------------------------------
async def create_task(
    db: AsyncSession,
    *,
    kind: str,
    course_id: str = "",
    input_version: int = 1,
    dedupe_key: str = "",
    session_gen: int = 0,
    status: str = "pending",
    request_json: dict[str, Any] | None = None,
    task_id: Optional[str] = None,
    started_at: Optional[str] = None,
) -> str:
    tid = task_id or new_id()
    now = now_iso()
    await db.execute(
        text(
            "INSERT INTO generation_tasks "
            "(id, kind, course_id, input_version, dedupe_key, session_gen, status, "
            " request_json, error, last_seq, created_at, updated_at, started_at, finished_at) "
            "VALUES (:id, :kind, :course_id, :input_version, :dedupe_key, :session_gen, "
            "        :status, :request_json, NULL, 0, :created_at, :updated_at, :started_at, NULL)"
        ),
        {
            "id": tid,
            "kind": kind,
            "course_id": course_id,
            "input_version": int(input_version),
            "dedupe_key": dedupe_key,
            "session_gen": int(session_gen),
            "status": status,
            "request_json": json.dumps(request_json or {}, ensure_ascii=False),
            "created_at": now,
            "updated_at": now,
            "started_at": started_at,
        },
    )
    return tid


async def create_step(
    db: AsyncSession,
    *,
    task_id: str,
    course_id: str = "",
    document_id: str = "",
    chapter_index: int = 0,
    operation: str = "chapter",
    input_version: int = 1,
    round: int = 1,
    status: str = "pending",
    step_id: Optional[str] = None,
) -> str:
    sid = step_id or new_id()
    now = now_iso()
    await db.execute(
        text(
            "INSERT INTO task_steps "
            "(id, task_id, course_id, document_id, chapter_index, operation, input_version, "
            " round, status, attempt_count, output_file_path, output_content_hash, summary, "
            " error, created_at, updated_at) "
            "VALUES (:id, :task_id, :course_id, :document_id, :chapter_index, :operation, "
            "        :input_version, :round, :status, 0, NULL, NULL, NULL, NULL, "
            "        :created_at, :updated_at)"
        ),
        {
            "id": sid,
            "task_id": task_id,
            "course_id": course_id,
            "document_id": document_id,
            "chapter_index": int(chapter_index),
            "operation": operation,
            "input_version": int(input_version),
            "round": int(round),
            "status": status,
            "created_at": now,
            "updated_at": now,
        },
    )
    return sid


async def fetch_task(db: AsyncSession, task_id: str) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text("SELECT * FROM generation_tasks WHERE id = :id"), {"id": task_id}
        )
    ).mappings().first()
    return row


async def fetch_latest_task_for_course(
    db: AsyncSession, course_id: str, *, kinds: Optional[tuple[str, ...]] = None
) -> Optional[Mapping[str, Any]]:
    if kinds:
        placeholders = ", ".join(f":k{i}" for i in range(len(kinds)))
        params: dict[str, Any] = {"cid": course_id}
        params.update({f"k{i}": k for i, k in enumerate(kinds)})
        sql = (
            "SELECT * FROM generation_tasks WHERE course_id = :cid "
            f"AND kind IN ({placeholders}) ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
    else:
        sql = (
            "SELECT * FROM generation_tasks WHERE course_id = :cid "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
        params = {"cid": course_id}
    return (await db.execute(text(sql), params)).mappings().first()


async def fetch_tasks_for_course(
    db: AsyncSession, course_id: str, *, kinds: Optional[tuple[str, ...]] = None
) -> list[Mapping[str, Any]]:
    if kinds:
        placeholders = ", ".join(f":k{i}" for i in range(len(kinds)))
        params: dict[str, Any] = {"cid": course_id}
        params.update({f"k{i}": k for i, k in enumerate(kinds)})
        sql = (
            "SELECT * FROM generation_tasks WHERE course_id = :cid "
            f"AND kind IN ({placeholders}) ORDER BY created_at ASC, rowid ASC"
        )
    else:
        sql = "SELECT * FROM generation_tasks WHERE course_id = :cid ORDER BY created_at ASC, rowid ASC"
        params = {"cid": course_id}
    return list((await db.execute(text(sql), params)).mappings().all())


async def fetch_active_task_for_course(
    db: AsyncSession, course_id: str
) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text(
                "SELECT * FROM generation_tasks WHERE course_id = :cid "
                "AND status IN ('pending', 'running') "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1"
            ),
            {"cid": course_id},
        )
    ).mappings().first()
    return row


async def fetch_steps(db: AsyncSession, task_id: str) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM task_steps WHERE task_id = :tid "
                "ORDER BY chapter_index ASC, round ASC, rowid ASC"
            ),
            {"tid": task_id},
        )
    ).mappings().all()
    return list(rows)


async def fetch_step(db: AsyncSession, step_id: str) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text("SELECT * FROM task_steps WHERE id = :id"), {"id": step_id}
        )
    ).mappings().first()
    return row


async def fetch_attempts(
    db: AsyncSession, *, task_id: Optional[str] = None, step_id: Optional[str] = None
) -> list[Mapping[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if task_id:
        clauses.append("task_id = :tid")
        params["tid"] = task_id
    if step_id:
        clauses.append("step_id = :sid")
        params["sid"] = step_id
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = (
        await db.execute(
            text(
                "SELECT * FROM model_attempts"
                + where
                + " ORDER BY started_at ASC, rowid ASC"
            ),
            params,
        )
    ).mappings().all()
    return list(rows)


async def emit_event(
    db: AsyncSession,
    task_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在调用方事务内分配下一序号并持久化事件（与状态变更同提交）。"""
    now = now_iso()
    result = await db.execute(
        text(
            "UPDATE generation_tasks SET last_seq = last_seq + 1, updated_at = :now "
            "WHERE id = :id RETURNING last_seq"
        ),
        {"now": now, "id": task_id},
    )
    seq = result.scalar_one_or_none()
    if seq is None:
        raise TaskGoneError(f"任务不存在或已删除：{task_id}")
    event: dict[str, Any] = dict(payload or {})
    event["type"] = event_type
    event["seq"] = int(seq)
    event["task_id"] = task_id
    event["at"] = now
    await db.execute(
        text(
            "INSERT INTO task_events (task_id, seq, event_type, payload_json, created_at) "
            "VALUES (:tid, :seq, :etype, :payload, :created_at)"
        ),
        {
            "tid": task_id,
            "seq": int(seq),
            "etype": event_type,
            "payload": json.dumps(event, ensure_ascii=False),
            "created_at": now,
        },
    )
    return event


def publish_event(user_id: str, event: dict[str, Any]) -> None:
    task_id = str(event.get("task_id") or "")
    if task_id:
        task_event_bus.publish(user_id, task_id, event)


async def events_after(
    db: AsyncSession, task_id: str, after_seq: int
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT payload_json FROM task_events "
                "WHERE task_id = :tid AND seq > :seq ORDER BY seq ASC"
            ),
            {"tid": task_id, "seq": int(after_seq)},
        )
    ).all()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            event = json.loads(row[0])
        except Exception:  # noqa: BLE001
            continue
        if isinstance(event, dict):
            out.append(event)
    return out


async def snapshot_for_task(
    db: AsyncSession, task: Mapping[str, Any]
) -> dict[str, Any]:
    docs = await fetch_documents(db, task["course_id"]) if task.get("course_id") else []
    steps = await fetch_steps(db, task["id"])
    return {
        "type": "snapshot",
        "task_id": task["id"],
        "course_id": task.get("course_id") or "",
        "seq": int(task.get("last_seq") or 0),
        "status": task["status"],
        "documents": [chapter_progress(d) for d in docs],
        "steps": [step_out(s) for s in steps],
    }


# ----------------------------------------------------
# staged 暂存文件与孤立文件清理
# ----------------------------------------------------
def staged_rel_path(course_id: str, document_id: str, task_id: str, step_id: str) -> str:
    return f"courses/{course_id}/{document_id}/staged/{task_id}_{step_id}.md"


def write_staged_file(workspace: Any, rel_path: str, content: str) -> str:
    target = workspace.resolve_file(rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)
    return sha256_hex(content)


def delete_staged_file(workspace: Any, rel_path: Optional[str]) -> None:
    if not rel_path:
        return
    try:
        target = workspace.resolve_file(rel_path)
        target.unlink(missing_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.unlink(missing_ok=True)
        parent = target.parent
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except Exception:  # noqa: BLE001
        logger.debug("清理暂存文件失败：%s", rel_path, exc_info=True)


async def cleanup_orphan_generation_files(workspace: Any, db: AsyncSession) -> int:
    """清理未被任何 staged 步骤引用的暂存文件与残留 .tmp；保护活跃 staged 输出。"""
    rows = (
        await db.execute(
            text(
                "SELECT output_file_path FROM task_steps "
                "WHERE status = 'staged' AND output_file_path IS NOT NULL"
            )
        )
    ).all()
    referenced = {str(row[0]) for row in rows if row[0]}
    removed = 0
    courses_dir = workspace.resolve_file("courses")
    if not courses_dir.is_dir():
        return 0
    for path in courses_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.name.endswith(".tmp"):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
            continue
        try:
            rel = path.relative_to(workspace.files_root.resolve()).as_posix()
        except ValueError:
            continue
        if "/staged/" in rel and rel not in referenced:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


__all__ = [
    "ACTIVE_TASK_STATUSES",
    "TERMINAL_TASK_STATUSES",
    "TaskEventBus",
    "TaskGoneError",
    "attempt_out",
    "cleanup_orphan_generation_files",
    "create_step",
    "create_task",
    "delete_staged_file",
    "emit_event",
    "events_after",
    "fetch_active_task_for_course",
    "fetch_attempts",
    "fetch_latest_task_for_course",
    "fetch_step",
    "fetch_steps",
    "fetch_task",
    "fetch_tasks_for_course",
    "new_id",
    "publish_event",
    "snapshot_for_task",
    "staged_rel_path",
    "step_out",
    "task_event_bus",
    "task_out",
    "write_staged_file",
]
