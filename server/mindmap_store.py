"""云端思维导图存储、乐观版本控制与 AI 删除确认（租户 learnflow.db）。"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.mindmap import (
    MINDMAP_SOURCES,
    apply_mindmap_agent_op,
    count_nodes,
    delete_node_from_tree,
    find_node,
    normalize_node,
    sanitize_settings,
)
from learnflow_core.workspace import WorkspaceError

from server.admin_db import now_iso
from server.course_store import (
    canonical_digest,
    get_idempotency,
    insert_idempotency_placeholder,
    update_idempotency,
)

logger = logging.getLogger("server.mindmap_store")

CONFIRM_TIMEOUT_SECONDS = 180

SKIPPED_DELETE_RESULT: dict[str, Any] = {
    "name": "delete_nodes",
    "success": False,
    "detail": "学员未授权删除",
}


class MindmapVersionConflictError(RuntimeError):
    def __init__(self, current_version: int, updated_at: str) -> None:
        super().__init__("思维导图已被其他操作修改（版本冲突），请重新加载或另存后再试")
        self.current_version = int(current_version)
        self.updated_at = updated_at


def new_id() -> str:
    return uuid.uuid4().hex


def _loads_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _loads_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except Exception:  # noqa: BLE001
            return []
    return []


def mindmap_detail_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row.get("title") or "新建思维导图"),
        "topic": str(row.get("topic") or ""),
        "root": _loads_dict(row.get("root")),
        "settings": _loads_dict(row.get("settings")),
        "source": str(row.get("source") or "manual"),
        "course_id": row.get("course_id"),
        "version": int(row.get("version") or 1),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


def mindmap_summary_out(row: Mapping[str, Any]) -> dict[str, Any]:
    root = _loads_dict(row.get("root"))
    return {
        "id": str(row["id"]),
        "title": str(row.get("title") or "新建思维导图"),
        "topic": str(row.get("topic") or ""),
        "node_count": count_nodes(root),
        "source": str(row.get("source") or "manual"),
        "course_id": row.get("course_id"),
        "version": int(row.get("version") or 1),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


async def fetch_mindmap(db: AsyncSession, mindmap_id: str) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM mind_maps WHERE id = :id"), {"id": mindmap_id}
        )
    ).mappings().first()


async def list_mindmaps(db: AsyncSession) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text("SELECT * FROM mind_maps ORDER BY updated_at DESC, id DESC")
        )
    ).mappings().all()
    return list(rows)


async def create_mindmap(
    db: AsyncSession,
    *,
    title: str,
    topic: str = "",
    root: dict[str, Any],
    settings: dict[str, Any] | None = None,
    source: str = "manual",
    course_id: Optional[str] = None,
) -> Mapping[str, Any]:
    mm_id = new_id()
    now = now_iso()
    clean_source = source if source in MINDMAP_SOURCES else "manual"
    normalized_root = normalize_node(root, title or "新建思维导图")
    clean_settings = sanitize_settings(
        settings if isinstance(settings, dict) and settings else {"layout": "lr", "zoom": 1},
        normalized_root,
    )
    await db.execute(
        text(
            "INSERT INTO mind_maps "
            "(id, title, topic, root, settings, source, course_id, version, created_at, updated_at) "
            "VALUES (:id, :title, :topic, :root, :settings, :source, :course_id, 1, :now, :now)"
        ),
        {
            "id": mm_id,
            "title": (title or "新建思维导图").strip()[:255] or "新建思维导图",
            "topic": (topic or "").strip()[:255],
            "root": json.dumps(normalized_root, ensure_ascii=False),
            "settings": json.dumps(clean_settings, ensure_ascii=False),
            "source": clean_source,
            "course_id": (course_id or "").strip() or None,
            "now": now,
        },
    )
    row = await fetch_mindmap(db, mm_id)
    if row is None:
        raise RuntimeError("思维导图创建失败")
    return row


async def update_mindmap_in_tx(
    db: AsyncSession,
    mindmap_id: str,
    *,
    title: Optional[str] = None,
    topic: Optional[str] = None,
    root: Optional[dict[str, Any]] = None,
    settings: Optional[dict[str, Any]] = None,
    base_version: Optional[int] = None,
    base_updated_at: Optional[str] = None,
) -> Optional[Mapping[str, Any]]:
    """调用方持 BEGIN IMMEDIATE 事务；校验版本后整树更新并递增 version。"""
    row = await fetch_mindmap(db, mindmap_id)
    if row is None:
        return None
    current_version = int(row.get("version") or 1)
    current_updated = str(row.get("updated_at") or "")
    if base_version is not None and int(base_version) != current_version:
        raise MindmapVersionConflictError(current_version, current_updated)
    if base_updated_at is not None and str(base_updated_at) != current_updated:
        raise MindmapVersionConflictError(current_version, current_updated)
    new_title = str(row.get("title") or "新建思维导图")
    if title is not None:
        new_title = title.strip() or new_title
    new_topic = str(row.get("topic") or "")
    if topic is not None:
        new_topic = topic.strip()
    current_root = _loads_dict(row.get("root"))
    if root is not None:
        new_root = normalize_node(root, new_title)
    else:
        new_root = current_root
    current_settings = _loads_dict(row.get("settings"))
    if settings is not None:
        merged = {**current_settings, **settings}
    else:
        merged = current_settings
    clean_settings = sanitize_settings(merged, new_root)
    new_version = current_version + 1
    now = now_iso()
    await db.execute(
        text(
            "UPDATE mind_maps SET title = :title, topic = :topic, root = :root, "
            "settings = :settings, version = :version, updated_at = :now WHERE id = :id"
        ),
        {
            "title": new_title[:255],
            "topic": new_topic[:255],
            "root": json.dumps(new_root, ensure_ascii=False),
            "settings": json.dumps(clean_settings, ensure_ascii=False),
            "version": new_version,
            "now": now,
            "id": mindmap_id,
        },
    )
    return await fetch_mindmap(db, mindmap_id)


async def delete_mindmap_in_tx(db: AsyncSession, mindmap_id: str) -> bool:
    row = await fetch_mindmap(db, mindmap_id)
    if row is None:
        return False
    await db.execute(text("DELETE FROM mind_maps WHERE id = :id"), {"id": mindmap_id})
    return True


async def update_node_detail(workspace: Any, mindmap_id: str, node_id: str, detail: str) -> dict[str, Any]:
    """节点详情回写：仅改目标节点 detail，不整树覆盖，递增 version。"""
    attempts = 0
    while True:
        attempts += 1
        try:
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                row = await fetch_mindmap(db, mindmap_id)
                if row is None:
                    await db.rollback()
                    return {"persisted": False, "gone": True}
                root = _loads_dict(row.get("root"))
                target = find_node(root, node_id)
                if target is None:
                    await db.rollback()
                    return {"persisted": False, "node_missing": True}
                target["detail"] = (detail or "").strip()
                normalized = normalize_node(root, str(row.get("title") or "思维导图"))
                clean_settings = sanitize_settings(
                    _loads_dict(row.get("settings")), normalized
                )
                new_version = int(row.get("version") or 1) + 1
                now = now_iso()
                await db.execute(
                    text(
                        "UPDATE mind_maps SET root = :root, settings = :settings, "
                        "version = :version, updated_at = :now WHERE id = :id"
                    ),
                    {
                        "root": json.dumps(normalized, ensure_ascii=False),
                        "settings": json.dumps(clean_settings, ensure_ascii=False),
                        "version": new_version,
                        "now": now,
                        "id": mindmap_id,
                    },
                )
                await db.commit()
                return {
                    "persisted": True,
                    "version": new_version,
                    "updated_at": now,
                    "root": normalized,
                }
        except OperationalError as exc:
            msg = str(exc).lower()
            if attempts < 3 and ("locked" in msg or "busy" in msg):
                await asyncio.sleep(0.05 * attempts)
                continue
            logger.warning("节点详情回写失败：%s/%s", mindmap_id, node_id, exc_info=True)
            return {"persisted": False, "error": "学习库暂时繁忙，请稍后重试"}
        except WorkspaceError as exc:
            return {"persisted": False, "error": f"账号会话已失效：{exc}"}


# ----------------------------------------------------
# AI 删除确认（confirm_seq 绑定单次调用）
# ----------------------------------------------------
def _tool_call_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "mindmap_id": str(row["mindmap_id"]),
        "turn_id": str(row.get("turn_id") or ""),
        "session_gen": int(row.get("session_gen") or 0),
        "confirm_seq": int(row.get("confirm_seq") or 0),
        "tool_name": str(row.get("tool_name") or ""),
        "args": _loads_dict(row.get("args_json")),
        "summary": str(row.get("summary") or ""),
        "target_version": int(row.get("target_version") or 0),
        "status": str(row.get("status") or "pending"),
        "decision": str(row.get("decision") or ""),
        "result": _loads_dict(row.get("result_json")) if row.get("result_json") else {},
        "error": str(row.get("error") or ""),
        "created_at": str(row.get("created_at") or ""),
        "expires_at": str(row.get("expires_at") or ""),
        "decided_at": row.get("decided_at"),
        "finished_at": row.get("finished_at"),
    }


async def fetch_mindmap_tool_call(
    db: AsyncSession, call_id: str
) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM mindmap_tool_calls WHERE id = :id"), {"id": call_id}
        )
    ).mappings().first()


async def create_mindmap_tool_call(
    db: AsyncSession,
    *,
    mindmap_id: str,
    turn_id: str,
    session_gen: int,
    tool_name: str,
    args: dict[str, Any],
    summary: str,
    target_version: int,
    timeout_seconds: int = CONFIRM_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    call_id = new_id()
    now_dt = datetime.now(timezone.utc)
    created_at = now_dt.isoformat()
    expires_at = (now_dt + timedelta(seconds=int(timeout_seconds))).isoformat()
    confirm_seq = int(call_id[:13], 16) or 1
    await db.execute(
        text(
            "INSERT INTO mindmap_tool_calls "
            "(id, mindmap_id, turn_id, session_gen, confirm_seq, tool_name, args_json, "
            " summary, target_version, status, decision, result_json, error, "
            " created_at, expires_at, decided_at, finished_at) "
            "VALUES (:id, :mid, :tid, :gen, :seq, :name, :args, :summary, :tv, "
            "        'pending', '', '', '', :created, :expires, NULL, NULL)"
        ),
        {
            "id": call_id,
            "mid": mindmap_id,
            "tid": turn_id,
            "gen": int(session_gen),
            "seq": confirm_seq,
            "name": tool_name,
            "args": json.dumps(args or {}, ensure_ascii=False),
            "summary": summary,
            "tv": int(target_version),
            "created": created_at,
            "expires": expires_at,
        },
    )
    row = await fetch_mindmap_tool_call(db, call_id)
    if row is None:
        raise RuntimeError("导图待确认记录创建失败")
    return _tool_call_out(row)


async def find_pending_mindmap_tool_call(
    db: AsyncSession, mindmap_id: str, confirm_seq: int
) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text(
                "SELECT * FROM mindmap_tool_calls WHERE mindmap_id = :mid "
                "AND confirm_seq = :seq AND status = 'pending' "
                "ORDER BY created_at ASC, rowid ASC LIMIT 1"
            ),
            {"mid": mindmap_id, "seq": int(confirm_seq)},
        )
    ).mappings().first()


async def expire_mindmap_tool_call(db: AsyncSession, call_id: str) -> None:
    await db.execute(
        text(
            "UPDATE mindmap_tool_calls SET status = 'expired', decision = 'expire', "
            "result_json = :result, finished_at = :now "
            "WHERE id = :id AND status = 'pending'"
        ),
        {
            "id": call_id,
            "now": now_iso(),
            "result": json.dumps(SKIPPED_DELETE_RESULT, ensure_ascii=False),
        },
    )


async def expire_pending_mindmap_turn(
    db: AsyncSession, mindmap_id: str, turn_id: str
) -> None:
    await db.execute(
        text(
            "UPDATE mindmap_tool_calls SET status = 'expired', decision = 'expire', "
            "result_json = :result, finished_at = :now "
            "WHERE mindmap_id = :mid AND turn_id = :tid AND status = 'pending'"
        ),
        {
            "mid": mindmap_id,
            "tid": turn_id,
            "now": now_iso(),
            "result": json.dumps(SKIPPED_DELETE_RESULT, ensure_ascii=False),
        },
    )


async def finish_mindmap_tool_call(
    db: AsyncSession,
    call_id: str,
    *,
    status: str,
    result: dict[str, Any],
    error: str = "",
) -> None:
    await db.execute(
        text(
            "UPDATE mindmap_tool_calls SET status = :status, result_json = :result, "
            "error = :error, finished_at = :now WHERE id = :id"
        ),
        {
            "id": call_id,
            "status": status,
            "result": json.dumps(result, ensure_ascii=False),
            "error": error,
            "now": now_iso(),
        },
    )


async def confirm_mindmap_tool_call(
    workspace: Any,
    mindmap_id: str,
    *,
    approve: bool,
    confirm_seq: int,
) -> dict[str, Any]:
    """落学员确认/取消决定；确认时重校验账号代次、导图版本并按调用 ID 去重。"""
    async with workspace.session() as db:
        mm = await fetch_mindmap(db, mindmap_id)
        if mm is None:
            raise HTTPException(status_code=404, detail="思维导图不存在")
        await db.execute(text("BEGIN IMMEDIATE"))
        row = await find_pending_mindmap_tool_call(db, mindmap_id, confirm_seq)
        if row is None:
            await db.rollback()
            raise HTTPException(status_code=409, detail="当前没有等待确认的导图修改请求")
        now = now_iso()
        if str(row.get("expires_at") or "") <= now:
            await expire_mindmap_tool_call(db, str(row["id"]))
            await db.commit()
            raise HTTPException(status_code=409, detail="当前没有等待确认的导图修改请求")
        if int(row.get("session_gen") or 0) != int(workspace.session_gen or 0):
            await db.execute(
                text(
                    "UPDATE mindmap_tool_calls SET status = 'cancelled', decision = 'cancel', "
                    "result_json = :result, finished_at = :now WHERE id = :id AND status = 'pending'"
                ),
                {
                    "id": str(row["id"]),
                    "now": now,
                    "result": json.dumps(SKIPPED_DELETE_RESULT, ensure_ascii=False),
                },
            )
            await db.commit()
            raise HTTPException(status_code=409, detail="账号会话已变更，请重新发起请求")
        if not approve:
            await db.execute(
                text(
                    "UPDATE mindmap_tool_calls SET status = 'denied', decision = 'deny', "
                    "result_json = :result, decided_at = :now, finished_at = :now "
                    "WHERE id = :id AND status = 'pending'"
                ),
                {
                    "id": str(row["id"]),
                    "now": now,
                    "result": json.dumps(SKIPPED_DELETE_RESULT, ensure_ascii=False),
                },
            )
            await db.commit()
            return {"ok": True}
        res = await db.execute(
            text(
                "UPDATE mindmap_tool_calls SET status = 'executing', decision = 'approve', "
                "decided_at = :now WHERE id = :id AND status = 'pending'"
            ),
            {"id": str(row["id"]), "now": now},
        )
        if int(res.rowcount or 0) <= 0:
            await db.rollback()
            raise HTTPException(status_code=409, detail="当前没有等待确认的导图修改请求")
        await db.commit()
        call_row = _tool_call_out(row)

    # 执行阶段：独立短事务，重新校验账号（workspace.session）与目标版本
    tool_name = call_row["tool_name"]
    args = call_row["args"]
    node_ids = args.get("node_ids") if isinstance(args.get("node_ids"), list) else []
    call_id = call_row["id"]
    digest = canonical_digest(
        {
            "mindmap_id": mindmap_id,
            "tool_name": tool_name, "args": args,
            "target_version": call_row["target_version"],
        }
    )
    result: dict[str, Any] = {}
    status = "failed"
    attempts = 0
    try:
        while True:
            attempts += 1
            try:
                async with workspace.session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    existing = await get_idempotency(db, "mindmap.agent.write", call_id)
                    if existing is not None:
                        if existing["input_digest"] != digest:
                            await db.rollback()
                            result = {
                                "name": tool_name,
                                "success": False,
                                "detail": "工具调用参数与记录不一致",
                            }
                            break
                        if existing["response_json"]:
                            result = json.loads(existing["response_json"])
                            await db.rollback()
                            status = "executed" if result.get("success") else "failed"
                            break
                        await db.rollback()
                        result = {
                            "name": tool_name,
                            "success": False,
                            "detail": "导图删除正在执行中，请稍后重试",
                        }
                        break
                    mm = await fetch_mindmap(db, mindmap_id)
                    if mm is None:
                        await db.rollback()
                        result = {"name": tool_name, "success": False, "detail": "思维导图不存在"}
                        break
                    if int(mm.get("version") or 1) != int(call_row["target_version"]):
                        await db.rollback()
                        result = {
                            "name": tool_name,
                            "success": False,
                            "detail": "思维导图已被其他操作修改（版本冲突），请重新加载或另存后再试",
                        }
                        break
                    root = _loads_dict(mm.get("root"))
                    deleted: list[str] = []
                    if tool_name == "delete_nodes":
                        deleted = [str(nid) for nid in node_ids if delete_node_from_tree(root, str(nid))]
                        ok, detail = bool(deleted), "未找到待删节点"
                    elif tool_name in ("add_nodes", "update_node", "expand_branch"):
                        ok, detail = apply_mindmap_agent_op(root, tool_name, args, args.get("_selected"))
                    else:
                        ok, detail = False, "不支持的操作"
                    if not ok:
                        await db.rollback()
                        result = {"name": tool_name, "success": False, "detail": detail}
                        break
                    normalized = normalize_node(root, str(mm.get("title") or "思维导图"))
                    clean_settings = sanitize_settings(
                        _loads_dict(mm.get("settings")), normalized
                    )
                    new_version = int(mm.get("version") or 1) + 1
                    now = now_iso()
                    placeholder = await insert_idempotency_placeholder(
                        db, "mindmap.agent.write", call_id, digest
                    )
                    if placeholder is not None:
                        await db.rollback()
                        result = {
                            "name": tool_name,
                            "success": False,
                            "detail": "导图删除正在执行中，请稍后重试",
                        }
                        break
                    await db.execute(
                        text(
                            "UPDATE mind_maps SET root = :root, settings = :settings, "
                            "version = :version, updated_at = :now WHERE id = :id"
                        ),
                        {
                            "root": json.dumps(normalized, ensure_ascii=False),
                            "settings": json.dumps(clean_settings, ensure_ascii=False),
                            "version": new_version,
                            "now": now,
                            "id": mindmap_id,
                        },
                    )
                    result = {
                        "name": tool_name,
                        "success": True,
                        "deleted": deleted,
                    }
                    await update_idempotency(
                        db,
                        "mindmap.agent.write",
                        call_id,
                        status_code=200,
                        response_json=json.dumps(result, ensure_ascii=False),
                    )
                    await db.commit()
                    status = "executed"
                    break
            except OperationalError as exc:
                msg = str(exc).lower()
                if attempts < 3 and ("locked" in msg or "busy" in msg):
                    await asyncio.sleep(0.05 * attempts)
                    continue
                result = {
                    "name": tool_name,
                    "success": False,
                    "detail": "学习库暂时繁忙，请稍后重试",
                }
                break
    except WorkspaceError as exc:
        raise HTTPException(status_code=403, detail="账号会话已失效，请重新登录") from exc
    except Exception:  # noqa: BLE001
        logger.exception("导图删除确认执行异常：%s", call_id)
        result = {
            "name": tool_name,
            "success": False,
            "detail": "工具执行失败，请稍后重试",
        }

    error_text = "" if result.get("success") else str(result.get("detail") or "")
    try:
        async with workspace.session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            await finish_mindmap_tool_call(
                db, call_id, status=status, result=result, error=error_text
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("导图确认结果落库失败：%s", call_id, exc_info=True)
    return {"ok": True}


__all__ = [
    "CONFIRM_TIMEOUT_SECONDS",
    "MindmapVersionConflictError",
    "SKIPPED_DELETE_RESULT",
    "confirm_mindmap_tool_call",
    "create_mindmap",
    "create_mindmap_tool_call",
    "delete_mindmap_in_tx",
    "expire_mindmap_tool_call",
    "expire_pending_mindmap_turn",
    "fetch_mindmap",
    "fetch_mindmap_tool_call",
    "find_pending_mindmap_tool_call",
    "finish_mindmap_tool_call",
    "list_mindmaps",
    "mindmap_detail_out",
    "mindmap_summary_out",
    "update_mindmap_in_tx",
    "update_node_detail",
]
