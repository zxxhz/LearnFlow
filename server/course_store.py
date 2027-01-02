"""云端课程存储、文档版本、段落/FTS 索引与导入临时区（批次 1 首轮）。

所有数据落在认证租户的 ``learnflow.db`` 与 ``files_root`` 下，绝不读取或创建
``relay.db``，也不依赖桌面后端或模型调用。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.docparser import (
    build_heading_path,
    chapter_outline_points,
    content_hash,
    parse_blocks,
)
from learnflow_core.imports import (
    IMPORT_FORMAT_VERSION,
    IMPORT_TTL_SECONDS,
    build_markdown_analysis,
    normalize,
    sha256_hex,
    safe_filename,
)
from server.admin_db import now_iso
from server.workspace import ServerLearningWorkspace

logger = logging.getLogger("server.course_store")

_IMPORT_ID_RE = re.compile(r"^[a-f0-9]{32}$")

# 搜索摘要清理规则与桌面 search.py 保持一致
_FENCE_RE = re.compile(r"```[\w+-]*\s*|\s*```")
_HEADING_PREFIX_RE = re.compile(r"(?m)^#{1,6}\s+")
_QUOTE_PREFIX_RE = re.compile(r"(?m)^>\s+")
_MD_STYLE_RE = re.compile(r"\*\*|__|`|~~|\$\$?")
_WHITESPACE = re.compile(r"\s+")
_CJK_OR_SPECIAL = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff+#()\[\]{}:.,;!?/\\&*]"
)


class VersionConflictError(Exception):
    def __init__(self, current_version: int) -> None:
        super().__init__(f"正文版本冲突：当前版本为 {current_version}")
        self.current_version = int(current_version)


class ImportExpiredError(Exception):
    pass


class ImportInvalidError(Exception):
    pass


class ImportNotFoundError(Exception):
    pass


def new_id() -> str:
    return uuid.uuid4().hex


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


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


def detect_course_discipline(topic: str, title: str) -> str:
    """与桌面 CourseOut.discipline 同口径的学科推断。"""
    value = re.sub(r"（[^）]*）|\([^)]*\)", "", f"{topic} {title}".lower())
    math_kws = (
        "数学", "高数", "微积分", "数分", "高等代数", "线性代数", "线代",
        "概率", "数理统计", "离散数学", "常微分", "偏微分", "复变函数", "实变函数",
        "几何", "代数", "统计", "math", "calculus", "algebra",
        "物理", "大学物理", "力学", "理论力学", "材料力学", "电磁", "电动力学",
        "光学", "热力学", "统计物理", "量子", "动力学", "相对论", "physics", "mechanics",
    )
    coding_kws = (
        "c++", "cpp", "python", "java", "golang", "go", "rust",
        "javascript", "typescript", "vue", "react", "算法", "leetcode",
        "编程", "代码", "程序设计", "开发", "前端", "后端",
    )
    theory_kws = (
        "安全", "网络安全", "法律", "心理", "历史", "经济", "政治",
        "医学", "管理", "原理", "协议", "概念", "体系", "概论", "哲学", "文史",
    )
    words = set(re.findall(r"[a-zA-Z][a-zA-Z0-9+#]*", value))

    def hit(keywords: tuple[str, ...]) -> bool:
        for kw in keywords:
            if kw.isascii():
                if kw in words:
                    return True
            elif kw in value:
                return True
        return False

    if hit(math_kws):
        return "math"
    if hit(coding_kws):
        return "coding"
    if hit(theory_kws):
        return "theory"
    return "theory"


# ----------------------------------------------------
# DTO builders（对齐前端 lib/types.ts）
# ----------------------------------------------------
def course_out(row: Mapping[str, Any]) -> dict[str, Any]:
    topic = str(row.get("topic") or "")
    title = str(row.get("title") or "")
    return {
        "id": row["id"],
        "title": title,
        "topic": topic,
        "level": row.get("level"),
        "scope": row.get("scope"),
        "outline": _loads(row.get("outline"), []),
        "status": row.get("status") or "ready",
        "course_settings": _loads(row.get("course_settings"), {}),
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
        "discipline": detect_course_discipline(topic, title),
    }


def document_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "course_id": row["course_id"],
        "chapter_index": int(row["chapter_index"]),
        "title": row["title"],
        "version": int(row["version"]),
        "status": row.get("status") or "done",
        "source": row.get("source") or "generated",
        "summary": row.get("summary"),
        "updated_at": row.get("updated_at") or "",
    }


def chapter_progress(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "document_id": row["id"],
        "chapter_index": int(row["chapter_index"]),
        "title": row["title"],
        "status": row.get("status") or "done",
        "version": int(row["version"]),
        "error": row.get("error"),
        "source": row.get("source") or "generated",
    }


def section_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "order_index": int(row["order_index"]),
        "block_type": row["block_type"],
        "heading_path": _loads(row.get("heading_path"), []),
    }


def course_detail_out(
    course: Mapping[str, Any], docs: list[Mapping[str, Any]]
) -> dict[str, Any]:
    payload = course_out(course)
    payload["documents"] = [chapter_progress(d) for d in docs]
    return payload


def course_list_item_out(
    course: Mapping[str, Any], docs: list[Mapping[str, Any]]
) -> dict[str, Any]:
    payload = course_out(course)
    done_docs = sorted(
        (d for d in docs if (d.get("status") or "done") == "done"),
        key=lambda d: int(d["chapter_index"]),
    )
    payload["done_chapters"] = len(done_docs)
    payload["total_chapters"] = len(docs)
    payload["first_document_id"] = done_docs[0]["id"] if done_docs else None
    return payload


# ----------------------------------------------------
# 读取
# ----------------------------------------------------
async def fetch_course(db: AsyncSession, course_id: str) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text("SELECT * FROM courses WHERE id = :id AND status != 'archived'"),
            {"id": course_id},
        )
    ).mappings().first()
    return row


async def fetch_courses(db: AsyncSession) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM courses WHERE status != 'archived' "
                "ORDER BY updated_at DESC, id DESC"
            )
        )
    ).mappings().all()
    return list(rows)


async def fetch_documents(db: AsyncSession, course_id: str) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM documents WHERE course_id = :cid "
                "ORDER BY chapter_index ASC, id ASC"
            ),
            {"cid": course_id},
        )
    ).mappings().all()
    return list(rows)


async def fetch_document(db: AsyncSession, document_id: str) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text("SELECT * FROM documents WHERE id = :id"), {"id": document_id}
        )
    ).mappings().first()
    return row


async def fetch_sections(db: AsyncSession, document_id: str) -> list[Mapping[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM sections WHERE document_id = :id "
                "ORDER BY order_index ASC"
            ),
            {"id": document_id},
        )
    ).mappings().all()
    return list(rows)


async def read_document_markdown(
    workspace: ServerLearningWorkspace, db: AsyncSession, doc: Mapping[str, Any]
) -> str:
    version_row = (
        await db.execute(
            text(
                "SELECT file_path FROM document_versions "
                "WHERE document_id = :id AND version = :v"
            ),
            {"id": doc["id"], "v": int(doc["version"])},
        )
    ).mappings().first()
    rel_path = (version_row or {}).get("file_path") or doc.get("file_path")
    if not rel_path:
        return ""
    try:
        path = workspace.resolve_file(str(rel_path))
    except Exception:  # noqa: BLE001
        logger.warning("document %s 正文路径越界，拒绝读取：%s", doc["id"], rel_path)
        return ""
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


async def build_document_content(
    workspace: ServerLearningWorkspace, db: AsyncSession, doc: Mapping[str, Any]
) -> dict[str, Any]:
    markdown = await read_document_markdown(workspace, db, doc)
    sections = await fetch_sections(db, doc["id"])
    return {
        "document": document_out(doc),
        "markdown": markdown,
        "blocks": [section_out(s) for s in sections],
    }


# ----------------------------------------------------
# 写入：课程 / 章节 / 版本 / 索引
# ----------------------------------------------------
def _clean(text_: str) -> str:
    s = text_ or ""
    s = _FENCE_RE.sub(" ", s)
    s = _HEADING_PREFIX_RE.sub("", s)
    s = _QUOTE_PREFIX_RE.sub("", s)
    s = _MD_STYLE_RE.sub("", s)
    return _WHITESPACE.sub(" ", s).strip()


def _align_section_ids(
    old_rows: list[Mapping[str, Any]], blocks: list[Any]
) -> list[Optional[str]]:
    """与桌面 anchoring.py 同口径：旧块 ID 按内容哈希/相似度单调继承。"""
    result: list[Optional[str]] = [None] * len(blocks)
    used: set[str] = set()

    j = 0
    for i, nb in enumerate(blocks):
        h = content_hash(nb.text)
        k = j
        while k < len(old_rows):
            old = old_rows[k]
            if old["id"] not in used and old["content_hash"] == h:
                result[i] = old["id"]
                used.add(old["id"])
                j = k + 1
                break
            k += 1

    j = 0
    for i, nb in enumerate(blocks):
        if result[i] is not None:
            continue
        k = j
        while k < len(old_rows):
            old = old_rows[k]
            if old["id"] in used:
                k += 1
                continue
            old_text = str(old.get("text_excerpt") or "")
            if old_text and old_text in nb.text:
                result[i] = old["id"]
                used.add(old["id"])
                j = k + 1
                break
            ratio = SequenceMatcher(None, nb.text[:200], old_text[:200]).ratio()
            if ratio >= 0.5:
                result[i] = old["id"]
                used.add(old["id"])
                j = k + 1
                break
            k += 1
    return result


async def index_document(
    db: AsyncSession,
    document_id: str,
    version: int,
    markdown: str,
    *,
    force_inherited: dict[int, str] | None = None,
) -> None:
    """重建该文档当前版本的 sections 与 FTS 行，并重定位批注 active/orphan。"""
    old_rows = list(
        (
            await db.execute(
                text(
                    "SELECT id, content_hash, text_excerpt FROM sections "
                    "WHERE document_id = :id ORDER BY order_index ASC"
                ),
                {"id": document_id},
            )
        ).mappings().all()
    )
    await db.execute(
        text("DELETE FROM sections WHERE document_id = :id"), {"id": document_id}
    )
    await db.execute(
        text("DELETE FROM fts_sections WHERE document_id = :id"), {"id": document_id}
    )
    blocks = parse_blocks(markdown)
    inherited = _align_section_ids(old_rows, blocks)
    if force_inherited:
        forced_ids = set(force_inherited.values())
        for idx, sec_id in force_inherited.items():
            if 0 <= idx < len(inherited):
                inherited[idx] = sec_id
        for i, sec_id in enumerate(inherited):
            if sec_id in forced_ids and force_inherited.get(i) != sec_id:
                inherited[i] = None
    valid_ids: set[str] = set()
    for i, nb in enumerate(blocks):
        heading_path = build_heading_path(blocks, i)
        heading_json = json.dumps(heading_path, ensure_ascii=False)
        sec_id = inherited[i] or new_id()
        valid_ids.add(sec_id)
        await db.execute(
            text(
                "INSERT INTO sections "
                "(id, document_id, version, order_index, block_type, heading_path, "
                " content_hash, text_excerpt) "
                "VALUES (:id, :doc_id, :version, :order_index, :block_type, "
                "        :heading_path, :content_hash, :text_excerpt)"
            ),
            {
                "id": sec_id,
                "doc_id": document_id,
                "version": version,
                "order_index": i,
                "block_type": nb.block_type,
                "heading_path": heading_json,
                "content_hash": content_hash(nb.text),
                "text_excerpt": nb.text[:120],
            },
        )
        await db.execute(
            text(
                "INSERT INTO fts_sections (document_id, section_id, heading, body) "
                "VALUES (:doc_id, :section_id, :heading, :body)"
            ),
            {
                "doc_id": document_id,
                "section_id": sec_id,
                "heading": " > ".join(heading_path[-3:]),
                "body": _clean(nb.text)[:5000],
            },
        )
    anns = list(
        (
            await db.execute(
                text(
                    "SELECT id, section_id, status FROM annotations "
                    "WHERE document_id = :id"
                ),
                {"id": document_id},
            )
        ).mappings().all()
    )
    for ann in anns:
        new_status = "active" if ann["section_id"] in valid_ids else "orphan"
        if ann["status"] != new_status:
            await db.execute(
                text("UPDATE annotations SET status = :status WHERE id = :id"),
                {"status": new_status, "id": ann["id"]},
            )


def _course_dir(workspace: ServerLearningWorkspace, course_id: str) -> Path:
    return workspace.resolve_file(f"courses/{course_id}")


def cleanup_course_dir(workspace: ServerLearningWorkspace, course_id: str) -> None:
    try:
        shutil.rmtree(_course_dir(workspace, course_id), ignore_errors=True)
    except Exception:  # noqa: BLE001
        logger.warning("清理课程目录失败：%s", course_id, exc_info=True)


def _write_version_file(
    workspace: ServerLearningWorkspace,
    course_id: str,
    document_id: str,
    version: int,
    markdown: str,
    db: Optional[AsyncSession] = None,
) -> tuple[str, Path]:
    rel_path = f"courses/{course_id}/{document_id}/v{version}.md"
    target = workspace.resolve_file(rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = markdown.encode("utf-8")
    if target.exists():
        if target.read_bytes() == data:
            return rel_path, target
        from uuid import uuid4
        rel_path = f"courses/{course_id}/{document_id}/v{version}-{uuid4().hex}.md"
        target = workspace.resolve_file(rel_path)
    with target.open("xb") as output:
        output.write(data)
    if db is not None:
        from sqlalchemy import event

        created_path = target
        event.listen(
            db.sync_session,
            "after_rollback",
            lambda _session, p=created_path: p.unlink(missing_ok=True),
            once=True,
        )
    return rel_path, target


async def create_course_with_chapters(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    *,
    title: str,
    topic: str,
    level: str | None,
    scope: str | None,
    chapters: list[tuple[str, str]],
    source: str,
    originals: list[tuple[str, str]] | None = None,
) -> tuple[Mapping[str, Any], list[Mapping[str, Any]]]:
    """创建课程与有序章节（每章 version=1），写入正文版本、索引与可选原件。"""
    course_id = new_id()
    now = now_iso()
    outline_items = [
        {
            "index": j + 1,
            "title": ch_title,
            "points": chapter_outline_points(content),
        }
        for j, (ch_title, content) in enumerate(chapters)
    ]
    try:
        await db.execute(
            text(
                "INSERT INTO courses "
                "(id, title, topic, level, outline, status, course_settings, scope, "
                " chapter_count, created_at, updated_at) "
                "VALUES (:id, :title, :topic, :level, :outline, 'ready', '{}', "
                "        :scope, :chapter_count, :created_at, :updated_at)"
            ),
            {
                "id": course_id,
                "title": title,
                "topic": topic,
                "level": level,
                "outline": json.dumps(outline_items, ensure_ascii=False),
                "scope": scope,
                "chapter_count": len(chapters),
                "created_at": now,
                "updated_at": now,
            },
        )
        for j, (ch_title, content) in enumerate(chapters):
            doc_id = new_id()
            version = 1
            rel_path, _ = _write_version_file(
                workspace, course_id, doc_id, version, content
            )
            await db.execute(
                text(
                    "INSERT INTO documents "
                    "(id, course_id, chapter_index, title, version, file_path, "
                    " summary, status, source, updated_at, error) "
                    "VALUES (:id, :course_id, :chapter_index, :title, :version, "
                    "        :file_path, NULL, 'done', :source, :updated_at, NULL)"
                ),
                {
                    "id": doc_id,
                    "course_id": course_id,
                    "chapter_index": j + 1,
                    "title": ch_title,
                    "version": version,
                    "file_path": rel_path,
                    "source": source,
                    "updated_at": now,
                },
            )
            await db.execute(
                text(
                    "INSERT INTO document_versions "
                    "(document_id, version, file_path, content_hash, created_at) "
                    "VALUES (:doc_id, :version, :file_path, :content_hash, :created_at)"
                ),
                {
                    "doc_id": doc_id,
                    "version": version,
                    "file_path": rel_path,
                    "content_hash": sha256_hex(content),
                    "created_at": now,
                },
            )
            await index_document(db, doc_id, version, content)

        if originals:
            originals_dir = workspace.resolve_file(f"courses/{course_id}/originals")
            originals_dir.mkdir(parents=True, exist_ok=True)
            for i, (name, raw_text) in enumerate(originals):
                safe = safe_filename(name)
                (originals_dir / f"{i:02d}_{safe}").write_text(
                    raw_text, encoding="utf-8"
                )

        course_row = await fetch_course(db, course_id)
        docs = await fetch_documents(db, course_id)
        if course_row is None:
            raise RuntimeError("课程创建后读取失败")
        return course_row, docs
    except Exception:
        cleanup_course_dir(workspace, course_id)
        raise


async def add_document(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    course: Mapping[str, Any],
    *,
    title: str,
    markdown: str,
    source: str = "generated",
) -> Mapping[str, Any]:
    existing = await fetch_documents(db, course["id"])
    next_index = max((int(d["chapter_index"]) for d in existing), default=0) + 1
    doc_id = new_id()
    version = 1
    now = now_iso()
    rel_path, _ = _write_version_file(
        workspace, course["id"], doc_id, version, markdown
    )
    try:
        await db.execute(
            text(
                "INSERT INTO documents "
                "(id, course_id, chapter_index, title, version, file_path, "
                " summary, status, source, updated_at, error) "
                "VALUES (:id, :course_id, :chapter_index, :title, :version, "
                "        :file_path, NULL, 'done', :source, :updated_at, NULL)"
            ),
            {
                "id": doc_id,
                "course_id": course["id"],
                "chapter_index": next_index,
                "title": title,
                "version": version,
                "file_path": rel_path,
                "source": source,
                "updated_at": now,
            },
        )
        await db.execute(
            text(
                "INSERT INTO document_versions "
                "(document_id, version, file_path, content_hash, created_at) "
                "VALUES (:doc_id, :version, :file_path, :content_hash, :created_at)"
            ),
            {
                "doc_id": doc_id,
                "version": version,
                "file_path": rel_path,
                "content_hash": sha256_hex(markdown),
                "created_at": now,
            },
        )
        await index_document(db, doc_id, version, markdown)
        await db.execute(
            text(
                "UPDATE courses SET chapter_count = :count, updated_at = :now WHERE id = :id"
            ),
            {
                "count": len(existing) + 1,
                "now": now,
                "id": course["id"],
            },
        )
        doc_row = await fetch_document(db, doc_id)
        if doc_row is None:
            raise RuntimeError("章节创建后读取失败")
        return doc_row
    except Exception:
        try:
            path = workspace.resolve_file(rel_path)
            path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        raise


async def save_document_content(
    db: AsyncSession,
    workspace: ServerLearningWorkspace,
    doc: Mapping[str, Any],
    *,
    markdown: str,
    base_revision: int,
) -> Mapping[str, Any]:
    current = int(doc["version"])
    if int(base_revision) != current:
        raise VersionConflictError(current)
    new_version = current + 1
    now = now_iso()
    rel_path, target = _write_version_file(
        workspace, doc["course_id"], doc["id"], new_version, markdown
    )
    try:
        await db.execute(
            text(
                "INSERT INTO document_versions "
                "(document_id, version, file_path, content_hash, created_at) "
                "VALUES (:doc_id, :version, :file_path, :content_hash, :created_at)"
            ),
            {
                "doc_id": doc["id"],
                "version": new_version,
                "file_path": rel_path,
                "content_hash": sha256_hex(markdown),
                "created_at": now,
            },
        )
        await db.execute(
            text(
                "UPDATE documents SET version = :version, file_path = :file_path, "
                "status = 'done', error = NULL, updated_at = :updated_at WHERE id = :id"
            ),
            {
                "version": new_version,
                "file_path": rel_path,
                "updated_at": now,
                "id": doc["id"],
            },
        )
        await db.execute(
            text("UPDATE courses SET updated_at = :now WHERE id = :id"),
            {"now": now, "id": doc["course_id"]},
        )
        await index_document(db, doc["id"], new_version, markdown)
        updated = await fetch_document(db, doc["id"])
        if updated is None:
            raise RuntimeError("章节保存后读取失败")
        return updated
    except Exception:
        try:
            target.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        raise


# ----------------------------------------------------
# 搜索（FTS5 + LIKE 中文回退）
# ----------------------------------------------------
def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _highlight_text(text_: str, terms: list[str]) -> str:
    unique_terms = sorted({t for t in terms if t}, key=len, reverse=True)
    if not unique_terms or not text_:
        return text_
    pattern = re.compile("|".join(re.escape(t) for t in unique_terms), re.IGNORECASE)
    return pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", text_)


def _build_snippet(body: str, heading: str, terms: list[str]) -> str:
    cleaned = _clean(body) or _clean(heading)
    if not cleaned:
        return ""
    lower = cleaned.lower()
    first_pos = -1
    for t in terms:
        pos = lower.find(t.lower())
        if pos >= 0 and (first_pos == -1 or pos < first_pos):
            first_pos = pos
    if first_pos < 0:
        snippet = cleaned[:140] + ("…" if len(cleaned) > 140 else "")
    else:
        start = max(0, first_pos - 60)
        end = min(len(cleaned), first_pos + 80)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(cleaned) else ""
        snippet = f"{prefix}{cleaned[start:end]}{suffix}"
    return _highlight_text(snippet, terms)


async def search_documents(
    db: AsyncSession,
    query: str,
    *,
    limit: int = 30,
    course_id: str | None = None,
) -> list[dict[str, Any]]:
    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    if not terms:
        return []

    base_join = (
        "FROM fts_sections "
        "JOIN documents ON documents.id = fts_sections.document_id "
        "JOIN courses ON courses.id = documents.course_id "
        "JOIN sections ON sections.id = fts_sections.section_id "
    )
    select_cols = (
        "SELECT fts_sections.document_id, fts_sections.section_id, "
        "fts_sections.heading, fts_sections.body, documents.title AS document_title, "
        "documents.course_id AS course_id, courses.title AS course_title "
    )
    filters = ["courses.status != 'archived'"]
    params: dict[str, Any] = {"l": limit * 2}
    if course_id:
        filters.append("courses.id = :cid")
        params["cid"] = course_id

    rows: list[Any] = []
    seen: set[str] = set()
    need_like = any(_CJK_OR_SPECIAL.search(t) for t in terms)
    if not need_like:
        match = " AND ".join('"%s"' % t.replace('"', '""') for t in terms)
        sql = (
            f"{select_cols}{base_join}WHERE {' AND '.join(filters)} "
            "AND fts_sections MATCH :q ORDER BY fts_sections.rank LIMIT :l"
        )
        try:
            for r in (await db.execute(text(sql), {**params, "q": match})).all():
                rows.append(r)
                seen.add(r[1])
        except Exception:  # noqa: BLE001
            rows = []
            seen = set()

    if need_like or len(rows) < limit:
        clauses = list(filters)
        like_params = {**params, "l": limit * 4}
        for i, t in enumerate(terms):
            key = f"t{i}"
            like_params[key] = f"%{_escape_like(t)}%"
            clauses.append(
                f"(fts_sections.heading LIKE :{key} ESCAPE '\\' OR "
                f"fts_sections.body LIKE :{key} ESCAPE '\\')"
            )
        sql = (
            f"{select_cols}{base_join}WHERE {' AND '.join(clauses)} "
            "ORDER BY documents.chapter_index ASC, sections.order_index ASC LIMIT :l"
        )
        try:
            for r in (await db.execute(text(sql), like_params)).all():
                if r[1] in seen:
                    continue
                rows.append(r)
                seen.add(r[1])
        except Exception:  # noqa: BLE001
            logger.warning("云端搜索 LIKE 回退失败", exc_info=True)

    results: list[dict[str, Any]] = []
    for r in rows[:limit]:
        document_id, section_id, heading, body = r[0], r[1], r[2] or "", r[3] or ""
        document_title = r[4] or ""
        course_id_val = r[5] or ""
        course_title = r[6] or ""
        clean_heading = _clean(heading)
        results.append(
            {
                "kind": "document",
                "course_id": course_id_val,
                "course_title": course_title,
                "document_id": document_id,
                "document_title": document_title,
                "section_id": section_id,
                "heading": clean_heading,
                "title": document_title,
                "subtitle": f"{course_title} · {document_title}"
                + (f" · {clean_heading}" if clean_heading else ""),
                "href": f"/read/{document_id}?section={section_id}",
                "snippet": _build_snippet(body, heading, terms),
            }
        )
    return results


# ----------------------------------------------------
# 幂等记录与导入确认记录
# ----------------------------------------------------
def canonical_digest(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256_hex(raw)


async def get_idempotency(
    db: AsyncSession, operation: str, request_id: str
) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text(
                "SELECT * FROM idempotency_keys "
                "WHERE operation = :op AND request_id = :rid"
            ),
            {"op": operation, "rid": request_id},
        )
    ).mappings().first()
    return row


async def insert_idempotency_placeholder(
    db: AsyncSession, operation: str, request_id: str, input_digest: str
) -> Optional[Mapping[str, Any]]:
    """先占位以收敛并发同键请求；已存在时返回已有记录，成功占位返回 None。"""
    result = await db.execute(
        text(
            "INSERT OR IGNORE INTO idempotency_keys "
            "(operation, request_id, input_digest, status_code, response_json, created_at) "
            "VALUES (:op, :rid, :digest, 0, '', :created_at)"
        ),
        {
            "op": operation,
            "rid": request_id,
            "digest": input_digest,
            "created_at": now_iso(),
        },
    )
    if (result.rowcount or 0) > 0:
        return None
    return await get_idempotency(db, operation, request_id)


async def update_idempotency(
    db: AsyncSession,
    operation: str,
    request_id: str,
    *,
    status_code: int,
    response_json: str,
) -> None:
    await db.execute(
        text(
            "UPDATE idempotency_keys SET status_code = :status, response_json = :body "
            "WHERE operation = :op AND request_id = :rid"
        ),
        {
            "status": status_code,
            "body": response_json,
            "op": operation,
            "rid": request_id,
        },
    )


async def get_import_record(
    db: AsyncSession, import_id: str
) -> Optional[Mapping[str, Any]]:
    row = (
        await db.execute(
            text("SELECT * FROM course_imports WHERE import_id = :id"),
            {"id": import_id},
        )
    ).mappings().first()
    return row


async def insert_import_placeholder(
    db: AsyncSession, import_id: str, spec_digest: str
) -> Optional[Mapping[str, Any]]:
    result = await db.execute(
        text(
            "INSERT OR IGNORE INTO course_imports "
            "(import_id, spec_digest, course_id, response_json, created_at) "
            "VALUES (:id, :digest, '', '', :created_at)"
        ),
        {"id": import_id, "digest": spec_digest, "created_at": now_iso()},
    )
    if (result.rowcount or 0) > 0:
        return None
    return await get_import_record(db, import_id)


async def update_import_record(
    db: AsyncSession,
    import_id: str,
    *,
    course_id: str,
    response_json: str,
) -> None:
    await db.execute(
        text(
            "UPDATE course_imports SET course_id = :cid, response_json = :body "
            "WHERE import_id = :id"
        ),
        {"cid": course_id, "body": response_json, "id": import_id},
    )


# ----------------------------------------------------
# 导入预览临时区（files_root/imports/<import_id>/）
# ----------------------------------------------------
def _imports_root(files_root: Path | str) -> Path:
    return Path(files_root) / "imports"


def _preview_dir(
    workspace: ServerLearningWorkspace, import_id: str
) -> Optional[Path]:
    if not _IMPORT_ID_RE.fullmatch(str(import_id or "")):
        return None
    return workspace.resolve_file(f"imports/{import_id}")


def store_import_preview(
    workspace: ServerLearningWorkspace,
    *,
    names: list[str],
    texts: list[str],
) -> dict[str, Any]:
    """把预览文件与元数据写入租户临时区，返回带 import_id/expires_at 的分析结果。"""
    analysis = build_markdown_analysis(texts, names)
    import_id = new_id()
    created = _now_dt()
    expires = created + timedelta(seconds=IMPORT_TTL_SECONDS)
    preview_dir = workspace.resolve_file(f"imports/{import_id}")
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
            "workspace_id": workspace.workspace_id,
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


def cleanup_preview(workspace: ServerLearningWorkspace, import_id: str) -> None:
    preview_dir = _preview_dir(workspace, import_id)
    if preview_dir is not None:
        shutil.rmtree(preview_dir, ignore_errors=True)


def load_import_preview(
    workspace: ServerLearningWorkspace, import_id: str
) -> tuple[dict[str, Any], list[str]]:
    """读取并校验租户预览（账号绑定、版本、过期、文件摘要与顺序）。"""
    preview_dir = _preview_dir(workspace, import_id)
    if preview_dir is None or not preview_dir.is_dir():
        raise ImportNotFoundError("导入预览不存在或已清理")
    meta_path = preview_dir / "meta.json"
    if not meta_path.is_file():
        raise ImportNotFoundError("导入预览不存在或已清理")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ImportInvalidError(f"导入预览元数据损坏：{e}") from e
    if not isinstance(meta, dict):
        raise ImportInvalidError("导入预览元数据损坏")
    if str(meta.get("workspace_id") or "") != workspace.workspace_id:
        raise ImportNotFoundError("导入预览不存在或已清理")
    if int(meta.get("format_version") or 0) != IMPORT_FORMAT_VERSION:
        raise ImportInvalidError("导入预览版本不兼容，请重新上传文件")
    try:
        expires_at = datetime.fromisoformat(str(meta.get("expires_at") or ""))
    except Exception as e:  # noqa: BLE001
        raise ImportInvalidError(f"导入预览有效期无效：{e}") from e
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if _now_dt() >= expires_at:
        shutil.rmtree(preview_dir, ignore_errors=True)
        raise ImportExpiredError("导入预览已过期，请重新上传文件")

    entries = meta.get("files")
    if not isinstance(entries, list) or not entries:
        raise ImportInvalidError("导入预览文件列表损坏")
    texts: list[str] = []
    for expected_index, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("index") != expected_index:
            raise ImportInvalidError("导入预览文件顺序校验失败")
        text_file = str(entry.get("text_file") or "")
        if not re.fullmatch(r"\d+\.txt", text_file):
            raise ImportInvalidError("导入预览文件路径无效")
        path = workspace.resolve_file(f"imports/{import_id}/{text_file}")
        if not path.is_file():
            raise ImportInvalidError("导入预览文件缺失，请重新上传文件")
        raw = path.read_bytes()
        if sha256_hex(raw) != entry.get("sha256"):
            raise ImportInvalidError("导入预览文件摘要不一致，请重新上传文件")
        texts.append(raw.decode("utf-8"))
    return meta, texts


def cleanup_expired_imports_in(files_root: Path | str, now: datetime | None = None) -> int:
    """清理指定 files_root 下已过期的导入预览目录（同步、只删 imports 子目录）。"""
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


def cleanup_all_expired_imports(tenants_root: Path | str) -> int:
    """启动补扫：遍历 data/users/*/files/imports，清理过期临时预览。"""
    root = Path(tenants_root)
    if not root.is_dir():
        return 0
    removed = 0
    for user_dir in root.iterdir():
        if not user_dir.is_dir():
            continue
        files_root = user_dir / "files"
        if files_root.is_dir():
            removed += cleanup_expired_imports_in(files_root)
    return removed
