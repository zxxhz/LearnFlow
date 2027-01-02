"""云端 AI 助教会话、消息与待确认工具调用的租户库存储。

全部数据落在认证租户 ``learnflow.db``；不读取旧 relay.db，不使用进程内全局状态。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from server.admin_db import now_iso

ASSISTANT_CONTEXT_TYPES = ("document", "bank_question", "global")
CONVERSATION_KIND_ASSISTANT = "assistant"

SKIPPED_TOOL_RESULT: dict[str, Any] = {
    "status": "skipped",
    "message": "学员未授权本次操作，已跳过；请改用讲解说明，或提示学员到对应页面手动执行。",
}


def new_id() -> str:
    return uuid.uuid4().hex


def _parse_meta(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def message_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "conversation_id": str(row["conversation_id"]),
        "role": str(row["role"]),
        "content": str(row.get("content") or ""),
        "meta": _parse_meta(row.get("meta")),
        "created_at": str(row.get("created_at") or ""),
    }


def tool_call_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "conversation_id": str(row["conversation_id"]),
        "turn_id": str(row.get("turn_id") or ""),
        "session_gen": int(row.get("session_gen") or 0),
        "confirm_seq": int(row.get("confirm_seq") or 0),
        "tool_name": str(row.get("tool_name") or ""),
        "label": str(row.get("label") or ""),
        "summary": str(row.get("summary") or ""),
        "destructive": bool(int(row.get("destructive") or 0)),
        "args": _parse_meta(row.get("args_json")),
        "target_resource_type": str(row.get("target_resource_type") or ""),
        "target_resource_id": str(row.get("target_resource_id") or ""),
        "target_version": str(row.get("target_version") or ""),
        "input_digest": str(row.get("input_digest") or ""),
        "status": str(row.get("status") or "pending"),
        "decision": str(row.get("decision") or ""),
        "result": _parse_meta(row.get("result_json")) if row.get("result_json") else {},
        "invalidate": _parse_json_list(row.get("invalidate_json")),
        "error": str(row.get("error") or ""),
        "created_at": str(row.get("created_at") or ""),
        "expires_at": str(row.get("expires_at") or ""),
        "decided_at": row.get("decided_at"),
        "finished_at": row.get("finished_at"),
    }


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except Exception:  # noqa: BLE001
            return []
    return []


async def fetch_conversation(
    db: AsyncSession, conversation_id: str
) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM conversations WHERE id = :id"),
            {"id": conversation_id},
        )
    ).mappings().first()


async def get_or_create_assistant_session(
    db: AsyncSession, context_type: str, context_id: str
) -> Mapping[str, Any]:
    if context_type not in ASSISTANT_CONTEXT_TYPES:
        raise ValueError(f"不支持的会话归属域：{context_type}")
    norm_context_id = (context_id or "").strip() or "global"
    existing = (
        await db.execute(
            text(
                "SELECT * FROM conversations WHERE kind = 'assistant' "
                "AND context_type = :ct AND context_id = :cid "
                "ORDER BY created_at ASC LIMIT 1"
            ),
            {"ct": context_type, "cid": norm_context_id},
        )
    ).mappings().first()
    if existing is not None:
        return existing
    conv_id = new_id()
    await db.execute(
        text(
            "INSERT OR IGNORE INTO conversations "
            "(id, kind, annotation_id, context_type, context_id, created_at) "
            "VALUES (:id, 'assistant', NULL, :ct, :cid, :now)"
        ),
        {"id": conv_id, "ct": context_type, "cid": norm_context_id, "now": now_iso()},
    )
    row = (
        await db.execute(
            text(
                "SELECT * FROM conversations WHERE kind = 'assistant' "
                "AND context_type = :ct AND context_id = :cid "
                "ORDER BY created_at ASC LIMIT 1"
            ),
            {"ct": context_type, "cid": norm_context_id},
        )
    ).mappings().first()
    if row is None:
        raise RuntimeError("助教会话创建失败")
    return row


async def list_messages(db: AsyncSession, conversation_id: str) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM messages WHERE conversation_id = :cid "
                "ORDER BY created_at ASC, rowid ASC"
            ),
            {"cid": conversation_id},
        )
    ).mappings().all()
    return list(rows)


async def recent_messages(
    db: AsyncSession, conversation_id: str, limit: int = 30
) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM messages WHERE conversation_id = :cid "
                "ORDER BY created_at DESC, rowid DESC LIMIT :limit"
            ),
            {"cid": conversation_id, "limit": int(limit)},
        )
    ).mappings().all()
    return list(reversed(rows))


async def add_message(
    db: AsyncSession,
    conversation_id: str,
    role: str,
    content: str,
    meta: Optional[dict[str, Any]] = None,
) -> Mapping[str, Any]:
    msg_id = new_id()
    now = now_iso()
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    await db.execute(
        text(
            "INSERT INTO messages (id, conversation_id, role, content, meta, created_at) "
            "VALUES (:id, :cid, :role, :content, :meta, :now)"
        ),
        {
            "id": msg_id,
            "cid": conversation_id,
            "role": role,
            "content": content,
            "meta": meta_json,
            "now": now,
        },
    )
    return {
        "id": msg_id,
        "conversation_id": conversation_id,
        "role": role,
        "content": content,
        "meta": meta_json,
        "created_at": now,
    }


async def clear_messages(db: AsyncSession, conversation_id: str) -> int:
    await db.execute(text(
        "INSERT OR REPLACE INTO tombstones (entity_type,entity_id,deleted_at) "
        "SELECT 'message',id,:now FROM messages WHERE conversation_id=:cid"
    ), {"now": now_iso(), "cid": conversation_id})
    res = await db.execute(
        text("DELETE FROM messages WHERE conversation_id = :cid"),
        {"cid": conversation_id},
    )
    now = now_iso()
    await db.execute(
        text(
            "UPDATE assistant_tool_calls SET status = 'expired', decision = 'expire', "
            "result_json = :result, finished_at = :now "
            "WHERE conversation_id = :cid AND status IN ('pending', 'executing')"
        ),
        {
            "cid": conversation_id,
            "now": now,
            "result": json.dumps(SKIPPED_TOOL_RESULT, ensure_ascii=False),
        },
    )
    return int(res.rowcount or 0)


async def create_tool_call(
    db: AsyncSession,
    *,
    conversation_id: str,
    turn_id: str,
    session_gen: int,
    tool_name: str,
    label: str,
    summary: str,
    destructive: bool,
    args: dict[str, Any],
    target_resource_type: str,
    target_resource_id: str,
    target_version: str,
    input_digest: str,
    timeout_seconds: int = 180,
) -> Mapping[str, Any]:
    call_id = new_id()
    now_dt = datetime.now(timezone.utc)
    created_at = now_dt.isoformat()
    expires_at = (now_dt + timedelta(seconds=int(timeout_seconds))).isoformat()
    await db.execute(
        text(
            "INSERT INTO assistant_tool_calls "
            "(id, conversation_id, turn_id, session_gen, confirm_seq, tool_name, label, "
            " summary, destructive, args_json, target_resource_type, target_resource_id, "
            " target_version, input_digest, status, decision, result_json, invalidate_json, "
            " error, created_at, expires_at, decided_at, finished_at) "
            "VALUES (:id, :cid, :turn_id, :session_gen, :confirm_seq, :tool_name, :label, "
            "        :summary, :destructive, :args_json, :trt, :trid, :tv, :digest, "
            "        'pending', '', '', '[]', '', :created_at, :expires_at, NULL, NULL)"
        ),
        {
            "id": call_id,
            "cid": conversation_id,
            "turn_id": turn_id,
            "session_gen": int(session_gen),
            # 绑定本次调用，避开多轮对话序号重复；52 位能无损传给 JS。
            "confirm_seq": int(call_id[:13], 16) or 1,
            "tool_name": tool_name,
            "label": label,
            "summary": summary,
            "destructive": 1 if destructive else 0,
            "args_json": json.dumps(args or {}, ensure_ascii=False),
            "trt": target_resource_type,
            "trid": target_resource_id,
            "tv": target_version,
            "digest": input_digest,
            "created_at": created_at,
            "expires_at": expires_at,
        },
    )
    row = await fetch_tool_call(db, call_id)
    if row is None:
        raise RuntimeError("待确认工具记录创建失败")
    return row


async def fetch_tool_call(
    db: AsyncSession, call_id: str
) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM assistant_tool_calls WHERE id = :id"),
            {"id": call_id},
        )
    ).mappings().first()


async def find_pending_tool_call(
    db: AsyncSession, conversation_id: str, confirm_seq: Optional[int] = None
) -> Optional[Mapping[str, Any]]:
    params: dict[str, Any] = {"cid": conversation_id}
    seq_clause = ""
    if confirm_seq is not None:
        seq_clause = " AND confirm_seq = :seq"
        params["seq"] = int(confirm_seq)
    return (
        await db.execute(
            text(
                "SELECT * FROM assistant_tool_calls WHERE conversation_id = :cid "
                "AND status = 'pending'" + seq_clause + " "
                "ORDER BY created_at ASC, rowid ASC LIMIT 1"
            ),
            params,
        )
    ).mappings().first()


async def expire_tool_call(db: AsyncSession, call_id: str) -> None:
    now = now_iso()
    await db.execute(
        text(
            "UPDATE assistant_tool_calls SET status = 'expired', decision = 'expire', "
            "result_json = :result, finished_at = :now "
            "WHERE id = :id AND status = 'pending'"
        ),
        {
            "id": call_id,
            "now": now,
            "result": json.dumps(SKIPPED_TOOL_RESULT, ensure_ascii=False),
        },
    )


async def expire_pending_for_turn(
    db: AsyncSession, conversation_id: str, turn_id: str
) -> None:
    """流结束/断连时收口本轮仍 pending 的工具确认，避免旧卡片被后续请求误确认。"""
    await db.execute(
        text(
            "UPDATE assistant_tool_calls SET status = 'expired', decision = 'expire', "
            "result_json = :result, finished_at = :now "
            "WHERE conversation_id = :cid AND turn_id = :tid AND status = 'pending'"
        ),
        {
            "cid": conversation_id,
            "tid": turn_id,
            "now": now_iso(),
            "result": json.dumps(SKIPPED_TOOL_RESULT, ensure_ascii=False),
        },
    )


async def finish_tool_call(
    db: AsyncSession,
    call_id: str,
    *,
    status: str,
    result: dict[str, Any],
    invalidate: Optional[list[str]] = None,
    error: str = "",
) -> None:
    await db.execute(
        text(
            "UPDATE assistant_tool_calls SET status = :status, result_json = :result, "
            "invalidate_json = :inv, error = :error, finished_at = :now WHERE id = :id"
        ),
        {
            "id": call_id,
            "status": status,
            "result": json.dumps(result, ensure_ascii=False),
            "inv": json.dumps(list(invalidate or []), ensure_ascii=False),
            "error": error,
            "now": now_iso(),
        },
    )


__all__ = [
    "ASSISTANT_CONTEXT_TYPES",
    "CONVERSATION_KIND_ASSISTANT",
    "SKIPPED_TOOL_RESULT",
    "add_message",
    "clear_messages",
    "create_tool_call",
    "expire_pending_for_turn",
    "expire_tool_call",
    "fetch_conversation",
    "fetch_tool_call",
    "find_pending_tool_call",
    "finish_tool_call",
    "get_or_create_assistant_session",
    "list_messages",
    "message_out",
    "new_id",
    "recent_messages",
    "tool_call_out",
]
