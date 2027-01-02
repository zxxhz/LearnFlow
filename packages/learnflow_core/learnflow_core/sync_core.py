"""混合模式双向同步核心（批次 5 第二轮，共享纯逻辑）。

提供：
- 按域字段白名单与禁止设置/凭据字段校验；
- 统一摘要、修订号与基准快照表示；
- 三方合并（基准/本地/远端）、首次无基准比对、冲突保留（含删除与编辑并发）；
- 冲突显式处理（local / remote / merged，文档冲突生成新版本）；
- 墓碑与“缺字段不代表删除”语义；
- 自然键收敛（会话/消息、题库题目 seq、误区证据）与作答去重；
- 同步帧基础校验与错误码。

本模块不导入 app / server 或任何数据库驱动，两端共用。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Iterable, Optional

from .relay_protocol import SYNC_PROTOCOL_V1

PRIORITY_DOMAINS: tuple[str, ...] = (
    "courses",
    "documents",
    "document_versions",
    "annotations",
)

ALL_DOMAINS: tuple[str, ...] = PRIORITY_DOMAINS + (
    "knowledge_points",
    "quizzes",
    "exercises",
    "exercise_attempts",
    "revisit_plans",
    "revisit_events",
    "bank_courses",
    "question_banks",
    "bank_questions",
    "bank_attempts",
    "conversations",
    "messages",
    "learner_profiles",
    "learner_misconceptions",
)

SYNC_DOMAINS: tuple[str, ...] = ALL_DOMAINS

FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {
        "api_key",
        "server_token",
        "token",
        "access_token",
        "device_secret",
        "device_token",
        "secret",
        "secret_hash",
        "key_hash",
        "password",
        "password_hash",
        "preferences",
        "llm",
        "llm_meta",
        "tenant_secrets",
        "tenant_settings",
        "settings",
        "credentials",
        "ciphertext",
    }
)

SECTION_FIELDS: tuple[str, ...] = (
    "id",
    "document_id",
    "version",
    "order_index",
    "block_type",
    "heading_path",
    "content_hash",
    "text_excerpt",
)


class SyncValidationError(ValueError):
    def __init__(self, message: str, code: str = "SYNC_INVALID_PAYLOAD") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DomainSpec:
    name: str
    fields: tuple[str, ...]
    required: tuple[str, ...]
    digest_fields: tuple[str, ...]
    tombstone_kind: str = ""
    json_fields: tuple[str, ...] = ()
    derived_fields: tuple[str, ...] = ()
    natural_keys: tuple[tuple[str, ...], ...] = ()
    attempt_dedup: bool = False


def _spec(
    name: str,
    fields: Iterable[str],
    required: Iterable[str],
    *,
    digest_fields: Optional[Iterable[str]] = None,
    tombstone_kind: str = "",
    json_fields: Iterable[str] = (),
    derived_fields: Iterable[str] = (),
    natural_keys: Iterable[Iterable[str]] = (),
    attempt_dedup: bool = False,
) -> DomainSpec:
    field_tuple = tuple(fields)
    return DomainSpec(
        name=name,
        fields=field_tuple,
        required=tuple(required),
        digest_fields=tuple(digest_fields) if digest_fields is not None else field_tuple,
        tombstone_kind=tombstone_kind,
        json_fields=tuple(json_fields),
        derived_fields=tuple(derived_fields),
        natural_keys=tuple(tuple(k) for k in natural_keys),
        attempt_dedup=attempt_dedup,
    )


DOMAIN_SPECS: dict[str, DomainSpec] = {
    "courses": _spec(
        "courses",
        (
            "id",
            "title",
            "topic",
            "level",
            "outline",
            "status",
            "course_settings",
            "scope",
            "chapter_count",
            "created_at",
            "updated_at",
        ),
        ("id", "title"),
        digest_fields=(
            "id",
            "title",
            "topic",
            "level",
            "outline",
            "status",
            "course_settings",
            "scope",
            "chapter_count",
        ),
        tombstone_kind="course",
        json_fields=("outline", "course_settings"),
    ),
    "documents": _spec(
        "documents",
        (
            "id",
            "course_id",
            "chapter_index",
            "title",
            "version",
            "summary",
            "status",
            "source",
            "updated_at",
            "error",
            "content",
            "content_hash",
            "sections",
        ),
        ("id", "course_id", "title", "version", "content"),
        digest_fields=(
            "id",
            "course_id",
            "chapter_index",
            "title",
            "version",
            "summary",
            "status",
            "source",
            "content",
        ),
        tombstone_kind="document",
        derived_fields=("content_hash", "sections"),
    ),
    "document_versions": _spec(
        "document_versions",
        ("id", "document_id", "version", "content", "content_hash", "created_at"),
        ("id", "document_id", "version", "content"),
        digest_fields=("id", "document_id", "version", "content"),
        derived_fields=("content_hash",),
    ),
    "annotations": _spec(
        "annotations",
        (
            "id",
            "document_id",
            "section_id",
            "version",
            "exact",
            "prefix",
            "suffix",
            "start_offset",
            "end_offset",
            "color",
            "note",
            "status",
            "is_auto",
            "created_at",
            "updated_at",
        ),
        ("id", "document_id", "section_id", "exact"),
        digest_fields=(
            "id",
            "document_id",
            "section_id",
            "version",
            "exact",
            "prefix",
            "suffix",
            "start_offset",
            "end_offset",
            "color",
            "note",
            "status",
            "is_auto",
        ),
        tombstone_kind="annotation",
    ),
    "knowledge_points": _spec(
        "knowledge_points",
        ("id", "document_id", "title", "summary", "section_ids", "tags", "created_at"),
        ("id", "document_id", "title"),
        digest_fields=("id", "document_id", "title", "summary", "section_ids", "tags"),
        tombstone_kind="knowledge_point",
        json_fields=("section_ids", "tags"),
    ),
    "quizzes": _spec(
        "quizzes",
        ("id", "document_id", "course_id", "kp_ids", "title", "created_at"),
        ("id", "document_id"),
        digest_fields=("id", "document_id", "course_id", "kp_ids", "title"),
        tombstone_kind="quiz",
        json_fields=("kp_ids",),
    ),
    "exercises": _spec(
        "exercises",
        (
            "id",
            "knowledge_point_id",
            "document_id",
            "kind",
            "title",
            "task_md",
            "language",
            "skeleton_code",
            "expected_output",
            "reference_answer",
            "options",
            "answer",
            "quiz_id",
            "order_index",
            "hints",
            "reference_code",
            "is_hard_bone",
            "parent_exercise_id",
            "self_verified",
            "teaching_files",
            "created_at",
        ),
        ("id", "title"),
        digest_fields=(
            "id",
            "knowledge_point_id",
            "document_id",
            "kind",
            "title",
            "task_md",
            "language",
            "skeleton_code",
            "expected_output",
            "reference_answer",
            "options",
            "answer",
            "quiz_id",
            "order_index",
            "hints",
            "reference_code",
            "is_hard_bone",
            "parent_exercise_id",
            "self_verified",
            "teaching_files",
        ),
        tombstone_kind="exercise",
        json_fields=("hints", "teaching_files"),
    ),
    "exercise_attempts": _spec(
        "exercise_attempts",
        (
            "id",
            "exercise_id",
            "content",
            "status",
            "exit_code",
            "stdout",
            "stderr",
            "duration_ms",
            "passed",
            "is_doubtful",
            "feedback",
            "created_at",
            "is_revoked",
            "updated_at",
        ),
        ("id", "exercise_id"),
        digest_fields=(
            "id",
            "exercise_id",
            "content",
            "status",
            "exit_code",
            "stdout",
            "stderr",
            "duration_ms",
            "passed",
            "is_doubtful",
            "feedback",
            "is_revoked",
        ),
        tombstone_kind="exercise_attempt",
        attempt_dedup=True,
    ),
    "revisit_plans": _spec(
        "revisit_plans",
        (
            "id",
            "exercise_id",
            "document_id",
            "knowledge_point_id",
            "source",
            "status",
            "next_date",
            "interval_days",
            "streak",
            "last_done_date",
            "skipped_date",
            "is_manual",
            "updated_at",
            "created_at",
        ),
        ("id", "exercise_id"),
        digest_fields=(
            "id",
            "exercise_id",
            "document_id",
            "knowledge_point_id",
            "source",
            "status",
            "next_date",
            "interval_days",
            "streak",
            "last_done_date",
            "skipped_date",
            "is_manual",
        ),
        tombstone_kind="revisit_plan",
    ),
    "revisit_events": _spec(
        "revisit_events",
        (
            "id",
            "plan_id",
            "exercise_id",
            "day",
            "result",
            "used_hint",
            "used_answer",
            "used_history",
            "content",
            "stdout",
            "stderr",
            "gap_days",
            "status_after",
            "created_at",
        ),
        ("id", "exercise_id"),
        digest_fields=(
            "id",
            "plan_id",
            "exercise_id",
            "day",
            "result",
            "used_hint",
            "used_answer",
            "used_history",
            "content",
            "stdout",
            "stderr",
            "gap_days",
            "status_after",
        ),
        tombstone_kind="revisit_event",
    ),
    "bank_courses": _spec(
        "bank_courses",
        ("id", "name", "description", "linked_course_id", "sort_order", "created_at", "updated_at"),
        ("id", "name"),
        digest_fields=("id", "name", "description", "linked_course_id", "sort_order"),
        tombstone_kind="bank_course",
    ),
    "question_banks": _spec(
        "question_banks",
        (
            "id",
            "name",
            "source_file",
            "question_count",
            "ai_prompt",
            "bank_course_id",
            "chapter_order",
            "sort_order",
            "document_id",
            "created_at",
            "updated_at",
        ),
        ("id", "name"),
        digest_fields=(
            "id",
            "name",
            "source_file",
            "question_count",
            "ai_prompt",
            "bank_course_id",
            "chapter_order",
            "sort_order",
            "document_id",
        ),
        tombstone_kind="bank",
    ),
    "bank_questions": _spec(
        "bank_questions",
        (
            "id",
            "bank_id",
            "seq",
            "qtype",
            "title",
            "options",
            "answer",
            "answer_raw",
            "difficulty",
            "explanation",
            "ai_explanation",
            "images",
            "knowledge_point_id",
            "is_favorite",
            "is_key",
            "is_slain",
            "created_at",
            "updated_at",
        ),
        ("id", "bank_id", "seq"),
        digest_fields=(
            "id",
            "bank_id",
            "seq",
            "qtype",
            "title",
            "options",
            "answer",
            "answer_raw",
            "difficulty",
            "explanation",
            "ai_explanation",
            "images",
            "knowledge_point_id",
            "is_favorite",
            "is_key",
            "is_slain",
        ),
        tombstone_kind="bank_question",
        json_fields=("options", "images"),
        natural_keys=(("bank_id", "seq"),),
    ),
    "bank_attempts": _spec(
        "bank_attempts",
        (
            "id",
            "bank_id",
            "question_id",
            "content",
            "passed",
            "is_doubtful",
            "is_revoked",
            "created_at",
            "updated_at",
        ),
        ("id", "bank_id", "question_id"),
        digest_fields=(
            "id",
            "bank_id",
            "question_id",
            "content",
            "passed",
            "is_doubtful",
            "is_revoked",
        ),
        tombstone_kind="bank_attempt",
        attempt_dedup=True,
    ),
    "conversations": _spec(
        "conversations",
        ("id", "kind", "annotation_id", "context_type", "context_id", "created_at"),
        ("id", "kind"),
        digest_fields=("id", "kind", "annotation_id", "context_type", "context_id"),
        tombstone_kind="conversation",
        natural_keys=(("kind", "context_type", "context_id"), ("annotation_id",)),
    ),
    "messages": _spec(
        "messages",
        ("id", "conversation_id", "role", "content", "meta", "created_at"),
        ("id", "conversation_id", "role"),
        digest_fields=("id", "conversation_id", "role", "content", "meta"),
        tombstone_kind="message",
        json_fields=("meta",),
    ),
    "learner_profiles": _spec(
        "learner_profiles",
        ("id", "background_summary", "socratic_mode", "updated_at", "revision"),
        ("id",),
        digest_fields=("id", "background_summary", "socratic_mode", "revision"),
        tombstone_kind="learner_profile",
    ),
    "learner_misconceptions": _spec(
        "learner_misconceptions",
        (
            "id",
            "topic",
            "tag",
            "evidence",
            "status",
            "resolved_at",
            "scope",
            "source_type",
            "source_id",
            "evidence_sources",
            "created_at",
        ),
        ("id", "scope", "topic", "tag"),
        digest_fields=(
            "id",
            "topic",
            "tag",
            "evidence",
            "status",
            "resolved_at",
            "scope",
            "source_type",
            "source_id",
            "evidence_sources",
        ),
        tombstone_kind="misconception",
        json_fields=("evidence_sources",),
        natural_keys=(("scope", "topic", "tag"),),
    ),
}


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def entity_id_for(domain: str, payload: dict[str, Any]) -> str:
    if domain == "document_versions":
        return f"{payload.get('document_id')}:{payload.get('version')}"
    return str(payload.get("id") or "")


def _validate_sections(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SyncValidationError("documents.sections 必须是数组")
    out: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise SyncValidationError("documents.sections 项必须是对象")
        extra = set(item.keys()) - set(SECTION_FIELDS)
        if extra:
            if extra & FORBIDDEN_FIELDS:
                raise SyncValidationError(
                    "同步载荷包含禁止字段", code="SYNC_FORBIDDEN_FIELD"
                )
            raise SyncValidationError(
                f"documents.sections 含未授权字段：{', '.join(sorted(extra))}",
                code="SYNC_FIELD_NOT_ALLOWED",
            )
        entry = {k: item.get(k) for k in SECTION_FIELDS if k in item}
        entry["heading_path"] = (
            entry["heading_path"]
            if isinstance(entry.get("heading_path"), str)
            else canonical_json(entry.get("heading_path") or [])
        )
        out.append(entry)
    return out


def normalize_payload(
    domain: str,
    payload: Any,
    *,
    base_payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """按域白名单校验并补齐缺省字段（缺字段沿用基准，不代表删除）。"""
    if domain not in DOMAIN_SPECS:
        raise SyncValidationError(
            f"不允许同步的域：{domain}", code="SYNC_DOMAIN_NOT_ALLOWED"
        )
    if not isinstance(payload, dict):
        raise SyncValidationError("实体载荷必须是对象")
    spec = DOMAIN_SPECS[domain]
    keys = {str(k) for k in payload.keys()}
    forbidden = sorted(keys & FORBIDDEN_FIELDS)
    if forbidden:
        raise SyncValidationError(
            f"同步载荷包含禁止字段：{', '.join(forbidden)}",
            code="SYNC_FORBIDDEN_FIELD",
        )
    unknown = sorted(keys - set(spec.fields))
    if unknown:
        raise SyncValidationError(
            f"域 {domain} 含未授权字段：{', '.join(unknown)}",
            code="SYNC_FIELD_NOT_ALLOWED",
        )
    merged: dict[str, Any] = dict(base_payload or {})
    for key, value in payload.items():
        merged[key] = value
    for field in spec.json_fields:
        if field in merged and not isinstance(merged[field], str):
            merged[field] = json.dumps(merged[field], ensure_ascii=False)
    if domain == "documents":
        if "sections" in merged:
            merged["sections"] = _validate_sections(merged.get("sections"))
        if "content" in merged and merged.get("content") is not None:
            merged["content"] = str(merged.get("content") or "")
        content = str(merged.get("content") or "")
        merged["content_hash"] = sha256_hex(content)
    if domain == "document_versions":
        content = str(merged.get("content") or "")
        merged["content_hash"] = sha256_hex(content)
        if merged.get("document_id") is not None and merged.get("version") is not None:
            merged["id"] = f"{merged.get('document_id')}:{merged.get('version')}"
    for required in spec.required:
        if required not in merged or merged.get(required) is None:
            raise SyncValidationError(
                f"域 {domain} 缺少必填字段：{required}",
                code="SYNC_INVALID_ENTITY",
            )
    return merged


def payload_digest(domain: str, payload: dict[str, Any]) -> str:
    spec = DOMAIN_SPECS[domain]
    selected = {k: payload.get(k) for k in spec.digest_fields if k in payload}
    return sha256_hex(canonical_json(selected))


def entity_revision(domain: str, payload: dict[str, Any]) -> str:
    if domain in ("documents", "document_versions"):
        return f"v{int(payload.get('version') or 0)}"
    if payload.get("updated_at"):
        return str(payload.get("updated_at"))
    if payload.get("created_at"):
        return str(payload.get("created_at"))
    return payload_digest(domain, payload)[:16]


def entry_from_payload(
    domain: str,
    payload: Optional[dict[str, Any]],
    *,
    deleted_at: Optional[str] = None,
    base_payload: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if payload is None:
        marker = f"deleted:{deleted_at or ''}"
        return {
            "exists": False,
            "payload": None,
            "digest": marker if deleted_at else None,
            "revision": marker if deleted_at else None,
            "deleted_at": deleted_at,
        }
    normalized = normalize_payload(domain, payload, base_payload=base_payload)
    return {
        "exists": True,
        "payload": normalized,
        "digest": payload_digest(domain, normalized),
        "revision": entity_revision(domain, normalized),
        "deleted_at": None,
    }


def base_marker_from_entry(entry: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if entry is None:
        return None
    if not entry.get("exists"):
        return {
            "__deleted__": True,
            "deleted_at": entry.get("deleted_at"),
            "revision": entry.get("revision"),
            "digest": entry.get("digest"),
        }
    return {
        "__payload__": entry.get("payload"),
        "revision": entry.get("revision"),
        "digest": entry.get("digest"),
    }


def entry_from_base_marker(marker: Any) -> Optional[dict[str, Any]]:
    if marker is None:
        return None
    if isinstance(marker, str):
        try:
            marker = json.loads(marker) if marker else None
        except Exception:  # noqa: BLE001
            marker = None
    if not isinstance(marker, dict):
        return None
    if marker.get("__deleted__"):
        return {
            "exists": False,
            "payload": None,
            "digest": marker.get("digest"),
            "revision": marker.get("revision"),
            "deleted_at": marker.get("deleted_at"),
        }
    payload = marker.get("__payload__")
    if not isinstance(payload, dict):
        return None
    return {
        "exists": True,
        "payload": payload,
        "digest": marker.get("digest"),
        "revision": marker.get("revision"),
        "deleted_at": None,
    }


def matches_snapshot(domain, entity_id, block, expected):
    """Compare a conflict side with a fresh snapshot inside the write transaction."""
    current = next((e for e in block["entities"] if entity_id_for(domain, e) == entity_id), None)
    return _same_state(entry_from_payload(domain, current), expected)


def _same_state(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if bool(a.get("exists")) != bool(b.get("exists")):
        return False
    if not a.get("exists"):
        return True
    return a.get("digest") == b.get("digest")


def _matches_base(entry: dict[str, Any], base: Optional[dict[str, Any]]) -> bool:
    if base is None:
        return False
    if bool(entry.get("exists")) != bool(base.get("exists")):
        return False
    if not entry.get("exists"):
        return True
    return entry.get("digest") == base.get("digest")


def merge_entity(
    domain: str,
    base: Optional[dict[str, Any]],
    local: dict[str, Any],
    remote: dict[str, Any],
) -> dict[str, Any]:
    """三方合并单个实体。

    返回:
      {"status": "same"|"local_wins"|"remote_wins"|"conflict",
       "payload": dict|None, "base": entry|None, "kind": str|None}
    其中 local 为当前侧（服务端/桌面各自视角），remote 为对端。
    """
    local_deleted = not local.get("exists")
    remote_deleted = not remote.get("exists")
    if _same_state(local, remote):
        if local_deleted:
            # 两侧都删除：删除状态收敛，基准记录删除
            base_entry = local if local.get("deleted_at") else remote
            return {
                "status": "same",
                "payload": None,
                "base": base_entry,
                "kind": "delete",
            }
        return {
            "status": "same",
            "payload": local.get("payload"),
            "base": local,
            "kind": None,
        }

    if base is None:
        # 首次无共同基准：任一端缺失/空直接采用另一端；两侧都有且不同保留冲突
        if local_deleted and remote_deleted:
            return {
                "status": "same",
                "payload": None,
                "base": local,
                "kind": "delete",
            }
        if local_deleted and remote.get("exists"):
            if local.get("deleted_at"):
                return {
                    "status": "conflict",
                    "payload": remote.get("payload"),
                    "base": None,
                    "kind": "delete_edit",
                }
            return {
                "status": "remote_wins",
                "payload": remote.get("payload"),
                "base": remote,
                "kind": "remote_only",
            }
        if remote_deleted and local.get("exists"):
            if remote.get("deleted_at"):
                return {
                    "status": "conflict",
                    "payload": local.get("payload"),
                    "base": None,
                    "kind": "delete_edit",
                }
            return {
                "status": "local_wins",
                "payload": local.get("payload"),
                "base": local,
                "kind": "local_only",
            }
        return {
            "status": "conflict",
            "payload": local.get("payload"),
            "base": None,
            "kind": "first_no_base",
        }

    # 有共同基准：仅一侧变化则快进，双方不同（含删改并发）则冲突
    if _matches_base(local, base):
        if not remote.get("exists"):
            return {
                "status": "remote_wins",
                "payload": None,
                "base": remote,
                "kind": "delete",
            }
        return {
            "status": "remote_wins",
            "payload": remote.get("payload"),
            "base": remote,
            "kind": None,
        }
    if _matches_base(remote, base):
        if not local.get("exists"):
            return {
                "status": "local_wins",
                "payload": None,
                "base": local,
                "kind": "delete",
            }
        return {
            "status": "local_wins",
            "payload": local.get("payload"),
            "base": local,
            "kind": None,
        }
    # 双方都发生变化且内容不同
    kind = "delete_edit" if (local_deleted or remote_deleted) else (
        "content" if domain == "documents" else "fields"
    )
    return {
        "status": "conflict",
        "payload": local.get("payload"),
        "base": base,
        "kind": kind,
    }


def resolve_conflict_payload(
    domain: str,
    *,
    local: dict[str, Any],
    remote: dict[str, Any],
    base: Optional[dict[str, Any]],
    choice: str,
    merged_payload: Optional[dict[str, Any]] = None,
    now: str,
) -> dict[str, Any]:
    """显式处理冲突：返回 {"action":"write"|"delete", "payload":...}。"""
    if choice not in ("local", "remote", "merged"):
        raise SyncValidationError("choice 仅支持 local / remote / merged")
    if choice == "merged":
        if merged_payload is None:
            raise SyncValidationError("merged 需要提供 payload")
        chosen = {
            "exists": True,
            "payload": merged_payload,
        }
        is_merged = True
    elif choice == "local":
        chosen = local
        is_merged = False
    else:
        chosen = remote
        is_merged = False

    if not chosen.get("exists"):
        return {"action": "delete", "payload": None}
    base_payload = (base or {}).get("payload") if base and base.get("exists") else None
    payload = normalize_payload(domain, chosen.get("payload") or {}, base_payload=base_payload)
    payload["updated_at"] = now
    if domain == "documents":
        versions = [0]
        for side in (local, remote, base or {}):
            if side and side.get("exists"):
                try:
                    versions.append(int((side.get("payload") or {}).get("version") or 0))
                except (TypeError, ValueError):
                    continue
        new_version = max(versions) + 1
        payload["version"] = new_version
        payload["content_hash"] = sha256_hex(str(payload.get("content") or ""))
        local_content = str(((local.get("payload") or {}) if local.get("exists") else {}).get("content") or "")
        remote_content = str(((remote.get("payload") or {}) if remote.get("exists") else {}).get("content") or "")
        if is_merged or str(payload.get("content") or "") not in (local_content, remote_content):
            payload.pop("sections", None)
        elif isinstance(payload.get("sections"), list):
            payload["sections"] = [
                {**sec, "version": new_version}
                for sec in payload["sections"]
                if isinstance(sec, dict)
            ]
    return {"action": "write", "payload": payload}


# ---------------- 自然键收敛与作答去重 ----------------

def _latest_pick(items: list[dict[str, Any]]) -> dict[str, Any]:
    """确定性选取：优先较新的 updated_at/created_at，其次 canonical 最大。"""
    def key(item: dict[str, Any]) -> tuple[str, str]:
        stamp = str(item.get("updated_at") or item.get("created_at") or "")
        return stamp, canonical_json(item)
    return max(items, key=key)


def dedup_attempts(
    domain: str, attempts: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """作答按主键去重（同一 attempt_id 只保留一份，重复同步不双计）。"""
    if domain not in DOMAIN_SPECS:
        raise SyncValidationError(f"未知域：{domain}", code="SYNC_DOMAIN_NOT_ALLOWED")
    grouped: dict[str, list[dict[str, Any]]] = {}
    for raw in attempts:
        payload = normalize_payload(domain, raw)
        grouped.setdefault(str(payload["id"]), []).append(payload)
    out = [_latest_pick(items) for _, items in sorted(grouped.items())]
    return out


def converge_conversations(
    conversations: Iterable[dict[str, Any]],
    messages: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """会话按自然唯一键归并，重映射消息外键并按消息 ID 去重。"""
    convs: dict[str, dict[str, Any]] = {}
    for raw in conversations:
        payload = normalize_payload("conversations", raw)
        cid = str(payload["id"])
        if cid in convs:
            convs[cid] = _latest_pick([convs[cid], payload])
        else:
            convs[cid] = payload
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for conv in convs.values():
        keys: list[tuple[str, ...]] = []
        if conv.get("annotation_id"):
            keys.append(("annotation", str(conv["annotation_id"])))
        if conv.get("kind") == "assistant":
            keys.append(
                (
                    "assistant",
                    str(conv.get("context_type") or ""),
                    str(conv.get("context_id") or ""),
                )
            )
        if not keys:
            keys.append(("id", str(conv["id"])))
        for key in keys:
            groups.setdefault(key, []).append(conv)

    id_map: dict[str, str] = {}
    for key, members in groups.items():
        if len(members) <= 1:
            continue
        survivor = min(
            members,
            key=lambda c: (str(c.get("created_at") or ""), str(c.get("id") or "")),
        )
        survivor_id = str(survivor["id"])
        for member in members:
            mid = str(member["id"])
            id_map[mid] = survivor_id

    merged_convs: dict[str, dict[str, Any]] = {}
    for cid, conv in convs.items():
        target_id = id_map.get(cid, cid)
        if target_id not in merged_convs:
            merged_convs[target_id] = dict(conv)
            merged_convs[target_id]["id"] = target_id
        else:
            existing = merged_convs[target_id]
            if str(conv.get("created_at") or "") and (
                not existing.get("created_at")
                or str(conv["created_at"]) < str(existing["created_at"])
            ):
                existing["created_at"] = conv["created_at"]
            for field in ("annotation_id", "context_type", "context_id"):
                if not existing.get(field) and conv.get(field):
                    existing[field] = conv[field]

    merged_messages: dict[str, dict[str, Any]] = {}
    for raw in messages:
        payload = normalize_payload("messages", raw)
        payload["conversation_id"] = id_map.get(
            str(payload["conversation_id"]), str(payload["conversation_id"])
        )
        mid = str(payload["id"])
        if mid in merged_messages:
            merged_messages[mid] = _latest_pick([merged_messages[mid], payload])
        else:
            merged_messages[mid] = payload

    return {
        "conversations": [merged_convs[k] for k in sorted(merged_convs)],
        "messages": [merged_messages[k] for k in sorted(merged_messages)],
        "id_map": id_map,
    }


def converge_bank_questions(questions: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """题目按主键去重；同库 seq 冲突保留各自主键并确定性重排 seq。"""
    by_id: dict[str, list[dict[str, Any]]] = {}
    for raw in questions:
        payload = normalize_payload("bank_questions", raw)
        by_id.setdefault(str(payload["id"]), []).append(payload)
    chosen = {qid: _latest_pick(items) for qid, items in by_id.items()}
    by_bank: dict[str, list[dict[str, Any]]] = {}
    for q in chosen.values():
        by_bank.setdefault(str(q.get("bank_id") or ""), []).append(q)
    out: list[dict[str, Any]] = []
    for bank_id in sorted(by_bank):
        items = by_bank[bank_id]
        items.sort(key=lambda q: (int(q.get("seq") or 0), str(q.get("id") or "")))
        for idx, item in enumerate(items, start=1):
            item = dict(item)
            item["seq"] = idx
            out.append(item)
    return out


def _parse_sources(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, str):
        try:
            value = json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            value = []
    else:
        value = raw
    out: list[dict[str, str]] = []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                st = str(item.get("source_type") or "")
                sid = str(item.get("source_id") or "")
                if st or sid:
                    out.append({"source_type": st, "source_id": sid})
    return out


def converge_learner_misconceptions(
    items: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按误区自然键合并，保留不同来源的证据。"""
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for raw in items:
        payload = normalize_payload("learner_misconceptions", raw)
        key = (
            str(payload.get("scope") or ""),
            str(payload.get("topic") or ""),
            str(payload.get("tag") or ""),
        )
        groups.setdefault(key, []).append(payload)
    out: list[dict[str, Any]] = []
    for key in sorted(groups):
        members = groups[key]
        survivor = _latest_pick(members)
        merged = dict(survivor)
        evidence: dict[tuple[str, str], dict[str, str]] = {}
        evidence_texts: list[str] = []
        for item in members:
            st = str(item.get("source_type") or "")
            sid = str(item.get("source_id") or "")
            if st or sid:
                evidence[(st, sid)] = {"source_type": st, "source_id": sid}
            for src in _parse_sources(item.get("evidence_sources")):
                evidence[(src["source_type"], src["source_id"])] = src
            ev = str(item.get("evidence") or "").strip()
            if ev and ev not in evidence_texts:
                evidence_texts.append(ev)
        merged["evidence_sources"] = json.dumps(
            [evidence[k] for k in sorted(evidence)], ensure_ascii=False
        )
        if evidence_texts:
            merged["evidence"] = "\n".join(sorted({line for ev in evidence_texts for line in ev.splitlines()}))
        statuses = {str(item.get("status") or "active") for item in members}
        merged["status"] = "active" if "active" in statuses else survivor.get("status")
        if merged["status"] == "active":
            merged["resolved_at"] = None
        else:
            resolved_values = [
                str(item.get("resolved_at"))
                for item in members
                if item.get("resolved_at")
            ]
            merged["resolved_at"] = max(resolved_values) if resolved_values else survivor.get("resolved_at")
        if not merged.get("source_type") and not merged.get("source_id") and evidence:
            first = evidence[sorted(evidence)[0]]
            merged["source_type"] = first["source_type"]
            merged["source_id"] = first["source_id"]
        out.append(merged)
    return out


def converge_domain(domain: str, entities: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按域规则执行去重/自然键收敛，结果与输入顺序无关。"""
    items = list(entities)
    if domain in ("bank_attempts", "exercise_attempts"):
        return dedup_attempts(domain, items)
    if domain == "bank_questions":
        return converge_bank_questions(items)
    if domain == "learner_misconceptions":
        return converge_learner_misconceptions(items)
    if domain == "conversations":
        return converge_conversations(items)["conversations"]
    # 通用按主键去重
    grouped: dict[str, list[dict[str, Any]]] = {}
    for raw in items:
        payload = normalize_payload(domain, raw)
        eid = entity_id_for(domain, payload)
        grouped.setdefault(eid, []).append(payload)
    return [_latest_pick(grouped[k]) for k in sorted(grouped)]


def validate_sync_frame_common(msg: dict[str, Any]) -> tuple[bool, str, str]:
    """同步帧公共字段校验；返回 (ok, code, message)。"""
    if msg.get("type") != "sync_request":
        return False, "SYNC_UNSUPPORTED_FRAME", "仅支持 sync_request 帧"
    req_id = str(msg.get("request_id") or "").strip()
    if not req_id:
        return False, "SYNC_REQUEST_ID_REQUIRED", "缺少 request_id"
    if len(req_id) > 128:
        return False, "SYNC_REQUEST_ID_TOO_LONG", "request_id 长度不得超过 128"
    if not str(msg.get("device_id") or "").strip():
        return False, "SYNC_DEVICE_REQUIRED", "缺少 device_id"
    try:
        gen = int(msg.get("device_gen"))
    except (TypeError, ValueError):
        return False, "DEVICE_GENERATION_MISMATCH", "缺少有效 device_gen"
    if gen <= 0:
        return False, "DEVICE_GENERATION_MISMATCH", "无效 device_gen"
    if msg.get("sync_protocol") != SYNC_PROTOCOL_V1:
        return False, "SYNC_PROTOCOL_NOT_NEGOTIATED", "未协商同步协议 lf-sync/1"
    return True, "", ""


def normalize_sync_snapshot(
    raw_snapshot: Any, domains: Iterable[str]
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """校验同步快照：拒绝非白名单域、禁止字段、非法实体；返回规范化快照。"""
    if not isinstance(raw_snapshot, dict):
        raise SyncValidationError("snapshot 必须是对象")
    allowed = set(domains)
    for domain in raw_snapshot.keys():
        if domain not in allowed or domain not in DOMAIN_SPECS:
            raise SyncValidationError(
                f"不允许同步的域：{domain}", code="SYNC_DOMAIN_NOT_ALLOWED"
            )
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for domain in domains:
        block = raw_snapshot.get(domain) or {}
        if not isinstance(block, dict):
            raise SyncValidationError(f"{domain} 快照必须是对象")
        entities_raw = block.get("entities") or []
        tombstones_raw = block.get("tombstones") or []
        if not isinstance(entities_raw, list) or not isinstance(tombstones_raw, list):
            raise SyncValidationError(f"{domain} 的 entities/tombstones 必须是数组")
        entities: list[dict[str, Any]] = []
        for item in entities_raw:
            entities.append(normalize_payload(domain, item))
        tombstones: list[dict[str, Any]] = []
        for item in tombstones_raw:
            if not isinstance(item, dict) or not str(item.get("entity_id") or "").strip():
                raise SyncValidationError("墓碑项缺少 entity_id")
            tombstones.append(
                {
                    "entity_id": str(item.get("entity_id")),
                    "deleted_at": str(item.get("deleted_at") or ""),
                }
            )
        out[domain] = {"entities": entities, "tombstones": tombstones}
    return out


def validate_domains(raw_domains: Any) -> list[str]:
    if raw_domains is None:
        return list(ALL_DOMAINS)
    if not isinstance(raw_domains, list) or not raw_domains:
        raise SyncValidationError("domains 必须是非空数组")
    out: list[str] = []
    for domain in raw_domains:
        name = str(domain)
        if name not in DOMAIN_SPECS:
            raise SyncValidationError(
                f"不允许同步的域：{name}", code="SYNC_DOMAIN_NOT_ALLOWED"
            )
        if name not in out:
            out.append(name)
    return out


__all__ = [
    "ALL_DOMAINS",
    "DOMAIN_SPECS",
    "FORBIDDEN_FIELDS",
    "PRIORITY_DOMAINS",
    "SECTION_FIELDS",
    "SYNC_DOMAINS",
    "SyncValidationError",
    "base_marker_from_entry",
    "canonical_json",
    "converge_bank_questions",
    "converge_conversations",
    "converge_domain",
    "converge_learner_misconceptions",
    "dedup_attempts",
    "entity_id_for",
    "entity_revision",
    "entry_from_base_marker",
    "entry_from_payload",
    "merge_entity",
    "normalize_payload",
    "normalize_sync_snapshot",
    "payload_digest",
    "resolve_conflict_payload",
    "sha256_hex",
    "validate_domains",
    "validate_sync_frame_common",
]
