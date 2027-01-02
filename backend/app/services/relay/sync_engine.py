"""桌面端双向同步引擎（批次 5 第二轮）。

通过当前设备 WebSocket 连接发送 sync_request，由云端做三方合并后把结果快照/冲突/已解决记录返回；
桌面在本地事务内应用结果并推进基准与游标。未配对、未授权、未协商同步协议或未连接时直接拒绝。
旧 HTTP 覆盖同步协议不再使用。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.relay_protocol import SYNC_PROTOCOL_V1
from learnflow_core.sync_core import (
    ALL_DOMAINS,
    SyncValidationError,
    base_marker_from_entry,
    canonical_json,
    entity_id_for,
    entry_from_base_marker,
    entry_from_payload,
    normalize_payload,
    payload_digest,
    matches_snapshot,
    resolve_conflict_payload,
    sha256_hex,
)
from app.core.db import async_session_factory
from app.models.base import utcnow_iso
from app.services.relay.client import SyncTransportError, relay_client
from app.services.relay.config import get_relay_config, normalize_http_url
from app.services.relay.device import load_or_create_device_identity
from app.services.relay.sync_store import (
    apply_local_entity,
    delete_local_entity,
    export_local_snapshot,
)

logger = logging.getLogger(__name__)


class SyncError(RuntimeError):
    def __init__(
        self, code: str, message: str, *, status_code: int = 400, retryable: bool = False
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.retryable = bool(retryable)


def _load_entry(raw: Any) -> Optional[dict[str, Any]]:
    if raw is None or raw == "":
        return None
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return None
    return value if isinstance(value, dict) else None


def _entry_json(entry: Optional[dict[str, Any]]) -> str:
    return json.dumps(entry, ensure_ascii=False)


def _current_scope(cfg: Any) -> Optional[dict[str, str]]:
    if not cfg.paired or not str(cfg.account_id or "").strip() or not str(cfg.server_url or "").strip():
        return None
    return {
        "server_url": normalize_http_url(cfg.server_url),
        "account_id": str(cfg.account_id).strip(),
    }


def _cfg_request_state(cfg: Any) -> dict[str, Any]:
    scope = _current_scope(cfg)
    return {
        "paired": bool(cfg.paired),
        "server_url": scope["server_url"] if scope else "",
        "account_id": scope["account_id"] if scope else "",
        "device_gen": int(cfg.device_gen or 0),
        "sync_granted": bool(cfg.sync_granted),
    }


async def _get_binding(db: AsyncSession) -> Optional[dict[str, str]]:
    row = (
        await db.execute(text("SELECT * FROM sync_binding WHERE id = 'local'"))
    ).mappings().first()
    if row is None:
        return None
    return {
        "server_url": str(row["server_url"] or ""),
        "account_id": str(row["account_id"] or ""),
        "device_id": str(row["device_id"] or ""),
        "bound_at": str(row["bound_at"] or ""),
    }


async def _set_binding(
    db: AsyncSession, scope: dict[str, str], device_id: str, now: str
) -> None:
    await db.execute(
        text(
            "INSERT INTO sync_binding (id, server_url, account_id, device_id, bound_at, updated_at) "
            "VALUES ('local', :url, :acc, :dev, :now, :now) "
            "ON CONFLICT(id) DO UPDATE SET server_url=excluded.server_url, "
            " account_id=excluded.account_id, device_id=excluded.device_id, "
            " bound_at=excluded.bound_at, updated_at=excluded.updated_at"
        ),
        {
            "url": scope["server_url"],
            "acc": scope["account_id"],
            "dev": str(device_id or ""),
            "now": now,
        },
    )


async def _metadata_counts(db: AsyncSession) -> dict[str, int]:
    out: dict[str, int] = {}
    for key, table in (
        ("bases", "sync_bases"),
        ("conflicts", "sync_conflicts"),
        ("operations", "sync_operations"),
        ("cursors", "sync_cursors"),
    ):
        value = (await db.execute(text(f"SELECT COUNT(*) FROM {table}"))).scalar()
        out[key] = int(value or 0)
    return out


async def _scope_status(
    db: AsyncSession, cfg: Any
) -> tuple[Optional[dict[str, str]], bool]:
    """返回 (当前绑定, 是否与当前配对账号/服务器不一致)。"""
    scope = _current_scope(cfg)
    if scope is None:
        raise SyncError(
            "PAIRING_REQUIRED", "设备尚未配对或配对信息不完整，无法同步", status_code=403
        )
    binding = await _get_binding(db)
    if binding is None:
        counts = await _metadata_counts(db)
        if any(counts.values()):
            # 历史未绑定元数据无法证明归属：按跨账号处理，必须显式确认重置
            return None, True
        return None, False
    changed = (
        binding["server_url"] != scope["server_url"]
        or binding["account_id"] != scope["account_id"]
    )
    return binding, changed


async def _open_conflict_count(db: AsyncSession) -> int:
    value = (
        await db.execute(
            text("SELECT COUNT(*) FROM sync_conflicts WHERE status = 'open' OR (status = 'resolved' AND resolved_uploaded = 0)")
        )
    ).scalar()
    return int(value or 0)


def _semantic_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for domain in ALL_DOMAINS:
        block = snapshot.get(domain) or {}
        out[domain] = {
            "entities": sorted(
                (
                    {
                        "id": entity_id_for(domain, entity),
                        "digest": payload_digest(domain, entity),
                    }
                    for entity in (block.get("entities") or [])
                ),
                key=lambda x: x["id"],
            ),
            "tombstones": sorted(
                str(t.get("entity_id") or "") for t in (block.get("tombstones") or [])
            ),
        }
    return out


def _local_state_digest(
    snapshot: dict[str, Any],
    bases: dict[str, Any],
    cursor: str,
    resolutions: list[dict[str, Any]],
) -> str:
    return sha256_hex(
        canonical_json(
            {
                "snapshot": _semantic_snapshot(snapshot),
                "bases": bases,
                "cursor": str(cursor or ""),
                "resolutions": sorted(
                    resolutions, key=lambda x: str(x.get("conflict_id") or "")
                ),
            }
        )
    )


def _assert_request_context(
    expected_scope: dict[str, str],
    expected_gen: int,
    *,
    phase: str,
) -> None:
    cfg_now = get_relay_config()
    scope_now = _current_scope(cfg_now)
    if (
        not cfg_now.paired
        or scope_now is None
        or scope_now != expected_scope
        or int(cfg_now.device_gen or 0) != int(expected_gen)
        or not cfg_now.sync_granted
    ):
        raise SyncError(
            "SYNC_STATE_CHANGED",
            f"{phase}配对/账号/服务器/设备代次/授权已变化，已中止同步，请重试",
            status_code=409,
            retryable=True,
        )
    connected = relay_client.connected_scope or {}
    if connected:
        try:
            conn_gen = int(connected.get("device_gen") or 0)
        except (TypeError, ValueError):
            conn_gen = -1
        if (
            str(connected.get("server_url") or "") != expected_scope["server_url"]
            or str(connected.get("account_id") or "") != expected_scope["account_id"]
            or conn_gen != int(expected_gen)
        ):
            raise SyncError(
                "SYNC_STATE_CHANGED",
                f"{phase}当前连接与本地配对账号/服务器/设备代次不一致，已中止同步，请重试",
                status_code=409,
                retryable=True,
            )


def _public_conflict_row(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "domain": str(row["domain"]),
        "entity_id": str(row["entity_id"]),
        "kind": str(row["kind"] or "fields"),
        "status": str(row["status"] or "open"),
        "local": _load_entry(row["local_json"]),
        "remote": _load_entry(row["remote_json"]),
        "base": _load_entry(row["base_json"]),
        "base_revision": str(row["base_revision"] or ""),
        "local_revision": str(row["local_revision"] or ""),
        "remote_revision": str(row["remote_revision"] or ""),
        "resolution": str(row["resolution"] or ""),
        "created_at": str(row["created_at"] or ""),
        "resolved_at": row["resolved_at"],
        "resolved_revision": str(row["resolved_revision"] or ""),
        "resolved_uploaded": bool(row["resolved_uploaded"]) if "resolved_uploaded" in row.keys() else False,
    }


async def get_local_bases_meta(
    db: AsyncSession, domains: list[str]
) -> dict[str, dict[str, dict[str, str]]]:
    out: dict[str, dict[str, dict[str, str]]] = {d: {} for d in domains}
    rows = (
        await db.execute(text("SELECT domain, entity_id, base_revision, base_digest FROM sync_bases"))
    ).mappings().all()
    for r in rows:
        domain = str(r["domain"])
        if domain in out:
            out[domain][str(r["entity_id"])] = {
                "base_revision": str(r["base_revision"] or ""),
                "base_digest": str(r["base_digest"] or ""),
            }
    return out


async def set_local_base(
    db: AsyncSession, domain: str, entity_id: str, entry: Optional[dict[str, Any]], now: str
) -> None:
    if entry is None:
        return
    marker = base_marker_from_entry(entry)
    await db.execute(
        text(
            "INSERT INTO sync_bases "
            "(domain, entity_id, base_revision, base_digest, base_snapshot, updated_at) "
            "VALUES (:d, :e, :rev, :dig, :snap, :now) "
            "ON CONFLICT(domain, entity_id) DO UPDATE SET base_revision=excluded.base_revision, "
            " base_digest=excluded.base_digest, base_snapshot=excluded.base_snapshot, "
            " updated_at=excluded.updated_at"
        ),
        {
            "d": domain,
            "e": entity_id,
            "rev": str(entry.get("revision") or ""),
            "dig": str(entry.get("digest") or ""),
            "snap": _entry_json(marker),
            "now": now,
        },
    )


async def get_local_cursor(db: AsyncSession) -> str:
    row = (
        await db.execute(text("SELECT cursor FROM sync_cursors WHERE domain = '*'"))
    ).first()
    return str(row[0] or "") if row else ""


async def set_local_cursor(db: AsyncSession, cursor: str, now: str) -> None:
    await db.execute(
        text(
            "INSERT INTO sync_cursors (domain, cursor, updated_at) VALUES ('*', :c, :now) "
            "ON CONFLICT(domain) DO UPDATE SET cursor=excluded.cursor, updated_at=excluded.updated_at"
        ),
        {"c": cursor, "now": now},
    )


async def list_local_conflicts(
    db: AsyncSession, *, include_resolved: bool = False
) -> list[dict[str, Any]]:
    cfg = get_relay_config()
    binding, changed = await _scope_status(db, cfg)
    if changed:
        raise SyncError(
            "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM",
            "同步元数据绑定于其他账号/服务器，禁止查看其冲突；请先回原账号处理并由本机管理员确认切换",
            status_code=409,
        )
    if binding is None:
        return []
    where = "" if include_resolved else " WHERE status = 'open'"
    rows = (
        await db.execute(
            text(f"SELECT * FROM sync_conflicts{where} ORDER BY created_at ASC, id ASC")
        )
    ).mappings().all()
    return [_public_conflict_row(r) for r in rows]


async def _upsert_local_conflict(
    db: AsyncSession,
    *,
    conflict: dict[str, Any],
    now: str,
) -> None:
    """保存云端冲突：桌面 local=本机当前，remote=云端当前。"""
    cid = str(conflict.get("id") or "")
    if not cid:
        return
    existing = (
        await db.execute(text("SELECT * FROM sync_conflicts WHERE id = :id"), {"id": cid})
    ).mappings().first()
    await db.execute(text(
        "DELETE FROM sync_conflicts WHERE domain=:d AND entity_id=:e AND status='open' AND id != :id"
    ), {"d": conflict["domain"], "e": conflict["entity_id"], "id": cid})
    local_entry = conflict.get("remote") or entry_from_payload(str(conflict["domain"]), None)
    remote_entry = conflict.get("local") or entry_from_payload(str(conflict["domain"]), None)
    base_entry = conflict.get("base")
    values = {
        "id": cid,
        "d": str(conflict.get("domain") or ""),
        "e": str(conflict.get("entity_id") or ""),
        "kind": str(conflict.get("kind") or "fields"),
        "local": _entry_json(local_entry),
        "remote": _entry_json(remote_entry),
        "base": _entry_json(base_entry),
        "brev": str(conflict.get("base_revision") or (base_entry or {}).get("revision") or ""),
        "lrev": str(conflict.get("remote_revision") or local_entry.get("revision") or ""),
        "rrev": str(conflict.get("local_revision") or remote_entry.get("revision") or ""),
        "created": str(conflict.get("created_at") or now),
    }
    if existing is None:
        await db.execute(
            text(
                "INSERT INTO sync_conflicts "
                "(id, domain, entity_id, kind, status, local_json, remote_json, base_json, "
                " base_revision, local_revision, remote_revision, resolution, created_at, "
                " resolved_at, resolved_revision, resolved_payload_json, resolved_deleted, "
                " resolved_uploaded) "
                "VALUES (:id, :d, :e, :kind, 'open', :local, :remote, :base, :brev, :lrev, :rrev, "
                "        '', :created, NULL, '', 'null', 0, 0)"
            ),
            values,
        )
    elif existing["status"] == "open":
        await db.execute(
            text(
                "UPDATE sync_conflicts SET kind=:kind, local_json=:local, remote_json=:remote, "
                " base_json=:base, base_revision=:brev, local_revision=:lrev, "
                " remote_revision=:rrev WHERE id=:id"
            ),
            values,
        )


async def _pending_resolutions(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM sync_conflicts WHERE status = 'resolved' AND resolved_uploaded = 0"
            )
        )
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for r in rows:
        payload_entry = _load_entry(r["resolved_payload_json"])
        action = "delete" if int(r["resolved_deleted"] or 0) else "write"
        item: dict[str, Any] = {
            "conflict_id": str(r["id"]),
            "domain": str(r["domain"]),
            "entity_id": str(r["entity_id"]),
            "action": action,
        }
        if action == "write" and isinstance(payload_entry, dict):
            item["resolved_payload"] = payload_entry.get("payload")
        out.append(item)
    return out


async def sync_now(
    *,
    mode: str = "both",
    operation_id: Optional[str] = None,
    auto: bool = False,
    confirm_account_change: bool = False,
) -> dict[str, Any]:
    cfg = get_relay_config()
    if not cfg.paired:
        raise SyncError("PAIRING_REQUIRED", "设备尚未配对，无法同步", status_code=403)
    scope = _current_scope(cfg)
    if scope is None:
        raise SyncError("PAIRING_REQUIRED", "配对信息不完整，请重新配对", status_code=403)
    expected_gen = int(cfg.device_gen or 0)
    if mode != "both":
        raise SyncError("SYNC_DIRECTION_UNSUPPORTED", "仅支持双向同步，未传输数据", status_code=400)
    op_id = (operation_id or "").strip() or ("sync_" + uuid.uuid4().hex)
    if len(op_id) > 128 or any(ord(ch) < 32 for ch in op_id):
        raise SyncError("SYNC_INVALID_OPERATION_ID", "同步操作 ID 无效", status_code=400)
    now = utcnow_iso()
    device_id = str(load_or_create_device_identity()["device_id"])

    async with async_session_factory() as db:
        binding, changed = await _scope_status(db, cfg)
        if changed and not confirm_account_change:
            raise SyncError(
                "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM",
                "同步账号或服务器已更换。"
                "请由本机管理员确认将本机学习数据合入新账号。",
                status_code=409,
            )
        if changed and confirm_account_change:
            open_count = await _open_conflict_count(db)
            if open_count > 0:
                raise SyncError(
                    "SYNC_UNRESOLVED_CONFLICTS",
                    f"原账号还有 {open_count} 项冲突未完成同步，请先切回原账号处理并同步",
                    status_code=409,
                )

    if not cfg.sync_granted:
        raise SyncError("SYNC_NOT_AUTHORIZED", "设备未获同步授权", status_code=403)
    if relay_client.status != "connected":
        raise SyncError("SYNC_NOT_CONNECTED", "设备尚未连接云端", status_code=503, retryable=True)
    if relay_client.sync_protocol != SYNC_PROTOCOL_V1:
        raise SyncError(
            "SYNC_PROTOCOL_NOT_NEGOTIATED",
            "未协商同步协议 lf-sync/1",
            status_code=403,
        )

    if changed and confirm_account_change:
        async with async_session_factory() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            try:
                cfg_lock = get_relay_config()
                if _cfg_request_state(cfg_lock) != _cfg_request_state(cfg):
                    raise SyncError(
                        "SYNC_STATE_CHANGED",
                        "设备授权或账号已变化，请重新同步",
                        status_code=409,
                        retryable=True,
                    )
                _binding_l, changed_l = await _scope_status(db, cfg_lock)
                if changed_l:
                    open_count = await _open_conflict_count(db)
                    if open_count > 0:
                        raise SyncError(
                            "SYNC_UNRESOLVED_CONFLICTS",
                            f"原账号还有 {open_count} 项冲突未完成同步，请先切回原账号处理并同步",
                            status_code=409,
                        )
                    for table in (
                        "sync_bases",
                        "sync_conflicts",
                        "sync_operations",
                        "sync_cursors",
                    ):
                        await db.execute(text(f"DELETE FROM {table}"))
                    await db.execute(text("DELETE FROM sync_tombstones"))
                    await _set_binding(db, scope, device_id, now)
                await db.commit()
            except Exception:
                await db.rollback()
                raise
    else:
        async with async_session_factory() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            try:
                cfg_lock = get_relay_config()
                if _cfg_request_state(cfg_lock) != _cfg_request_state(cfg):
                    raise SyncError(
                        "SYNC_STATE_CHANGED",
                        "设备授权或账号已变化，请重新同步",
                        status_code=409,
                        retryable=True,
                    )
                binding_l, changed_l = await _scope_status(db, cfg_lock)
                if changed_l:
                    raise SyncError(
                        "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM",
                        "设备授权或账号已变化，请重新同步",
                        status_code=409,
                    )
                if binding_l is None:
                    await _set_binding(db, scope, device_id, now)
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async with async_session_factory() as db:
        snapshot = await export_local_snapshot(db, list(ALL_DOMAINS))
        bases = await get_local_bases_meta(db, list(ALL_DOMAINS))
        cursor = await get_local_cursor(db)
        resolutions = await _pending_resolutions(db)
        semantic_snapshot = _semantic_snapshot(snapshot)
        local_state_digest = _local_state_digest(snapshot, bases, cursor, resolutions)
        input_digest = sha256_hex(
            canonical_json(
                {
                    "domains": list(ALL_DOMAINS),
                    "mode": mode,
                    "snapshot": semantic_snapshot,
                }
            )
        )
        existing_op = (
            await db.execute(
                text("SELECT * FROM sync_operations WHERE operation_id = :o"), {"o": op_id}
            )
        ).mappings().first()
        if existing_op is not None:
            if str(existing_op["input_digest"]) != input_digest:
                raise SyncError(
                    "SYNC_OPERATION_CONFLICT",
                    "此操作 ID 已用于其他同步内容",
                    status_code=409,
                )
            if str(existing_op["status"]) == "ok":
                try:
                    cached = json.loads(existing_op["response_json"])
                    if isinstance(cached, dict) and cached.get("ok"):
                        return cached
                except Exception:  # noqa: BLE001
                    pass

    payload = {
        "request_id": op_id,
        "domains": list(ALL_DOMAINS),
        "mode": mode,
        "cursor": cursor,
        "snapshot": snapshot,
        "bases": bases,
        "resolutions": resolutions,
    }

    _assert_request_context(scope, expected_gen, phase="发送请求前")
    async with async_session_factory() as db:
        binding_chk, changed_chk = await _scope_status(db, get_relay_config())
        if (
            changed_chk
            or binding_chk is None
            or binding_chk["server_url"] != scope["server_url"]
            or binding_chk["account_id"] != scope["account_id"]
        ):
            raise SyncError(
                "SYNC_STATE_CHANGED",
                "设备授权或账号已变化，请重新同步",
                status_code=409,
                retryable=True,
            )

    try:
        result = await relay_client.request_sync(payload, timeout=30.0)
    except SyncTransportError as exc:
        status = 403 if exc.code in (
            "SYNC_NOT_PAIRED",
            "SYNC_NOT_AUTHORIZED",
            "SYNC_PROTOCOL_NOT_NEGOTIATED",
            "DEVICE_GENERATION_MISMATCH",
            "DEVICE_UNAUTHORIZED",
        ) else 409 if exc.code == "SYNC_STATE_CHANGED" else 502
        raise SyncError(exc.code, exc.message, status_code=status, retryable=exc.retryable) from exc
    except Exception as exc:  # noqa: BLE001
        raise SyncError("SYNC_TRANSPORT_ERROR", f"同步连接异常，请稍后重试", status_code=502, retryable=True) from exc

    result_resolutions = result.get("resolutions") if isinstance(result.get("resolutions"), list) else []
    server_snapshot = result.get("snapshot") if isinstance(result.get("snapshot"), dict) else {}

    applied_written = 0
    applied_deleted = 0
    async with async_session_factory() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        try:
            cfg_lock = get_relay_config()
            scope_lock = _current_scope(cfg_lock)
            if (
                not cfg_lock.paired
                or scope_lock is None
                or scope_lock != scope
                or int(cfg_lock.device_gen or 0) != expected_gen
                or not cfg_lock.sync_granted
            ):
                raise SyncError(
                    "SYNC_STATE_CHANGED",
                    "设备授权或账号已变化，请重新同步",
                    status_code=409,
                    retryable=True,
                )
            connected = relay_client.connected_scope or {}
            if connected:
                try:
                    conn_gen = int(connected.get("device_gen") or 0)
                except (TypeError, ValueError):
                    conn_gen = -1
                if (
                    str(connected.get("server_url") or "") != scope["server_url"]
                    or str(connected.get("account_id") or "") != scope["account_id"]
                    or conn_gen != expected_gen
                ):
                    raise SyncError(
                        "SYNC_STATE_CHANGED",
                        "设备授权或账号已变化，请重新同步",
                        status_code=409,
                        retryable=True,
                    )
            binding_lock, changed_lock = await _scope_status(db, cfg_lock)
            if (
                changed_lock
                or binding_lock is None
                or binding_lock["server_url"] != scope["server_url"]
                or binding_lock["account_id"] != scope["account_id"]
            ):
                raise SyncError(
                    "SYNC_STATE_CHANGED",
                    "设备授权或账号已变化，请重新同步",
                    status_code=409,
                    retryable=True,
                )

            snapshot_now = await export_local_snapshot(db, list(ALL_DOMAINS))
            bases_now = await get_local_bases_meta(db, list(ALL_DOMAINS))
            cursor_now = await get_local_cursor(db)
            resolutions_now = await _pending_resolutions(db)
            if (
                _local_state_digest(snapshot_now, bases_now, cursor_now, resolutions_now)
                != local_state_digest
            ):
                raise SyncError(
                    "SYNC_LOCAL_CHANGED",
                    "等待云端响应时本机数据已更改，已保留本机修改，请重新同步",
                    status_code=409,
                    retryable=True,
                )
            snapshot = snapshot_now

            result_conflicts = (
                result.get("conflicts") if isinstance(result.get("conflicts"), list) else []
            )
            conflict_keys = {
                (str(c.get("domain") or ""), str(c.get("entity_id") or ""))
                for c in result_conflicts
                if isinstance(c, dict)
            }
            conflicted_doc_ids = {
                str(c.get("entity_id") or "")
                for c in result_conflicts
                if isinstance(c, dict) and c.get("domain") == "documents"
            }
            local_entity_digest: dict[tuple[str, str], str] = {}
            local_entity_present: set[tuple[str, str]] = set()
            local_tombstone_ids: set[tuple[str, str]] = set()
            for _domain in ALL_DOMAINS:
                _block = snapshot.get(_domain) or {}
                for _entity in _block.get("entities") or []:
                    try:
                        _eid = entity_id_for(_domain, _entity)
                        local_entity_digest[(_domain, _eid)] = payload_digest(_domain, _entity)
                        local_entity_present.add((_domain, _eid))
                    except Exception:  # noqa: BLE001
                        continue
                for _tomb in _block.get("tombstones") or []:
                    local_tombstone_ids.add((_domain, str(_tomb.get("entity_id") or "")))

            for item in result_resolutions:
                if not isinstance(item, dict):
                    continue
                domain = str(item.get("domain") or "")
                entity_id = str(item.get("entity_id") or "")
                if domain not in ALL_DOMAINS or not entity_id:
                    continue
                action = str(item.get("resolved_action") or "write")
                # Apply only the final merged snapshot below, never replay historical content.
                resolved_deleted = int(action == "delete")
                resolved_payload = entry_from_payload(domain, item.get("resolved_payload")) if not resolved_deleted else None
                entry = resolved_payload or entry_from_payload(domain, None, deleted_at=now)
                cid = str(item.get("id") or "")
                if cid:
                    await db.execute(
                        text(
                            "UPDATE sync_conflicts SET status='resolved', resolution=:res, "
                            " resolved_at=:at, resolved_revision=:rev, resolved_payload_json=:payload, "
                            " resolved_deleted=:deleted, resolved_uploaded=1 WHERE id=:id"
                        ),
                        {
                            "res": str(item.get("resolution") or "explicit"),
                            "at": str(item.get("resolved_at") or now),
                            "rev": str(entry.get("revision") or ""),
                            "payload": _entry_json(resolved_payload),
                            "deleted": resolved_deleted,
                            "id": cid,
                        },
                    )
            for item in resolutions:
                await db.execute(
                    text("UPDATE sync_conflicts SET resolved_uploaded=1 WHERE id=:id"),
                    {"id": str(item.get("conflict_id") or "")},
                )

            for conflict in result_conflicts:
                if isinstance(conflict, dict):
                    await _upsert_local_conflict(db, conflict=conflict, now=now)

            tombstone_first_domains = {
                "conversations",
                "learner_misconceptions",
                "bank_questions",
            }
            for domain in ALL_DOMAINS:
                block = server_snapshot.get(domain) if isinstance(server_snapshot, dict) else None
                if not isinstance(block, dict):
                    continue
                entities = block.get("entities") if isinstance(block.get("entities"), list) else []
                tombstones = block.get("tombstones") if isinstance(block.get("tombstones"), list) else []
                pending_entities: list[dict[str, Any]] = []
                for raw in entities:
                    if not isinstance(raw, dict):
                        continue
                    payload_obj = normalize_payload(domain, raw)
                    eid = entity_id_for(domain, payload_obj)
                    if (domain, eid) in conflict_keys:
                        continue
                    if domain == "document_versions" and eid.split(":", 1)[0] in conflicted_doc_ids:
                        continue
                    pending_entities.append(payload_obj)
                pending_tombs: list[tuple[str, str]] = []
                for tomb in tombstones:
                    if not isinstance(tomb, dict):
                        continue
                    eid = str(tomb.get("entity_id") or "")
                    if not eid or (domain, eid) in conflict_keys:
                        continue
                    pending_tombs.append((eid, str(tomb.get("deleted_at") or now)))

                async def _apply_tombs() -> None:
                    nonlocal applied_deleted
                    for eid, deleted_at in pending_tombs:
                        changed = (
                            (domain, eid) in local_entity_present
                            and (domain, eid) not in local_tombstone_ids
                        )
                        await delete_local_entity(db, domain, eid, deleted_at)
                        await set_local_base(
                            db,
                            domain,
                            eid,
                            entry_from_payload(domain, None, deleted_at=deleted_at),
                            now,
                        )
                        if changed:
                            applied_deleted += 1

                async def _apply_entities() -> None:
                    nonlocal applied_written
                    if domain == "bank_questions" and pending_entities:
                        await db.execute(
                            text("UPDATE bank_questions SET seq = seq + 1000000")
                        )
                    applied_ids: set[str] = set()
                    for payload_obj in pending_entities:
                        eid = entity_id_for(domain, payload_obj)
                        changed = local_entity_digest.get((domain, eid)) != payload_digest(
                            domain, payload_obj
                        )
                        await apply_local_entity(db, domain, payload_obj)
                        await set_local_base(
                            db, domain, eid, entry_from_payload(domain, payload_obj), now
                        )
                        applied_ids.add(eid)
                        if changed:
                            applied_written += 1
                    if domain == "bank_questions" and pending_entities:
                        rows = (
                            await db.execute(
                                text(
                                    "SELECT id, bank_id, seq FROM bank_questions "
                                    "ORDER BY bank_id, seq, id"
                                )
                            )
                        ).mappings().all()
                        by_bank: dict[str, list[Any]] = {}
                        for row in rows:
                            by_bank.setdefault(str(row["bank_id"]), []).append(row)
                        for bank_id, bank_rows in by_bank.items():
                            applied_seqs = [
                                int(r["seq"] or 0)
                                for r in bank_rows
                                if str(r["id"]) in applied_ids
                            ]
                            next_seq = max(applied_seqs, default=0) + 1
                            for r in bank_rows:
                                if str(r["id"]) in applied_ids:
                                    continue
                                await db.execute(
                                    text("UPDATE bank_questions SET seq = :seq WHERE id = :id"),
                                    {"seq": next_seq, "id": str(r["id"])},
                                )
                                next_seq += 1

                if domain in tombstone_first_domains:
                    await _apply_tombs()
                    await _apply_entities()
                else:
                    await _apply_entities()
                    await _apply_tombs()

            new_cursor = str(result.get("cursor") or now)
            await set_local_cursor(db, new_cursor, now)
            summary = {
                "ok": True,
                "operation_id": op_id,
                "mode": mode,
                "auto": bool(auto),
                "cursor": new_cursor,
                "counts": {
                    "written": applied_written,
                    "deleted": applied_deleted,
                    "conflicts": len(result_conflicts),
                    "resolutions": len(result_resolutions),
                },
                "conflicts": len(result_conflicts),
            }
            await db.execute(
                text(
                    "INSERT INTO sync_operations "
                    "(operation_id, input_digest, status, response_json, created_at) "
                    "VALUES (:o, :dig, 'ok', :resp, :now) "
                    "ON CONFLICT(operation_id) DO UPDATE SET input_digest=excluded.input_digest, "
                    " status=excluded.status, response_json=excluded.response_json, "
                    " created_at=excluded.created_at"
                ),
                {
                    "o": op_id,
                    "dig": input_digest,
                    "resp": json.dumps(summary, ensure_ascii=False),
                    "now": now,
                },
            )
            await db.execute(
                text(
                    "DELETE FROM sync_operations WHERE rowid IN ("
                    "SELECT rowid FROM sync_operations ORDER BY rowid DESC LIMIT -1 OFFSET 512"
                    ")"
                )
            )
            await db.commit()
            return summary
        except Exception:
            await db.rollback()
            raise


async def resolve_local_conflict(
    conflict_id: str,
    *,
    choice: str,
    merged_payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if choice not in ("local", "remote", "merged"):
        raise SyncError("SYNC_INVALID_CHOICE", "choice 仅支持 local / remote / merged", status_code=400)
    now = utcnow_iso()
    async with async_session_factory() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        try:
            cfg = get_relay_config()
            binding, changed = await _scope_status(db, cfg)
            if changed:
                raise SyncError(
                    "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM",
                    "同步元数据绑定于其他账号/服务器，禁止处理其冲突；请先回原账号处理",
                    status_code=409,
                )
            if binding is None:
                raise SyncError("CONFLICT_NOT_FOUND", "同步冲突不存在", status_code=404)
            row = (
                await db.execute(
                    text("SELECT * FROM sync_conflicts WHERE id = :id"), {"id": conflict_id}
                )
            ).mappings().first()
            if row is None:
                await db.rollback()
                raise SyncError("CONFLICT_NOT_FOUND", "同步冲突不存在", status_code=404)
            if row["status"] == "resolved":
                await db.rollback()
                return _public_conflict_row(row)
            domain = str(row["domain"])
            entity_id = str(row["entity_id"])
            local_entry = _load_entry(row["local_json"]) or entry_from_payload(domain, None)
            remote_entry = _load_entry(row["remote_json"]) or entry_from_payload(domain, None)
            base_entry = _load_entry(row["base_json"])
            current = await export_local_snapshot(db, [domain])
            if not matches_snapshot(domain, entity_id, current[domain], local_entry):
                raise SyncError("STALE_CONFLICT", "冲突后内容已变化，请重新同步再处理", status_code=409)
            resolution = resolve_conflict_payload(
                domain,
                local=local_entry,
                remote=remote_entry,
                base=base_entry,
                choice=choice,
                merged_payload=merged_payload,
                now=now,
            )
            if resolution["action"] == "delete":
                await delete_local_entity(db, domain, entity_id, now)
                entry = entry_from_payload(domain, None, deleted_at=now)
                resolved_deleted = 1
                resolved_payload = None
            else:
                payload_obj = normalize_payload(domain, resolution["payload"])
                if entity_id_for(domain, payload_obj) != entity_id:
                    raise SyncError("INVALID_MERGE", "合并不能更换实体 ID", status_code=400)
                await apply_local_entity(db, domain, payload_obj)
                entry = entry_from_payload(domain, payload_obj)
                resolved_deleted = 0
                resolved_payload = entry
            await db.execute(
                text(
                    "UPDATE sync_conflicts SET status='resolved', resolution=:res, "
                    " resolved_at=:at, resolved_revision=:rev, resolved_payload_json=:payload, "
                    " resolved_deleted=:deleted, resolved_uploaded=0 WHERE id=:id"
                ),
                {
                    "res": choice,
                    "at": now,
                    "rev": str(entry.get("revision") or ""),
                    "payload": _entry_json(resolved_payload),
                    "deleted": resolved_deleted,
                    "id": conflict_id,
                },
            )
            await set_local_base(db, domain, entity_id, entry, now)
            await db.commit()
            updated = (
                await db.execute(
                    text("SELECT * FROM sync_conflicts WHERE id = :id"), {"id": conflict_id}
                )
            ).mappings().first()
            result = _public_conflict_row(updated)
            result["resolved_action"] = "delete" if resolved_deleted else "write"
            result["resolved_payload"] = resolved_payload.get("payload") if resolved_payload else None
            return result
        except SyncError:
            raise
        except Exception:
            await db.rollback()
            raise


__all__ = [
    "SyncError",
    "get_local_bases_meta",
    "get_local_cursor",
    "list_local_conflicts",
    "resolve_local_conflict",
    "set_local_base",
    "set_local_cursor",
    "sync_now",
]
