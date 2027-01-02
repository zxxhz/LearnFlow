"""桌面 Markdown 导入预览临时区（与云端同一格式与生命周期）。

预览只写 ``data/imports/<import_id>/``，不触碰课程库；确认时按 import_id + spec
重新校验文件摘要、顺序、有效期与切片，成功/过期后清理，启动时补扫。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.config import settings
from learnflow_core.imports import (
    IMPORT_FORMAT_VERSION,
    IMPORT_TTL_SECONDS,
    build_markdown_analysis,
    normalize,
    sha256_hex,
)

logger = logging.getLogger(__name__)

_IMPORT_ID_RE = re.compile(r"^[a-f0-9]{32}$")


class ImportPreviewError(Exception):
    pass


class ImportPreviewNotFound(ImportPreviewError):
    pass


class ImportPreviewExpired(ImportPreviewError):
    pass


class ImportPreviewInvalid(ImportPreviewError):
    pass


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _imports_root(files_root: Path | str | None = None) -> Path:
    base = Path(files_root) if files_root is not None else settings.data_dir
    return base / "imports"


def _preview_dir(import_id: str, files_root: Path | str | None = None) -> Path | None:
    if not _IMPORT_ID_RE.fullmatch(str(import_id or "")):
        return None
    base = (Path(files_root) if files_root is not None else settings.data_dir).resolve()
    target = (base / "imports" / import_id).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def store_import_preview(
    names: list[str],
    texts: list[str],
    *,
    files_root: Path | str | None = None,
) -> dict[str, Any]:
    """写入预览临时区并返回桌面 ImportAnalysis + import_id/expires_at。"""
    analysis = build_markdown_analysis(texts, names)
    import_id = uuid.uuid4().hex
    created = _now_dt()
    expires = created + timedelta(seconds=IMPORT_TTL_SECONDS)
    preview_dir = _preview_dir(import_id, files_root)
    if preview_dir is None:
        raise ImportPreviewInvalid("导入预览目录无效")
    preview_dir.mkdir(parents=True, exist_ok=False)
    try:
        file_entries: list[dict[str, Any]] = []
        for i, (name, text_) in enumerate(zip(names, texts)):
            norm = normalize(text_)
            text_file = f"{i}.txt"
            raw = norm.encode("utf-8")
            (preview_dir / text_file).write_bytes(raw)
            file_entries.append(
                {
                    "index": i,
                    "name": name,
                    "text_file": text_file,
                    "sha256": sha256_hex(raw),
                    "size": len(raw),
                }
            )
        meta = {
            "format_version": IMPORT_FORMAT_VERSION,
            "import_id": import_id,
            "workspace_id": "local",
            "created_at": _iso(created),
            "expires_at": _iso(expires),
            "title": analysis["title"],
            "files": file_entries,
            "chapters": analysis["chapters"],
        }
        (preview_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        shutil.rmtree(preview_dir, ignore_errors=True)
        raise
    payload = dict(analysis)
    payload["import_id"] = import_id
    payload["expires_at"] = meta["expires_at"]
    return payload


def load_import_preview(
    import_id: str, *, files_root: Path | str | None = None
) -> tuple[dict[str, Any], list[str]]:
    preview_dir = _preview_dir(import_id, files_root)
    if preview_dir is None or not preview_dir.is_dir():
        raise ImportPreviewNotFound("导入预览不存在或已清理")
    meta_path = preview_dir / "meta.json"
    if not meta_path.is_file():
        raise ImportPreviewNotFound("导入预览不存在或已清理")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ImportPreviewInvalid(f"导入预览元数据损坏：{e}") from e
    if not isinstance(meta, dict):
        raise ImportPreviewInvalid("导入预览元数据损坏")
    if str(meta.get("workspace_id") or "") != "local":
        raise ImportPreviewNotFound("导入预览不存在或已清理")
    if int(meta.get("format_version") or 0) != IMPORT_FORMAT_VERSION:
        raise ImportPreviewInvalid("导入预览版本不兼容，请重新上传文件")
    try:
        expires_at = datetime.fromisoformat(str(meta.get("expires_at") or ""))
    except Exception as e:  # noqa: BLE001
        raise ImportPreviewInvalid(f"导入预览有效期无效：{e}") from e
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if _now_dt() >= expires_at:
        shutil.rmtree(preview_dir, ignore_errors=True)
        raise ImportPreviewExpired("导入预览已过期，请重新上传文件")

    entries = meta.get("files")
    if not isinstance(entries, list) or not entries:
        raise ImportPreviewInvalid("导入预览文件列表损坏")
    texts: list[str] = []
    for expected_index, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("index") != expected_index:
            raise ImportPreviewInvalid("导入预览文件顺序校验失败")
        text_file = str(entry.get("text_file") or "")
        if not re.fullmatch(r"\d+\.txt", text_file):
            raise ImportPreviewInvalid("导入预览文件路径无效")
        path = (preview_dir / text_file).resolve()
        if not path.is_relative_to(preview_dir) or not path.is_file():
            raise ImportPreviewInvalid("导入预览文件缺失，请重新上传文件")
        raw = path.read_bytes()
        if sha256_hex(raw) != entry.get("sha256"):
            raise ImportPreviewInvalid("导入预览文件摘要不一致，请重新上传文件")
        texts.append(raw.decode("utf-8"))
    return meta, texts


def cleanup_preview(import_id: str, *, files_root: Path | str | None = None) -> None:
    preview_dir = _preview_dir(import_id, files_root)
    if preview_dir is not None:
        shutil.rmtree(preview_dir, ignore_errors=True)


def cleanup_expired_imports(
    *, files_root: Path | str | None = None, now: datetime | None = None
) -> int:
    """清理过期或无主超时的导入预览目录（仅删 imports 子目录）。"""
    current = now or _now_dt()
    imports_dir = _imports_root(files_root)
    if not imports_dir.is_dir():
        return 0
    removed = 0
    for child in list(imports_dir.iterdir()):
        if not child.is_dir():
            continue
        expired = False
        meta_path = child / "meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                expires_at = datetime.fromisoformat(str(meta.get("expires_at") or ""))
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                expired = current >= expires_at
            except Exception:  # noqa: BLE001
                try:
                    expired = (current.timestamp() - child.stat().st_mtime) > IMPORT_TTL_SECONDS
                except OSError:
                    expired = False
        else:
            try:
                expired = (current.timestamp() - child.stat().st_mtime) > IMPORT_TTL_SECONDS
            except OSError:
                expired = False
        if expired:
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed
