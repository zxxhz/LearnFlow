"""课程生成共享解析与用量估算（纯函数，不依赖桌面或云端模块）。

桌面端与云端共用同一套模型输出解析规则：
- 大纲 JSON 提取与字段清洗；
- 章节输出 ``<LEARNFLOW_META>`` 元数据切分（与桌面
  ``app/services/generation/knowledge.py`` 同口径）；
- 无 usage 返回时的保守 token 估算（仅在记录用量时标注为估算）。
"""
from __future__ import annotations

import json
import re
from typing import Any

META_SEPARATOR = "<LEARNFLOW_META>"

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(.+?)```", re.DOTALL)


def extract_json(raw: str) -> Any:
    """从模型输出中尽力提取 JSON：代码块 → 首尾括号截取（含尾逗号清理兜底）。"""
    raw = (raw or "").strip()

    def _loads(candidate: str) -> Any:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            cleaned = re.sub(r",\s*([}\]])", r"\1", candidate)
            return json.loads(cleaned)

    for match in _JSON_BLOCK_RE.finditer(raw):
        candidate = match.group(1).strip()
        try:
            return _loads(candidate)
        except json.JSONDecodeError:
            continue
    start = min(
        (i for i in (raw.find("{"), raw.find("[")) if i >= 0),
        default=-1,
    )
    if start >= 0:
        end = max(raw.rfind("}"), raw.rfind("]"))
        if end > start:
            return _loads(raw[start : end + 1])
    return _loads(raw)


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def parse_outline_payload(data: Any) -> tuple[str, list[dict[str, Any]]]:
    """校验并清洗大纲 JSON：返回 (课程标题, [{index,title,points}])。"""
    if not isinstance(data, dict):
        raise ValueError("大纲输出必须是 JSON 对象")
    title = _clean_str(data.get("title"))
    chapters_raw = data.get("chapters")
    if not isinstance(chapters_raw, list) or not chapters_raw:
        raise ValueError("大纲章节不能为空")
    chapters: list[dict[str, Any]] = []
    for idx, item in enumerate(chapters_raw):
        if not isinstance(item, dict):
            raise ValueError("大纲章节格式错误")
        ch_title = _clean_str(item.get("title"))
        if not ch_title:
            raise ValueError("大纲章节标题不能为空")
        points_raw = item.get("points")
        points: list[str] = []
        if isinstance(points_raw, list):
            for point in points_raw:
                text = _clean_str(point)
                if text:
                    points.append(text)
        chapters.append({"index": idx + 1, "title": ch_title, "points": points})
    return title, chapters


def _clean_meta_dict(meta_raw: Any) -> dict[str, Any] | None:
    if not isinstance(meta_raw, dict):
        return None
    summary = _clean_str(meta_raw.get("summary"))
    knowledge_points: list[dict[str, str]] = []
    raw_kps = meta_raw.get("knowledge_points")
    if isinstance(raw_kps, list):
        for item in raw_kps:
            if not isinstance(item, dict):
                continue
            kp_title = _clean_str(item.get("title"))
            if not kp_title:
                continue
            knowledge_points.append(
                {
                    "title": kp_title,
                    "summary": _clean_str(item.get("summary")),
                    "heading": _clean_str(item.get("heading")),
                }
            )
    highlights: list[dict[str, Any]] = []
    raw_highlights = meta_raw.get("highlights")
    if isinstance(raw_highlights, list):
        for item in raw_highlights:
            if not isinstance(item, dict):
                continue
            exact = _clean_str(item.get("exact"))
            if not exact:
                continue
            note = item.get("note")
            highlights.append(
                {
                    "exact": exact,
                    "note": "重点提炼" if note is None else _clean_str(note),
                    "color": _clean_str(item.get("color")) or "yellow",
                }
            )
    return {
        "summary": summary,
        "knowledge_points": knowledge_points,
        "highlights": highlights,
    }


def parse_chapter_output(raw: str) -> tuple[str, dict[str, Any] | None]:
    """返回 (正文 markdown, 元数据|None)。元数据解析失败不致命。"""
    text = raw or ""
    if META_SEPARATOR not in text:
        return text.strip(), None
    body, meta_part = text.rsplit(META_SEPARATOR, 1)
    meta_part = meta_part.strip()
    try:
        meta = _clean_meta_dict(extract_json(meta_part))
    except Exception:  # noqa: BLE001
        meta = None
    return body.strip(), meta


def estimate_tokens(text: str) -> int:
    """保守 token 估算：约 4 字符 1 token（中文实际更高，仅用于无 usage 时的标注估算）。"""
    value = str(text or "")
    if not value:
        return 0
    return max(1, (len(value) + 3) // 4)


def estimate_prompt_tokens(messages: list[dict[str, Any]]) -> int:
    """估算 OpenAI 兼容 messages 的输入 token（无 usage 返回时使用）。"""
    total = 0
    for message in messages or []:
        if not isinstance(message, dict):
            total += estimate_tokens(str(message))
            continue
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "image_url":
                        total += 256
                    else:
                        total += estimate_tokens(str(part.get("text") or ""))
                else:
                    total += estimate_tokens(str(part))
        else:
            total += estimate_tokens(str(content or ""))
    return max(1, total) if messages else 0


__all__ = [
    "META_SEPARATOR",
    "estimate_prompt_tokens",
    "estimate_tokens",
    "extract_json",
    "parse_chapter_output",
    "parse_outline_payload",
]
