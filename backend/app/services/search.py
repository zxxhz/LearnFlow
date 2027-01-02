"""全局搜索：SQLite FTS5 词法检索 + 跨模块扩展（讲义 / 批注 / 题库 / 思维导图）。

索引随 rebuild_sections 同步维护；老库首次升级时在启动时回填一次。
"""
import json
import logging
import re

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Annotation, BankQuestion, Course, Document, MindMap, QuestionBank, Section
from app.services.docparser import parse_blocks
from app.services.sections_text import load_document_markdown

logger = logging.getLogger(__name__)

# 摘要与索引清理：保留代码关键运算符与符号（*、#、()、&、->、[]、+、=、/），仅去除 Markdown 排版噪声
_FENCE_RE = re.compile(r"```[\w+-]*\s*|\s*```")
_HEADING_PREFIX_RE = re.compile(r"(?m)^#{1,6}\s+")
_QUOTE_PREFIX_RE = re.compile(r"(?m)^>\s+")
_MD_STYLE_RE = re.compile(r"\*\*|__|`|~~|\$\$?")
_WHITESPACE = re.compile(r"\s+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_OR_SPECIAL = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff+#()\[\]{}:.,;!?/\\&*]")


def _clean(text_: str) -> str:
    s = text_ or ""
    s = _FENCE_RE.sub(" ", s)
    s = _HEADING_PREFIX_RE.sub("", s)
    s = _QUOTE_PREFIX_RE.sub("", s)
    s = _MD_STYLE_RE.sub("", s)
    return _WHITESPACE.sub(" ", s).strip()


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _cjk_bigrams(term: str) -> list[str]:
    """将无空格中文长词切为重叠二元组（去重保序），用于组合词召回（如「指针内存」→ 指针/针内/内存）。"""
    cleaned = "".join(_CJK_RE.findall(term))
    if len(cleaned) < 4:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for i in range(len(cleaned) - 1):
        bg = cleaned[i : i + 2]
        if bg not in seen:
            seen.add(bg)
            out.append(bg)
    return out


def _highlight_text(text_: str, terms: list[str]) -> str:
    """用 <mark> 包裹命中词（纯文本标记，前端转义后渲染）。"""
    unique_terms = sorted({t for t in terms if t}, key=len, reverse=True)
    if not unique_terms or not text_:
        return text_
    pattern = re.compile("|".join(re.escape(t) for t in unique_terms), re.IGNORECASE)
    return pattern.sub(lambda m: f"<mark>{m.group(0)}</mark>", text_)


def _build_snippet(body: str, heading: str, terms: list[str]) -> str:
    """生成干净的摘要片段并用 <mark> 包裹完整命中词（保留代码符号，不破坏语法）。"""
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


def _body_matches_terms(body: str, terms: list[str]) -> bool:
    if not body or not terms:
        return False
    low = body.lower()
    return all(t.lower() in low for t in terms)


def _heading_matches_terms(heading: str, terms: list[str]) -> bool:
    if not heading or not terms:
        return False
    low = heading.lower()
    return any(t.lower() in low for t in terms)


def _parse_options_text(raw_options: str) -> str:
    try:
        arr = json.loads(raw_options or "[]")
        if isinstance(arr, list):
            return " ".join(str(x) for x in arr if x)
    except (json.JSONDecodeError, TypeError):
        pass
    return ""


async def ensure_fts(db: AsyncSession) -> None:
    """建虚表（幂等）。"""
    await db.execute(
        text(
            "CREATE VIRTUAL TABLE IF NOT EXISTS fts_sections USING fts5("
            "document_id UNINDEXED, section_id UNINDEXED, heading, body)"
        )
    )
    # 建表也参与调用方事务，不能在批量同步或正文编辑中途提交。


async def sync_document_fts(
    db: AsyncSession, document_id: str, blocks_text: list[tuple[str, str, str]]
) -> None:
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


def _raw_block_map_for_doc(doc: Document, sections: list[Section]) -> dict[str, str]:
    """从文档原始 markdown 提取块文本（用于修复存量 FTS 行丢失 * / # / () 的摘要展示）。"""
    try:
        blocks = parse_blocks(load_document_markdown(doc))
    except Exception:  # noqa: BLE001
        return {}
    mapping: dict[str, str] = {}
    for i, sec in enumerate(sorted(sections, key=lambda s: s.order_index)):
        if i < len(blocks):
            mapping[sec.id] = _clean(blocks[i].text)[:5000]
        elif sec.text_excerpt:
            mapping[sec.id] = _clean(sec.text_excerpt)[:5000]
    return mapping


async def _search_documents(
    db: AsyncSession, terms: list[str], limit: int, course_id: str | None = None
) -> list[dict]:
    await ensure_fts(db)
    rows: list[tuple[str, str, str, str]] = []
    seen_sections: set[str] = set()
    need_like_fallback = any(_CJK_OR_SPECIAL.search(t) for t in terms)

    # 1. FTS5 快速词法匹配（英文/数字词条）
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
                params: dict = {"q": match, "cid": course_id, "l": limit * 2}
            else:
                sql = (
                    "SELECT document_id, section_id, heading, body "
                    "FROM fts_sections WHERE fts_sections MATCH :q ORDER BY rank LIMIT :l"
                )
                params = {"q": match, "l": limit * 2}
            for r in (await db.execute(text(sql), params)).all():
                rows.append((r[0], r[1], r[2], r[3]))
                seen_sections.add(r[1])
        except Exception:  # noqa: BLE001
            pass

    # 2. LIKE 子串多词 AND 匹配（中文/符号）
    if need_like_fallback or len(rows) < limit:
        where_clauses: list[str] = []
        like_params: dict[str, object] = {"l": limit * 4}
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
        except Exception:  # noqa: BLE001
            pass

    # 3. 中文无空格组合词二元召回兜底（如「指针内存」无直接子串时，拆为 指针/针内/内存 召回）
    highlight_terms = list(terms)
    if not rows:
        all_bgs: list[str] = []
        for t in terms:
            all_bgs.extend(_cjk_bigrams(t))
        if all_bgs:
            # 过滤掉纯相邻桥接词也尽量保留高区分度：至少命中首尾各一或任意 2 个二元组
            clauses = []
            bg_params: dict[str, object] = {"l": limit * 3}
            for i, bg in enumerate(all_bgs):
                k = f"bg{i}"
                bg_params[k] = f"%{_escape_like(bg)}%"
                clauses.append(
                    f"(fts_sections.heading LIKE :{k} ESCAPE '\\' OR fts_sections.body LIKE :{k} ESCAPE '\\')"
                )
            extra_where = "AND documents.course_id = :cid" if course_id else ""
            if course_id:
                bg_params["cid"] = course_id
            sql = (
                "SELECT fts_sections.document_id, fts_sections.section_id, fts_sections.heading, fts_sections.body "
                "FROM fts_sections "
                "JOIN documents ON documents.id = fts_sections.document_id "
                f"WHERE ({' OR '.join(clauses)}) {extra_where} "
                "LIMIT :l"
            )
            scored: list[tuple[int, tuple[str, str, str, str]]] = []
            try:
                for r in (await db.execute(text(sql), bg_params)).all():
                    hay = f"{r[2]} {r[3]}"
                    hits = sum(1 for bg in all_bgs if bg in hay)
                    need_hits = 2 if len(all_bgs) >= 2 else 1
                    if hits >= need_hits:
                        scored.append((hits, (r[0], r[1], r[2], r[3])))
            except Exception:  # noqa: BLE001
                pass
            scored.sort(key=lambda x: -x[0])
            for _, row in scored[: limit * 2]:
                if row[1] not in seen_sections:
                    rows.append(row)
                    seen_sections.add(row[1])
            highlight_terms.extend(all_bgs)

    if not rows:
        return []

    doc_ids = {r[0] for r in rows}
    docs: dict[str, Document] = {
        d.id: d
        for d in (await db.scalars(select(Document).where(Document.id.in_(doc_ids)))).all()
    }
    course_ids = {d.course_id for d in docs.values()}
    courses: dict[str, Course] = {
        c.id: c
        for c in (
            await db.scalars(
                select(Course).where(Course.id.in_(course_ids), Course.status != "archived")
            )
        ).all()
    }

    # 为命中的文档加载原始 markdown 块文本，避免存量去符号 FTS 破坏代码语法
    sections_by_doc: dict[str, list[Section]] = {}
    for sec in (await db.scalars(select(Section).where(Section.document_id.in_(doc_ids)))).all():
        sections_by_doc.setdefault(sec.document_id, []).append(sec)
    raw_maps: dict[str, dict[str, str]] = {}
    for did, d in docs.items():
        if d.course_id in courses:
            raw_maps[did] = _raw_block_map_for_doc(d, sections_by_doc.get(did, []))

    body_hits: list[dict] = []
    heading_only_hits: list[dict] = []
    seen_heading_only: set[tuple[str, str]] = set()
    docs_with_body_hits: set[str] = set()

    for document_id, section_id, heading, body in rows:
        d = docs.get(document_id)
        if d is None:
            continue
        c = courses.get(d.course_id)
        if c is None:
            continue
        display_body = raw_maps.get(document_id, {}).get(section_id) or body
        is_body_hit = _body_matches_terms(display_body, terms) or _body_matches_terms(body, terms)
        if not is_body_hit and highlight_terms != terms:
            # 二元召回模式：看 body 中是否至少命中 2 个 bigram
            bgs = [t for t in highlight_terms if t not in terms]
            is_body_hit = sum(1 for bg in bgs if bg in display_body) >= min(2, len(bgs))
        clean_heading = _clean(heading)
        entry = {
            "kind": "document",
            "course_id": d.course_id,
            "course_title": c.title,
            "document_id": document_id,
            "document_title": d.title,
            "section_id": section_id,
            "heading": clean_heading,
            "title": d.title,
            "subtitle": f"{c.title} · {d.title}" + (f" · {clean_heading}" if clean_heading else ""),
            "href": f"/read/{document_id}?section={section_id}",
            "snippet": _build_snippet(display_body, heading, highlight_terms),
            "_body_hit": is_body_hit,
        }
        if is_body_hit:
            body_hits.append(entry)
            docs_with_body_hits.add(document_id)
        else:
            # 仅命中标题的块：按 (document_id, heading) 折叠为最多 1 条，不再拉出整章无关块
            hkey = (document_id, clean_heading)
            if hkey not in seen_heading_only:
                seen_heading_only.add(hkey)
                heading_only_hits.append(entry)

    # 若同一文档已有正文命中，跳过纯标题兜底重复噪声；否则保留 1 条并高亮标题
    kept_heading_hits: list[dict] = []
    for item in heading_only_hits:
        if item["document_id"] in docs_with_body_hits:
            continue
        if _heading_matches_terms(item["heading"], highlight_terms):
            item["snippet"] = _highlight_text(item["heading"], highlight_terms)
        kept_heading_hits.append(item)

    merged = body_hits + kept_heading_hits
    for item in merged:
        item.pop("_body_hit", None)
    return merged[:limit]


async def _search_annotations(
    db: AsyncSession, terms: list[str], limit: int, course_id: str | None = None
) -> list[dict]:
    conds = []
    for t in terms:
        pat = f"%{_escape_like(t)}%"
        conds.append(
            or_(
                Annotation.exact.ilike(pat, escape="\\"),
                Annotation.note.ilike(pat, escape="\\"),
            )
        )
    if not conds:
        return []
    anns = (
        await db.scalars(
            select(Annotation).where(*conds).order_by(Annotation.updated_at.desc()).limit(limit * 2)
        )
    ).all()
    if not anns:
        return []
    doc_ids = {a.document_id for a in anns}
    docs = {
        d.id: d for d in (await db.scalars(select(Document).where(Document.id.in_(doc_ids)))).all()
    }
    course_ids = {d.course_id for d in docs.values()}
    courses = {
        c.id: c
        for c in (
            await db.scalars(
                select(Course).where(Course.id.in_(course_ids), Course.status != "archived")
            )
        ).all()
    }
    out: list[dict] = []
    for a in anns:
        d = docs.get(a.document_id)
        if not d:
            continue
        if course_id and d.course_id != course_id:
            continue
        c = courses.get(d.course_id)
        if not c:
            continue
        raw = f"批注：{a.note} ｜ 原文：{a.exact}" if a.note else a.exact
        out.append(
            {
                "kind": "annotation",
                "course_id": c.id,
                "course_title": c.title,
                "document_id": d.id,
                "document_title": d.title,
                "section_id": a.section_id,
                "heading": "个人批注" if a.note else "划线高亮",
                "title": d.title,
                "subtitle": f"{c.title} · {d.title} · 批注",
                "href": f"/read/{d.id}?section={a.section_id}",
                "snippet": _build_snippet(raw, "", terms),
            }
        )
        if len(out) >= limit:
            break
    return out


async def _search_bank_questions(
    db: AsyncSession, terms: list[str], limit: int
) -> list[dict]:
    conds = []
    for t in terms:
        pat = f"%{_escape_like(t)}%"
        conds.append(
            or_(
                BankQuestion.title.ilike(pat, escape="\\"),
                BankQuestion.options.ilike(pat, escape="\\"),
                BankQuestion.explanation.ilike(pat, escape="\\"),
                BankQuestion.ai_explanation.ilike(pat, escape="\\"),
            )
        )
    if not conds:
        return []
    qs = (
        await db.scalars(
            select(BankQuestion).where(*conds).limit(limit * 2)
        )
    ).all()
    if not qs:
        return []
    bank_ids = {q.bank_id for q in qs}
    banks = {
        b.id: b
        for b in (await db.scalars(select(QuestionBank).where(QuestionBank.id.in_(bank_ids)))).all()
    }
    out: list[dict] = []
    for q in qs:
        b = banks.get(q.bank_id)
        if not b:
            continue
        hay = q.title or ""
        if not _body_matches_terms(hay, terms):
            opts = _parse_options_text(q.options)
            hay = " ".join(p for p in [q.title, opts, q.explanation, q.ai_explanation] if p)
        out.append(
            {
                "kind": "bank",
                "course_id": f"bank:{b.id}",
                "course_title": b.name,
                "document_id": "",
                "document_title": b.name,
                "section_id": q.id,
                "heading": f"第 {q.seq} 题",
                "title": b.name,
                "subtitle": f"题库 · {b.name} · 第 {q.seq} 题",
                "href": f"/bank/{b.id}",
                "snippet": _build_snippet(hay, b.name, terms),
            }
        )
        if len(out) >= limit:
            break
    return out


def _walk_mindmap_nodes(node: dict, path_titles: list[str], terms: list[str], out: list[tuple[dict, str]]) -> None:
    if not isinstance(node, dict):
        return
    title = str(node.get("title") or "")
    note = str(node.get("note") or "")
    cur_path = path_titles + ([title] if title else [])
    combined = f"{title} {note}".lower()
    if combined and all(t.lower() in combined for t in terms):
        out.append((node, " > ".join(cur_path[-3:])))
    for child in node.get("children") or []:
        _walk_mindmap_nodes(child, cur_path, terms, out)


async def _search_mindmaps(
    db: AsyncSession, terms: list[str], limit: int
) -> list[dict]:
    maps = (await db.scalars(select(MindMap).order_by(MindMap.updated_at.desc()))).all()
    out: list[dict] = []
    for m in maps:
        root = m.root if isinstance(m.root, dict) else {}
        matched_nodes: list[tuple[dict, str]] = []
        _walk_mindmap_nodes(root, [], terms, matched_nodes)
        if matched_nodes:
            for node, node_path in matched_nodes[:5]:
                nid = str(node.get("id") or "")
                note = str(node.get("note") or "")
                raw = f"{node.get('title', '')} — {note}" if note else node_path
                out.append(
                    {
                        "kind": "mindmap",
                        "course_id": f"mindmap:{m.id}",
                        "course_title": m.title,
                        "document_id": "",
                        "document_title": m.title,
                        "section_id": nid or m.id,
                        "heading": node_path,
                        "title": m.title,
                        "subtitle": f"思维导图 · {m.title}",
                        "href": f"/mindmap/{m.id}" + (f"?node={nid}" if nid else ""),
                        "snippet": _build_snippet(raw, m.title, terms),
                    }
                )
                if len(out) >= limit:
                    return out
        else:
            meta = f"{m.title} {m.topic or ''}"
            if all(t.lower() in meta.lower() for t in terms):
                out.append(
                    {
                        "kind": "mindmap",
                        "course_id": f"mindmap:{m.id}",
                        "course_title": m.title,
                        "document_id": "",
                        "document_title": m.title,
                        "section_id": m.id,
                        "heading": m.title,
                        "title": m.title,
                        "subtitle": f"思维导图 · {m.title}",
                        "href": f"/mindmap/{m.id}",
                        "snippet": _build_snippet(meta, m.title, terms),
                    }
                )
                if len(out) >= limit:
                    return out
    return out


async def search(
    db: AsyncSession,
    query: str,
    limit: int = 30,
    course_id: str | None = None,
    kind: str | None = None,
) -> list[dict]:
    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    if not terms:
        return []

    want = (kind or "").strip().lower()
    if want == "document":
        return await _search_documents(db, terms, limit, course_id=course_id)
    if want == "annotation":
        return await _search_annotations(db, terms, limit, course_id=course_id)
    if want == "bank":
        return await _search_bank_questions(db, terms, limit)
    if want == "mindmap":
        return await _search_mindmaps(db, terms, limit)

    # 全域检索：各模块均衡召回后合并
    doc_hits = await _search_documents(db, terms, limit, course_id=course_id)
    if course_id:
        ann_hits = await _search_annotations(db, terms, min(15, limit), course_id=course_id)
        return (doc_hits + ann_hits)[:limit]

    ann_hits = await _search_annotations(db, terms, 12)
    bank_hits = await _search_bank_questions(db, terms, 12)
    map_hits = await _search_mindmaps(db, terms, 10)
    return (doc_hits[:20] + ann_hits + bank_hits + map_hits)[: max(limit, 40)]
