"""云端章节高亮对比（对齐桌面 documents.compare_highlights 口径）。

优先复用云端生成模型写入 task_steps.meta_json 的 highlights（现有云端模型链路产物），
缺失或不足时按桌面相同规则从正文加粗/避坑语句兜底提炼，再与用户手动划线对比。
"""
from __future__ import annotations

import html
import json
import re
from typing import Any, Mapping, Optional, Sequence

from markdown_it import MarkdownIt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.docparser import parse_blocks

_md = MarkdownIt("js-default")

CONTEXT_CHARS = 32
MAX_AUTO_HIGHLIGHTS = 6
MIN_AUTO_HIGHLIGHTS = 3


def get_block_plain_text(raw: str) -> str:
    h = _md.render(raw)
    plain = html.unescape(re.sub(r"<[^>]+>", "", h))
    return plain.strip()


def clean_highlight_text(text: str) -> str:
    t = re.sub(r"[*_`#~]", "", text)
    t = t.strip(" \t\r\n\"'“”‘’")
    return re.sub(r"\s+", " ", t)


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"([。！？!?\n]+)", text)
    res: list[str] = []
    for i in range(0, len(parts) - 1, 2):
        s = (parts[i] + parts[i + 1]).strip()
        if s:
            res.append(s)
    if len(parts) % 2 == 1 and parts[-1].strip():
        res.append(parts[-1].strip())
    return res


def extract_fallback_candidates(blocks: Sequence[Any]) -> list[tuple[str, str, str]]:
    candidates: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for b in blocks:
        if b.block_type not in ("paragraph", "quote", "list"):
            continue
        plain = get_block_plain_text(b.raw)
        if not plain:
            continue
        bolds = re.findall(r"\*\*([^*]+)\*\*", b.raw)
        for bold in bolds:
            clean = clean_highlight_text(bold)
            if len(clean) >= 8 and clean in plain and clean not in seen:
                note = (
                    "避坑要害"
                    if any(w in clean or w in b.raw for w in ("⚠️", "避坑", "不要", "禁止", "切记"))
                    else "重点提炼"
                )
                color = "pink" if note == "避坑要害" else "yellow"
                candidates.append((clean, note, color))
                seen.add(clean)
            elif 3 <= len(clean) < 8:
                for s in _split_sentences(plain):
                    s_clean = clean_highlight_text(s)
                    if clean in s_clean and 10 <= len(s_clean) <= 60 and s_clean not in seen:
                        candidates.append((s_clean, "核心概念", "yellow"))
                        seen.add(s_clean)
                        break
        if any(w in b.raw for w in ("⚠️", "避坑", "切记", "注意", "黄金法则")):
            for s in _split_sentences(plain):
                s_clean = clean_highlight_text(s)
                if (
                    any(k in s_clean for k in ("切记", "不要", "禁止", "避免", "未定义", "必须", "法则"))
                    and 8 <= len(s_clean) <= 80
                    and s_clean not in seen
                ):
                    candidates.append((s_clean, "避坑要害", "pink"))
                    seen.add(s_clean)
    return candidates


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _utf16_offset(text: str, i: int) -> int:
    return _utf16_len(text[:i])


def _normalize_meta_highlights(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            return []
    if not isinstance(raw, dict):
        return []
    items = raw.get("highlights")
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        exact = str(it.get("exact") or "").strip()
        if not exact:
            continue
        out.append(
            {
                "exact": exact,
                "note": str(it.get("note") or "重点提炼"),
                "color": str(it.get("color") or "yellow"),
            }
        )
    return out


def find_candidate_anchors(
    sections: Sequence[Mapping[str, Any]],
    raw_markdown: str,
    meta_highlights: Optional[list[dict[str, str]]] = None,
) -> list[dict[str, Any]]:
    if not sections or not raw_markdown.strip():
        return []
    parsed_blocks = parse_blocks(raw_markdown)
    block_map = {
        str(s["id"]): parsed_blocks[int(s["order_index"])]
        for s in sections
        if int(s["order_index"]) < len(parsed_blocks)
    }
    plain_map = {
        sid: get_block_plain_text(b.raw) for sid, b in block_map.items()
    }
    candidates: list[tuple[str, str, str]] = []
    for it in meta_highlights or []:
        clean = clean_highlight_text(str(it.get("exact") or ""))
        if clean:
            color = it.get("color") if it.get("color") in ("yellow", "green", "blue", "pink") else "yellow"
            candidates.append((clean, str(it.get("note") or "重点提炼"), color))
    if len(candidates) < MIN_AUTO_HIGHLIGHTS:
        for fb in extract_fallback_candidates(parsed_blocks):
            if not any(c[0] == fb[0] for c in candidates):
                candidates.append(fb)

    occupied_ranges: dict[str, list[tuple[int, int]]] = {
        str(s["id"]): [] for s in sections
    }
    anchored_results: list[dict[str, Any]] = []
    candidate_sections = [
        s
        for s in sections
        if str(s["id"]) in plain_map and s.get("block_type") in ("paragraph", "quote", "list")
    ]
    if not candidate_sections:
        candidate_sections = [s for s in sections if str(s["id"]) in plain_map]

    for exact_text, note, color in candidates:
        if len(anchored_results) >= MAX_AUTO_HIGHLIGHTS:
            break
        if len(exact_text) < 6 or len(exact_text) > 120:
            continue
        for sec in candidate_sections:
            sid = str(sec["id"])
            plain = plain_map.get(sid, "")
            idx = plain.find(exact_text)
            if idx < 0:
                continue
            end_idx = idx + len(exact_text)
            if any(
                max(idx, o_start) < min(end_idx, o_end)
                for o_start, o_end in occupied_ranges[sid]
            ):
                continue
            prefix = plain[max(0, idx - CONTEXT_CHARS) : idx]
            suffix = plain[end_idx : end_idx + CONTEXT_CHARS]
            anchored_results.append(
                {
                    "section_id": sid,
                    "exact": exact_text,
                    "prefix": prefix,
                    "suffix": suffix,
                    "start_offset": _utf16_offset(plain, idx),
                    "end_offset": _utf16_offset(plain, end_idx),
                    "note": note,
                    "color": color,
                }
            )
            occupied_ranges[sid].append((idx, end_idx))
            break

    if len(anchored_results) == 0 and len(candidates) >= MIN_AUTO_HIGHLIGHTS:
        for fb in extract_fallback_candidates(parsed_blocks):
            if len(anchored_results) >= MAX_AUTO_HIGHLIGHTS:
                break
            if any(c[0] == fb[0] for c in candidates):
                continue
            candidates.append(fb)
            exact_text, note, color = fb
            if len(exact_text) < 6 or len(exact_text) > 120:
                continue
            for sec in candidate_sections:
                sid = str(sec["id"])
                plain = plain_map.get(sid, "")
                idx = plain.find(exact_text)
                if idx < 0:
                    continue
                end_idx = idx + len(exact_text)
                if any(
                    max(idx, o_start) < min(end_idx, o_end)
                    for o_start, o_end in occupied_ranges[sid]
                ):
                    continue
                prefix = plain[max(0, idx - CONTEXT_CHARS) : idx]
                suffix = plain[end_idx : end_idx + CONTEXT_CHARS]
                anchored_results.append(
                    {
                        "section_id": sid,
                        "exact": exact_text,
                        "prefix": prefix,
                        "suffix": suffix,
                        "start_offset": _utf16_offset(plain, idx),
                        "end_offset": _utf16_offset(plain, end_idx),
                        "note": note,
                        "color": color,
                    }
                )
                occupied_ranges[sid].append((idx, end_idx))
                break
    return anchored_results


async def load_model_highlights(
    db: AsyncSession, document_id: str
) -> list[dict[str, str]]:
    """读取云端生成任务最近一次成功提交时模型给出的 highlights 元数据。"""
    row = (
        await db.execute(
            text(
                "SELECT meta_json FROM task_steps "
                "WHERE document_id = :did AND status = 'done' "
                "AND meta_json IS NOT NULL AND meta_json != '' "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1"
            ),
            {"did": document_id},
        )
    ).first()
    if row is None:
        return []
    return _normalize_meta_highlights(row[0])


async def compare_document_highlights(
    db: AsyncSession, document_id: str, markdown: str
) -> dict[str, Any]:
    sections = list(
        (
            await db.execute(
                text(
                    "SELECT id, order_index, block_type FROM sections "
                    "WHERE document_id = :did ORDER BY order_index ASC"
                ),
                {"did": document_id},
            )
        )
        .mappings()
        .all()
    )
    meta_highlights = await load_model_highlights(db, document_id)
    candidates_raw = find_candidate_anchors(sections, markdown, meta_highlights)

    user_anns = list(
        (
            await db.execute(
                text(
                    "SELECT section_id, exact, start_offset, end_offset "
                    "FROM annotations WHERE document_id = :did AND status = 'active'"
                ),
                {"did": document_id},
            )
        )
        .mappings()
        .all()
    )
    candidates: list[dict[str, Any]] = []
    for c in candidates_raw:
        is_matched = False
        for u in user_anns:
            if str(u.get("section_id") or "") != str(c["section_id"]):
                continue
            c_start, c_end = int(c["start_offset"]), int(c["end_offset"])
            u_start, u_end = int(u.get("start_offset") or 0), int(u.get("end_offset") or 0)
            u_exact = str(u.get("exact") or "")
            if (
                max(c_start, u_start) < min(c_end, u_end)
                or c["exact"] in u_exact
                or (u_exact and u_exact in c["exact"])
            ):
                is_matched = True
                break
        candidates.append(
            {
                "section_id": c["section_id"],
                "exact": c["exact"],
                "prefix": c["prefix"],
                "suffix": c["suffix"],
                "start_offset": c["start_offset"],
                "end_offset": c["end_offset"],
                "note": c["note"],
                "color": c["color"],
                "is_matched": is_matched,
            }
        )

    user_count = len(user_anns)
    ai_count = len(candidates)
    matched_count = sum(1 for c in candidates if c["is_matched"])
    missed_count = ai_count - matched_count
    if user_count == 0:
        summary = (
            f"你尚未在本章手动划线。AI 提炼出 {ai_count} 处核心概念与避坑要害，"
            "建议在阅读中自主标出重点，或点击下方采纳。"
        )
    elif missed_count == 0:
        summary = f"太棒了！你标出的 {user_count} 处重点已完全覆盖 AI 识别的 {ai_count} 处核心要害！"
    else:
        summary = (
            f"本章你标出了 {user_count} 处重点，与核心要害重合 {matched_count} 处；"
            f"AI 建议额外关注 {missed_count} 处关键点。"
        )
    return {
        "user_highlight_count": user_count,
        "ai_candidate_count": ai_count,
        "matched_count": matched_count,
        "missed_count": missed_count,
        "summary": summary,
        "candidates": candidates,
    }


__all__ = [
    "compare_document_highlights",
    "find_candidate_anchors",
    "load_model_highlights",
]
