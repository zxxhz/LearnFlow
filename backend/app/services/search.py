"""全局搜索：SQLite FTS5 词法检索（非向量方案，符合 PRD 非目标 4 的边界）。

索引随 rebuild_sections 同步维护；老库首次升级时在启动时回填一次。
"""
import json
import logging
import re

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Course, Document, Section
from app.services.docparser import parse_blocks
from app.services.sections_text import load_document_markdown

logger = logging.getLogger(__name__)

_MD_NOISE = re.compile(r"[*_`>#\[\]()!]|```[\w]*\n?|\$\$?")
_WHITESPACE = re.compile(r"\s+")
_CJK_OR_SPECIAL = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff+#()\[\]{}:.,;!?/\\]")


def _clean(text_: str) -> str:
    return _WHITESPACE.sub(" ", _MD_NOISE.sub(" ", text_ or "")).strip()


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_snippet(body: str, heading: str, terms: list[str]) -> str:
    """生成干净的摘要片段并用 <mark> 包裹完整命中词（纯文本标记，前端转义后渲染）。"""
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
        snippet = cleaned[:120] + ("…" if len(cleaned) > 120 else "")
    else:
        start = max(0, first_pos - 60)
        end = min(len(cleaned), first_pos + 60)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(cleaned) else ""
        snippet = f"{prefix}{cleaned[start:end]}{suffix}"

    # 按长度降序编译正则，避免短词先切开长词；先占位防嵌套 <mark>
    unique_terms = sorted({t for t in terms if t}, key=len, reverse=True)
    if not unique_terms:
        return snippet
    pattern = re.compile("|".join(re.escape(t) for t in unique_terms), re.IGNORECASE)
    return pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", snippet)


async def ensure_fts(db: AsyncSession) -> None:
    """建虚表（幂等）。"""
    await db.execute(
        text(
            "CREATE VIRTUAL TABLE IF NOT EXISTS fts_sections USING fts5("
            "document_id UNINDEXED, section_id UNINDEXED, heading, body)"
        )
    )
    await db.commit()


async def sync_document_fts(db: AsyncSession, document_id: str, blocks_text: list[tuple[str, str, str]]) -> None:
    """把某文档的 (section_id, heading, body) 列表整体替换进 FTS。"""
    await db.execute(text("DELETE FROM fts_sections WHERE document_id = :d"), {"d": document_id})
    for sid, heading, body in blocks_text:
        await db.execute(
            text("INSERT INTO fts_sections (document_id, section_id, heading, body) VALUES (:d, :s, :h, :b)"),
            {"d": document_id, "s": sid, "h": heading, "b": body},
        )


async def reindex_document(db: AsyncSession, document: Document) -> None:
    """从正文文件重建该文档的 FTS 行（与 Section.order_index 对齐）。"""
    blocks = parse_blocks(load_document_markdown(document))
    bodies = [_clean(b.text)[:5000] for b in blocks]
    sections = (
        await db.scalars(
            select(Section).where(Section.document_id == document.id).order_by(Section.order_index)
        )
    ).all()
    payload = []
    for i, sec in enumerate(sections):
        body = bodies[i] if i < len(bodies) else _clean(sec.text_excerpt)[:5000]
        try:
            path = json.loads(sec.heading_path or "[]")
        except json.JSONDecodeError:
            path = []
        payload.append((sec.id, " > ".join(path[-3:]), body))
    await sync_document_fts(db, document.id, payload)


async def backfill_fts(db: AsyncSession) -> None:
    """老库升级回填 + 失配自愈：FTS 为空、或 FTS 行数与 sections 行数不一致时，全量重建一次。"""
    await ensure_fts(db)
    try:
        fts_count = (await db.execute(text("SELECT count(*) FROM fts_sections"))).scalar() or 0
    except Exception:  # noqa: BLE001 虚表损坏等：按空索引处理，走全量重建
        fts_count = 0
    need_rebuild = fts_count == 0
    if not need_rebuild:
        try:
            sections_count = (
                await db.execute(text("SELECT count(*) FROM sections"))
            ).scalar() or 0
            if sections_count != fts_count:
                # 失配自愈：章节被清理/文档删除时 FTS 行未同步（虚表无外键约束），按行数差检测
                logger.warning("FTS 行数(%s)与 sections 行数(%s)不一致，触发全量重建", fts_count, sections_count)
                need_rebuild = True
        except Exception:  # noqa: BLE001 统计失败不阻塞启动
            logger.warning("FTS 失配自检失败，跳过本次自愈检查")
    if not need_rebuild:
        return
    docs = (await db.scalars(select(Document).where(Document.status == "done"))).all()
    for d in docs:
        try:
            await reindex_document(db, d)
        except Exception:  # noqa: BLE001 文件缺失等
            logger.warning("FTS 回填失败（跳过）：%s", d.id)
    await db.commit()


async def search(
    db: AsyncSession, query: str, limit: int = 30, course_id: str | None = None
) -> list[dict]:
    await ensure_fts(db)
    # 词法检索：按空白拆分多词 AND
    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    if not terms:
        return []

    rows: list[tuple[str, str, str, str]] = []
    seen_sections: set[str] = set()
    need_like_fallback = any(_CJK_OR_SPECIAL.search(t) for t in terms)

    # 1. 先走 FTS5 匹配（英文/数字词条速度快，按 rank 排序）
    if not need_like_fallback:
        match = " AND ".join('"%s"' % t.replace('"', '""') for t in terms)
        try:
            if course_id:
                sql = (
                    "SELECT fts_sections.document_id, fts_sections.section_id, fts_sections.heading, fts_sections.body "
                    "FROM fts_sections "
                    "JOIN documents ON documents.id = fts_sections.document_id "
                    "WHERE fts_sections MATCH :q AND documents.course_id = :cid "
                    "ORDER BY fts_sections.rank LIMIT :l"
                )
                params: dict = {"q": match, "cid": course_id, "l": limit}
            else:
                sql = (
                    "SELECT document_id, section_id, heading, body "
                    "FROM fts_sections WHERE fts_sections MATCH :q ORDER BY rank LIMIT :l"
                )
                params = {"q": match, "l": limit}
            for r in (await db.execute(text(sql), params)).all():
                rows.append((r[0], r[1], r[2], r[3]))
                seen_sections.add(r[1])
        except Exception:  # noqa: BLE001 语法不支持等
            pass

    # 2. 对中文/特殊符号（如 C++、O(n)）或 FTS 结果不足时补充 LIKE 子串多词 AND 匹配
    if need_like_fallback or len(rows) < limit:
        where_clauses: list[str] = []
        like_params: dict[str, object] = {"l": limit * 2}
        for i, t in enumerate(terms):
            pkey = f"t{i}"
            like_params[pkey] = f"%{_escape_like(t)}%"
            where_clauses.append(
                f"(fts_sections.heading LIKE :{pkey} ESCAPE '\\' OR fts_sections.body LIKE :{pkey} ESCAPE '\\')"
            )
        if course_id:
            where_clauses.append("documents.course_id = :cid")
            like_params["cid"] = course_id
        sql = (
            "SELECT fts_sections.document_id, fts_sections.section_id, fts_sections.heading, fts_sections.body "
            "FROM fts_sections "
            "JOIN documents ON documents.id = fts_sections.document_id "
            f"WHERE {' AND '.join(where_clauses)} "
            "LIMIT :l"
        )
        try:
            for r in (await db.execute(text(sql), like_params)).all():
                if r[1] in seen_sections:
                    continue
                rows.append((r[0], r[1], r[2], r[3]))
                seen_sections.add(r[1])
                if len(rows) >= limit:
                    break
        except Exception:  # noqa: BLE001
            pass

    # 只加载命中的文档与课程；已归档课程的命中直接丢弃
    doc_ids = {r[0] for r in rows}
    docs: dict[str, Document] = {}
    if doc_ids:
        docs = {
            d.id: d
            for d in (
                await db.scalars(select(Document).where(Document.id.in_(doc_ids)))
            ).all()
        }
    course_ids = {d.course_id for d in docs.values()}
    courses: dict[str, Course] = {}
    if course_ids:
        courses = {
            c.id: c
            for c in (
                await db.scalars(
                    select(Course).where(
                        Course.id.in_(course_ids), Course.status != "archived"
                    )
                )
            ).all()
        }
    results = []
    for document_id, section_id, heading, body in rows:
        d = docs.get(document_id)
        if d is None:
            continue
        c = courses.get(d.course_id)
        if c is None:
            continue  # 课程已归档或缺失，不出现在搜索结果
        results.append(
            {
                "course_id": d.course_id,
                "course_title": c.title if c else "",
                "document_id": document_id,
                "document_title": d.title,
                "section_id": section_id,
                "heading": _clean(heading),
                "snippet": _build_snippet(body, heading, terms),
            }
        )
    return results
