"""云端新系统备份、隔离目录恢复与校验（§6.2 / §6.4）。

备份内容：
- 管理库 admin.db 的一致快照（账号映射、权限/禁用状态、配对设备等）；
- 每个账号 ``data/users/<id>/learnflow.db`` 的一致快照；
- 每个账号受管 ``files/`` 目录；
- 备份时点的可靠删除清单快照。

恢复仅允许写入全新隔离目录，先写 staging 并完成租户、正文摘要、设置与用量校验，
最后原子改名；同时重放备份之后（以及备份内）的可靠删除清单，防止已注销用户复活。
本模块不导入旧版 ``relay.db``，不读取/解密模型密钥明文。
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import uuid
from typing import Any, Iterable, Optional

from server.config import settings
from server.tenant_db import CURRENT_SCHEMA_VERSION

BACKUP_FORMAT = "learnflow-server-backup-v1"
DELETION_MANIFEST_FORMAT = "learnflow-deletion-manifest-v1"
MANIFEST_NAME = "manifest.json"
ADMIN_DB_NAME = "admin.db"
DELETION_MANIFEST_NAME = "deletion_manifest.json"


class BackupError(RuntimeError):
    """备份/恢复/校验失败。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_tenant_component(user_id: str) -> str:
    raw = str(user_id or "")
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in ("-", "_"))
    if not safe or safe != raw:
        raise BackupError(f"非法租户标识：{user_id!r}")
    return safe


def _safe_relative_posix(raw: str) -> str:
    value = str(raw or "")
    if not value or "\\" in value or ":" in value or "\x00" in value:
        raise BackupError(f"非法受管文件路径：{raw!r}")
    pure = PurePosixPath(value)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")):
        raise BackupError(f"非法受管文件路径：{raw!r}")
    return value


def _resolve_under(root: Path, rel_path: str) -> Path:
    rel = _safe_relative_posix(rel_path)
    root_resolved = root.resolve()
    target = (root_resolved / Path(*PurePosixPath(rel).parts)).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise BackupError(f"受管文件路径越界：{rel_path!r}") from exc
    return target


def snapshot_sqlite_file(src_path: Path, dst_path: Path) -> None:
    """用 SQLite 在线备份 API 生成一致快照，并校验目标完整性。"""
    src_path = Path(src_path)
    dst_path = Path(dst_path)
    if not src_path.is_file():
        raise BackupError(f"数据库文件不存在：{src_path}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        stale = Path(str(dst_path) + suffix)
        try:
            stale.unlink(missing_ok=True)
        except OSError as exc:
            raise BackupError(f"无法清理快照临时文件：{stale}: {exc}") from exc
    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        try:
            src_uri = src_path.resolve().as_uri() + "?mode=ro"
            src_conn = sqlite3.connect(src_uri, uri=True, timeout=30.0)
        except sqlite3.Error:
            src_conn = sqlite3.connect(str(src_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(dst_path), timeout=30.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        row = dst_conn.execute("PRAGMA integrity_check").fetchone()
        check = str(row[0]).lower() if row else ""
        if check != "ok":
            raise BackupError(f"数据库快照完整性校验失败：{check or 'unknown'}")
    except BackupError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BackupError(f"数据库快照失败：{src_path}: {exc}") from exc
    finally:
        for conn in (dst_conn, src_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass


def _copy_managed_files(src_files: Path, dst_files: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    if not src_files.exists():
        return hashes
    if not src_files.is_dir():
        raise BackupError(f"受管文件路径不是目录：{src_files}")
    dst_files.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src_files, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames if not (current / d).is_symlink()
        ]
        rel_dir = current.relative_to(src_files)
        for name in sorted(filenames):
            src = current / name
            if src.is_symlink() or not src.is_file():
                continue
            rel = (rel_dir / name).as_posix()
            _safe_relative_posix(rel)
            dst = dst_files / Path(*PurePosixPath(rel).parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copyfile(src, dst)
            except OSError as exc:
                raise BackupError(f"复制受管文件失败：{rel}: {exc}") from exc
            hashes[rel] = sha256_file(dst)
    return hashes


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    try:
        return sqlite3.connect(
            db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0
        )
    except sqlite3.Error:
        return sqlite3.connect(str(db_path), timeout=30.0)


def _read_table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }


def _read_schema_meta(conn: sqlite3.Connection) -> dict[str, str]:
    tables = _read_table_names(conn)
    if "schema_meta" not in tables:
        return {}
    return {
        str(row[0]): str(row[1])
        for row in conn.execute("SELECT key, value FROM schema_meta").fetchall()
    }


def _validate_tenant_dir(
    tenant_dir: Path,
    user_id: str,
    *,
    expected_files: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """校验租户库版本、workspace 映射、正文摘要、设置与用量。"""
    db_path = tenant_dir / "learnflow.db"
    files_root = tenant_dir / "files"
    if not db_path.is_file():
        raise BackupError(f"租户库不存在：{user_id}")
    conn = _connect_ro(db_path)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        check = str(row[0]).lower() if row else ""
        if check != "ok":
            raise BackupError(f"租户库完整性校验失败（{user_id}）：{check or 'unknown'}")
        meta = _read_schema_meta(conn)
        raw_version = str(meta.get("schema_version") or "").strip()
        try:
            version = int(raw_version)
        except ValueError as exc:
            raise BackupError(f"租户库 schema_version 非法（{user_id}）：{raw_version!r}") from exc
        if version > CURRENT_SCHEMA_VERSION:
            raise BackupError(
                f"租户库 schema_version={version} 高于当前支持版本 "
                f"{CURRENT_SCHEMA_VERSION}，已拒绝（{user_id}）"
            )
        if version < CURRENT_SCHEMA_VERSION:
            raise BackupError(
                f"租户库 schema_version={version} 低于当前支持版本 "
                f"{CURRENT_SCHEMA_VERSION}，请先升级后再备份/恢复（{user_id}）"
            )
        if str(meta.get("workspace_id") or "") != str(user_id):
            raise BackupError(
                f"租户库 workspace_id 映射不匹配（期望 {user_id}，实际 {meta.get('workspace_id')!r}）"
            )

        # 受管文件摘要（含 manifest 全量文件校验）
        actual_file_hashes: dict[str, str] = {}
        if files_root.exists():
            if not files_root.is_dir():
                raise BackupError(f"受管文件路径不是目录：{user_id}")
            for dirpath, dirnames, filenames in os.walk(files_root, followlinks=False):
                current = Path(dirpath)
                dirnames[:] = [d for d in dirnames if not (current / d).is_symlink()]
                rel_dir = current.relative_to(files_root)
                for name in sorted(filenames):
                    src = current / name
                    if src.is_symlink() or not src.is_file():
                        continue
                    rel = (rel_dir / name).as_posix()
                    _safe_relative_posix(rel)
                    actual_file_hashes[rel] = sha256_file(src)
        if expected_files is not None:
            for rel, expected_hash in expected_files.items():
                safe_rel = _safe_relative_posix(rel)
                actual_hash = actual_file_hashes.get(safe_rel)
                if actual_hash is None:
                    raise BackupError(f"备份受管文件缺失（{user_id}）：{safe_rel}")
                if actual_hash != str(expected_hash):
                    raise BackupError(f"备份受管文件摘要不匹配（{user_id}）：{safe_rel}")
            extra = sorted(set(actual_file_hashes) - set(expected_files))
            if extra:
                raise BackupError(f"备份包含未登记受管文件（{user_id}）：{extra[0]}")

        # 正文摘要：document_versions 每个版本文件必须存在且 sha256 与 content_hash 一致
        tables = _read_table_names(conn)
        version_rows: list[sqlite3.Row] = []
        if "document_versions" in tables:
            conn.row_factory = sqlite3.Row
            version_rows = conn.execute(
                "SELECT document_id, version, file_path, content_hash FROM document_versions"
            ).fetchall()
        body_files_checked = 0
        for vrow in version_rows:
            rel = _safe_relative_posix(str(vrow["file_path"] or ""))
            target = _resolve_under(files_root, rel)
            if not target.is_file():
                raise BackupError(
                    f"正文版本文件缺失（{user_id}）：{vrow['document_id']} v{vrow['version']} {rel}"
                )
            actual = sha256_file(target)
            expected = str(vrow["content_hash"] or "")
            matched = bool(expected) and actual == expected
            if not matched and expected:
                # Windows 文本写入可能把 LF 转成 CRLF；正文摘要按库内文本换行归一校验
                try:
                    raw = target.read_bytes()
                    if b"\r\n" in raw:
                        import hashlib

                        matched = (
                            hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
                            == expected
                        )
                except OSError:
                    matched = False
            if not matched:
                raise BackupError(
                    f"正文摘要不匹配（{user_id}）：{vrow['document_id']} v{vrow['version']} {rel}"
                )
            body_files_checked += 1
        if "documents" in tables:
            for drow in conn.execute("SELECT id, file_path FROM documents").fetchall():
                rel_raw = str(drow[1] or "")
                if not rel_raw:
                    continue
                rel = _safe_relative_posix(rel_raw)
                target = _resolve_under(files_root, rel)
                if not target.is_file():
                    raise BackupError(f"当前正文文件缺失（{user_id}）：{drow[0]} {rel}")

        # 设置：非敏感设置与密文元数据完整性（不读取/解密密钥明文）
        settings_count = 0
        if "tenant_settings" in tables:
            for key, value in conn.execute(
                "SELECT key, value FROM tenant_settings"
            ).fetchall():
                settings_count += 1
                if str(key) in ("preferences", "llm_meta") and str(value or "").strip():
                    try:
                        json.loads(str(value))
                    except Exception as exc:  # noqa: BLE001
                        raise BackupError(
                            f"租户设置 JSON 损坏（{user_id}）：{key}"
                        ) from exc
        secrets_count = 0
        if "tenant_secrets" in tables:
            for key, ciphertext, key_version in conn.execute(
                "SELECT key, ciphertext, key_version FROM tenant_secrets"
            ).fetchall():
                secrets_count += 1
                if not str(key or "").strip() or not str(ciphertext or "").strip():
                    raise BackupError(f"租户密钥记录不完整（{user_id}）")
                if not str(key_version or "").strip():
                    raise BackupError(f"租户密钥版本缺失（{user_id}）")

        # 用量：model_attempts 数值字段合法性 + 汇总（不含敏感内容）
        usage_attempts = 0
        usage_tokens = 0
        if "model_attempts" in tables:
            for prow, crow, trow in conn.execute(
                "SELECT prompt_tokens, completion_tokens, total_tokens FROM model_attempts"
            ).fetchall():
                values = [int(prow or 0), int(crow or 0), int(trow or 0)]
                if any(v < 0 for v in values):
                    raise BackupError(f"模型用量记录出现负数（{user_id}）")
                usage_attempts += 1
                usage_tokens += values[2]
        if "ai_usage" in tables:
            for row in conn.execute(
                "SELECT calls, prompt_tokens, completion_tokens FROM ai_usage"
            ).fetchall():
                if any(int(v or 0) < 0 for v in row):
                    raise BackupError(f"AI 用量记录出现负数（{user_id}）")

        return {
            "schema_version": str(version),
            "workspace_id": str(user_id),
            "body_versions_checked": body_files_checked,
            "managed_files": len(actual_file_hashes),
            "settings_count": settings_count,
            "secrets_count": secrets_count,
            "usage_attempts": usage_attempts,
            "usage_tokens": usage_tokens,
        }
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _read_admin_snapshot_info(admin_db_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not admin_db_path.is_file():
        raise BackupError(f"管理库不存在：{admin_db_path}")
    conn = _connect_ro(admin_db_path)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        check = str(row[0]).lower() if row else ""
        if check != "ok":
            raise BackupError(f"管理库完整性校验失败：{check or 'unknown'}")
        tables = _read_table_names(conn)
        if "api_users" not in tables:
            raise BackupError("管理库缺少 api_users 表")
        conn.row_factory = sqlite3.Row
        users = [
            {
                "id": str(r["id"]),
                "name": str(r["name"] or ""),
                "enabled": bool(r["enabled"]),
                "deleting": bool(r["deleting"]),
                "session_gen": int(r["session_gen"] or 1),
            }
            for r in conn.execute(
                "SELECT id, name, enabled, deleting, session_gen FROM api_users "
                "ORDER BY id ASC"
            ).fetchall()
        ]
        deletions: list[dict[str, Any]] = []
        if "deletion_manifest" in tables:
            deletions = [
                {
                    "user_id": str(r["user_id"]),
                    "user_name": str(r["user_name"] or ""),
                    "deleted_at": str(r["deleted_at"] or ""),
                }
                for r in conn.execute(
                    "SELECT user_id, user_name, deleted_at FROM deletion_manifest "
                    "ORDER BY deleted_at ASC, user_id ASC"
                ).fetchall()
            ]
        return users, deletions
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _merge_deletion_entries(
    *groups: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for group in groups:
        for raw in group or []:
            if not isinstance(raw, dict):
                continue
            uid = str(raw.get("user_id") or "").strip()
            if not uid:
                continue
            entry = {
                "user_id": uid,
                "user_name": str(raw.get("user_name") or ""),
                "deleted_at": str(raw.get("deleted_at") or ""),
            }
            existing = merged.get(uid)
            if existing is None:
                merged[uid] = entry
            else:
                if entry["deleted_at"] >= existing["deleted_at"]:
                    if entry["user_name"] or not existing["user_name"]:
                        existing["user_name"] = entry["user_name"] or existing["user_name"]
                    existing["deleted_at"] = entry["deleted_at"] or existing["deleted_at"]
    return [merged[k] for k in sorted(merged, key=lambda k: (merged[k]["deleted_at"], k))]


def _read_deletion_manifest_file(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise BackupError(f"删除清单文件损坏：{path}: {exc}") from exc
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise BackupError(f"删除清单格式非法：{path}")
    if any(not isinstance(e, dict) or not str(e.get("user_id") or "").strip() for e in entries):
        raise BackupError(f"删除清单含无效账号记录：{path}")
    return entries


def _read_live_deletion_entries(live_data_dir: Path) -> list[dict[str, Any]]:
    groups: list[Iterable[dict[str, Any]]] = []
    admin_path = live_data_dir / ADMIN_DB_NAME
    if admin_path.is_file():
        try:
            _, entries = _read_admin_snapshot_info(admin_path)
            groups.append(entries)
        except BackupError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BackupError(f"读取当前管理库删除清单失败：{exc}") from exc
    manifest_file = live_data_dir / DELETION_MANIFEST_NAME
    if manifest_file.is_file():
        groups.append(_read_deletion_manifest_file(manifest_file))
    return _merge_deletion_entries(*groups)


def create_backup(
    out_dir: Path | str,
    *,
    data_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """备份管理库、全部租户 learnflow.db 一致快照与受管文件到新目录。"""
    live_dir = Path(data_dir or settings.data_dir).resolve()
    target = Path(out_dir).resolve()
    if target.exists():
        raise BackupError(f"备份目标目录已存在（不会覆盖已有备份）：{target}")
    if target == live_dir:
        raise BackupError("备份目标不能是当前数据目录")
    users_root_live = (live_dir / "users").resolve()
    try:
        target.relative_to(users_root_live)
        raise BackupError("备份目标不能位于租户数据目录内")
    except ValueError:
        pass
    admin_live = live_dir / ADMIN_DB_NAME
    if not admin_live.is_file():
        raise BackupError(f"管理库不存在：{admin_live}")

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f"{target.name}.partial-{uuid.uuid4().hex[:8]}")
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        # 1) 管理库一致快照
        admin_snapshot = staging / ADMIN_DB_NAME
        snapshot_sqlite_file(admin_live, admin_snapshot)
        users, admin_deletions = _read_admin_snapshot_info(admin_snapshot)
        live_deletions = _read_live_deletion_entries(live_dir)
        backup_deletions = _merge_deletion_entries(admin_deletions, live_deletions)
        (staging / DELETION_MANIFEST_NAME).write_text(
            json.dumps(
                {"format": DELETION_MANIFEST_FORMAT, "entries": backup_deletions},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        tenants_manifest: dict[str, dict[str, Any]] = {}
        users_manifest: list[dict[str, Any]] = []
        for user in users:
            uid = _safe_tenant_component(user["id"])
            tenant_src = users_root_live / uid
            db_src = tenant_src / "learnflow.db"
            has_tenant = db_src.is_file()
            entry = dict(user)
            entry["has_tenant"] = has_tenant
            users_manifest.append(entry)
            if not has_tenant:
                continue
            tenant_stage = staging / "users" / uid
            tenant_stage.mkdir(parents=True, exist_ok=True)
            db_stage = tenant_stage / "learnflow.db"
            snapshot_sqlite_file(db_src, db_stage)
            file_hashes = _copy_managed_files(
                tenant_src / "files", tenant_stage / "files"
            )
            stats = _validate_tenant_dir(
                tenant_stage, uid, expected_files=file_hashes
            )
            tenants_manifest[uid] = {
                "db": f"users/{uid}/learnflow.db",
                "db_sha256": sha256_file(db_stage),
                "schema_version": stats["schema_version"],
                "files": file_hashes,
                "stats": stats,
            }

        manifest = {
            "format": BACKUP_FORMAT,
            "format_version": 1,
            "created_at": now_iso(),
            "current_schema_version": CURRENT_SCHEMA_VERSION,
            "admin_db": {
                "file": ADMIN_DB_NAME,
                "sha256": sha256_file(admin_snapshot),
            },
            "deletion_manifest": backup_deletions,
            "users": users_manifest,
            "tenants": tenants_manifest,
        }
        (staging / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        staging.replace(target)
        return manifest
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(f"备份失败（未生成有效备份）：{exc}") from exc


def _load_and_verify_backup_manifest(backup_dir: Path) -> dict[str, Any]:
    manifest_path = backup_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise BackupError(f"备份清单不存在：{manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise BackupError(f"备份清单损坏：{exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT:
        raise BackupError("备份格式不受支持或版本不匹配")
    admin_info = manifest.get("admin_db") or {}
    admin_rel = str(admin_info.get("file") or ADMIN_DB_NAME)
    admin_path = _resolve_under(backup_dir, admin_rel)
    if not admin_path.is_file():
        raise BackupError("备份缺少管理库快照")
    if sha256_file(admin_path) != str(admin_info.get("sha256") or ""):
        raise BackupError("备份管理库快照摘要不匹配")
    # 校验管理库可读及用户映射
    _read_admin_snapshot_info(admin_path)
    tenants = manifest.get("tenants") or {}
    if not isinstance(tenants, dict):
        raise BackupError("备份租户清单格式非法")
    for raw_uid, info in tenants.items():
        uid = _safe_tenant_component(str(raw_uid))
        if not isinstance(info, dict):
            raise BackupError(f"备份租户记录格式非法：{uid}")
        db_rel = str(info.get("db") or f"users/{uid}/learnflow.db")
        db_path = _resolve_under(backup_dir, db_rel)
        if not db_path.is_file():
            raise BackupError(f"备份缺少租户库快照：{uid}")
        if sha256_file(db_path) != str(info.get("db_sha256") or ""):
            raise BackupError(f"备份租户库摘要不匹配：{uid}")
        files = info.get("files") or {}
        if not isinstance(files, dict):
            raise BackupError(f"备份租户文件清单格式非法：{uid}")
        for rel, expected_hash in files.items():
            safe_rel = _safe_relative_posix(str(rel))
            file_path = _resolve_under(backup_dir / "users" / uid / "files", safe_rel)
            if not file_path.is_file():
                raise BackupError(f"备份缺少受管文件（{uid}）：{safe_rel}")
            if sha256_file(file_path) != str(expected_hash):
                raise BackupError(f"备份受管文件摘要不匹配（{uid}）：{safe_rel}")
    return manifest


def _write_deletion_manifest_file(root: Path, entries: list[dict[str, Any]]) -> None:
    path = root / DELETION_MANIFEST_NAME
    payload = {"format": DELETION_MANIFEST_FORMAT, "entries": entries}
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def _replay_deletions(
    admin_db_path: Path,
    tenants_root: Path,
    entries: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """从恢复出的管理库与租户目录中删除清单用户；返回 (removed_ids, removed_tenant_ids)。"""
    if not admin_db_path.is_file():
        raise BackupError("恢复目录缺少管理库")
    conn = sqlite3.connect(str(admin_db_path), timeout=30.0)
    removed_ids: list[str] = []
    removed_tenants: list[str] = []
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deletion_manifest (
                user_id TEXT PRIMARY KEY,
                user_name TEXT NOT NULL DEFAULT '',
                deleted_at TEXT NOT NULL
            )
            """
        )
        existing_tables = _read_table_names(conn)
        for entry in entries:
            uid = str(entry.get("user_id") or "").strip()
            if not uid:
                continue
            if "api_users" in existing_tables:
                row = conn.execute(
                    "SELECT id FROM api_users WHERE id = ?", (uid,)
                ).fetchone()
                if row is not None:
                    removed_ids.append(uid)
                conn.execute("DELETE FROM api_users WHERE id = ?", (uid,))
            if "user_sessions" in existing_tables:
                conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (uid,))
            if "paired_devices" in existing_tables:
                conn.execute("DELETE FROM paired_devices WHERE user_id = ?", (uid,))
            if "device_pairing_codes" in existing_tables:
                conn.execute(
                    "DELETE FROM device_pairing_codes WHERE user_id = ?", (uid,)
                )
            if "tenant_upgrade_failures" in existing_tables:
                conn.execute(
                    "DELETE FROM tenant_upgrade_failures WHERE user_id = ?", (uid,)
                )
            conn.execute(
                "INSERT INTO deletion_manifest (user_id, user_name, deleted_at) "
                "VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                " user_name = excluded.user_name, deleted_at = excluded.deleted_at",
                (
                    uid,
                    str(entry.get("user_name") or ""),
                    str(entry.get("deleted_at") or now_iso()),
                ),
            )
            try:
                safe_uid = _safe_tenant_component(uid)
            except BackupError:
                safe_uid = ""
            if safe_uid:
                tenant_dir = tenants_root / safe_uid
                if tenant_dir.exists():
                    shutil.rmtree(tenant_dir)
                    removed_tenants.append(safe_uid)
        conn.commit()
        rows = conn.execute(
            "SELECT user_id, user_name, deleted_at FROM deletion_manifest "
            "ORDER BY deleted_at ASC, user_id ASC"
        ).fetchall()
        all_entries = [
            {
                "user_id": str(r[0]),
                "user_name": str(r[1] or ""),
                "deleted_at": str(r[2] or ""),
            }
            for r in rows
        ]
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    _write_deletion_manifest_file(admin_db_path.parent, all_entries)
    return removed_ids, removed_tenants


def restore_backup(
    backup_dir: Path | str,
    target_dir: Path | str,
    *,
    live_data_dir: Optional[Path | str] = None,
    extra_deletion_manifest_files: Optional[list[Path | str]] = None,
) -> dict[str, Any]:
    """离线恢复到全新隔离目录，校验全部租户并重放可靠删除清单。

    目标目录必须不存在或为空目录，且不得位于当前数据目录内；失败不会留下半成品。
    """
    source = Path(backup_dir).resolve()
    target = Path(target_dir).resolve()
    live_dir = Path(live_data_dir or settings.data_dir).resolve()
    if target == live_dir:
        raise BackupError("恢复目标不能是当前数据目录（仅允许恢复到全新隔离目录）")
    try:
        target.relative_to((live_dir / "users").resolve())
        raise BackupError("恢复目标不能位于当前租户数据目录内（仅允许恢复到全新隔离目录）")
    except ValueError:
        pass
    if target.exists():
        if not target.is_dir():
            raise BackupError(f"恢复目标已存在且不是目录：{target}")
        if any(target.iterdir()):
            raise BackupError(f"恢复目标不是空目录：{target}")
    if not source.is_dir():
        raise BackupError(f"备份目录不存在：{source}")

    manifest = _load_and_verify_backup_manifest(source)
    snapshot_users, snapshot_deletions = _read_admin_snapshot_info(
        _resolve_under(source, str((manifest.get("admin_db") or {}).get("file") or ADMIN_DB_NAME))
    )
    snapshot_user_state = {
        str(u["id"]): {"enabled": bool(u["enabled"]), "deleting": bool(u["deleting"])}
        for u in snapshot_users
    }

    # 合并所有可靠删除清单：备份内、当前线上管理库、删除清单文件与额外指定文件
    deletion_groups: list[Iterable[dict[str, Any]]] = [
        manifest.get("deletion_manifest") or [],
        snapshot_deletions,
    ]
    backup_manifest_file = source / DELETION_MANIFEST_NAME
    if backup_manifest_file.is_file():
        deletion_groups.append(_read_deletion_manifest_file(backup_manifest_file))
    if not (live_dir / ADMIN_DB_NAME).is_file() and not (live_dir / DELETION_MANIFEST_NAME).is_file() and not extra_deletion_manifest_files:
        raise BackupError("请指定当前管理库所在目录或提供最新的外部删除清单")
    if live_dir.is_dir():
        deletion_groups.append(_read_live_deletion_entries(live_dir))
    for extra in extra_deletion_manifest_files or []:
        extra_path = Path(extra)
        if extra_path.is_file():
            deletion_groups.append(_read_deletion_manifest_file(extra_path))
        elif (extra_path / DELETION_MANIFEST_NAME).is_file():
            deletion_groups.append(
                _read_deletion_manifest_file(extra_path / DELETION_MANIFEST_NAME)
            )
        else:
            raise BackupError(f"指定的删除清单不存在：{extra_path}")
    deletion_entries = _merge_deletion_entries(*deletion_groups)

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f"{target.name}.restore-partial-{uuid.uuid4().hex[:8]}")
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        # 1) 复制管理库快照与租户快照/受管文件到隔离 staging
        admin_rel = str((manifest.get("admin_db") or {}).get("file") or ADMIN_DB_NAME)
        shutil.copyfile(
            _resolve_under(source, admin_rel), staging / ADMIN_DB_NAME
        )
        tenants = manifest.get("tenants") or {}
        for raw_uid, info in tenants.items():
            uid = _safe_tenant_component(str(raw_uid))
            tenant_stage = staging / "users" / uid
            tenant_stage.mkdir(parents=True, exist_ok=True)
            db_rel = str(info.get("db") or f"users/{uid}/learnflow.db")
            shutil.copyfile(
                _resolve_under(source, db_rel), tenant_stage / "learnflow.db"
            )
            src_files = source / "users" / uid / "files"
            if src_files.is_dir():
                _copy_managed_files(src_files, tenant_stage / "files")

        # 2) 重放删除清单（防止备份之后已注销用户复活）
        tenants_root = staging / "users"
        removed_ids, removed_tenants = _replay_deletions(
            staging / ADMIN_DB_NAME, tenants_root, deletion_entries
        )

        # 恢复不能重新启用已禁用账号，也不能重新授予旧设备或旧会话访问权。
        if (live_dir / ADMIN_DB_NAME).is_file():
            live_users, _ = _read_admin_snapshot_info(live_dir / ADMIN_DB_NAME)
            for user in live_users:
                if user["id"] in snapshot_user_state and (not user["enabled"] or user["deleting"]):
                    snapshot_user_state[user["id"]]["enabled"] = False
        restored_admin = sqlite3.connect(staging / ADMIN_DB_NAME)
        try:
            with restored_admin:
                restored_admin.executemany("UPDATE api_users SET enabled=0 WHERE id=?",
                    [(uid,) for uid, state in snapshot_user_state.items() if not state["enabled"]])
                restored_admin.execute("UPDATE api_users SET session_gen=session_gen+1")
                for table in ("admin_sessions", "pending_auth", "user_sessions", "device_pairing_codes", "paired_devices"):
                    restored_admin.execute(f"DELETE FROM {table}")
        finally:
            restored_admin.close()

        # 3) 恢复后验证：租户映射、正文摘要、设置、用量、禁用状态保持
        restored_users, restored_deletions = _read_admin_snapshot_info(
            staging / ADMIN_DB_NAME
        )
        restored_ids = {str(u["id"]) for u in restored_users}
        if tenants_root.is_dir():
            for child in tenants_root.iterdir():
                if child.is_dir() and child.name not in restored_ids:
                    raise BackupError(
                        f"恢复校验失败：租户目录缺少管理库映射：{child.name}"
                    )
        tenant_reports: dict[str, dict[str, Any]] = {}
        for user in restored_users:
            uid = _safe_tenant_component(str(user["id"]))
            tenant_dir = tenants_root / uid
            if not (tenant_dir / "learnflow.db").is_file():
                continue
            info = tenants.get(uid)
            if info is None:
                raise BackupError(f"恢复校验失败：管理库用户缺少备份租户记录：{uid}")
            stats = _validate_tenant_dir(
                tenant_dir,
                uid,
                expected_files=dict(info.get("files") or {}),
            )
            tenant_reports[uid] = stats
        # 禁用/删除中状态必须与备份一致（未被删除清单移除的用户不得被重新启用）
        for user in restored_users:
            uid = str(user["id"])
            expected_state = snapshot_user_state.get(uid)
            if expected_state is None:
                raise BackupError(f"恢复校验失败：出现备份外用户：{uid}")
            if bool(user["enabled"]) != bool(expected_state["enabled"]):
                raise BackupError(f"恢复校验失败：用户启用状态发生变化：{uid}")
            if bool(user["deleting"]) != bool(expected_state["deleting"]):
                raise BackupError(f"恢复校验失败：用户删除中状态发生变化：{uid}")

        if target.exists():
            # 已确认是空目录；最终原子替换前移除空占位
            target.rmdir()
        staging.replace(target)
        return {
            "ok": True,
            "format": BACKUP_FORMAT,
            "restored_to": str(target),
            "backup_created_at": str(manifest.get("created_at") or ""),
            "users": [
                {
                    "id": str(u["id"]),
                    "name": str(u["name"] or ""),
                    "enabled": bool(u["enabled"]),
                    "deleting": bool(u["deleting"]),
                    "has_tenant": str(u["id"]) in tenant_reports,
                }
                for u in restored_users
            ],
            "tenants": tenant_reports,
            "deleted_users_removed": sorted(set(removed_ids)),
            "deleted_tenant_dirs_removed": sorted(set(removed_tenants)),
            "deletion_manifest_entries": len(restored_deletions),
            "validation": {
                "admin_db": True,
                "tenant_mapping": True,
                "body_digests": True,
                "settings": True,
                "usage": True,
                "disabled_state_preserved": True,
            },
        }
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(f"恢复失败（隔离目录未生成）：{exc}") from exc


__all__ = [
    "BACKUP_FORMAT",
    "BackupError",
    "create_backup",
    "restore_backup",
    "snapshot_sqlite_file",
]
