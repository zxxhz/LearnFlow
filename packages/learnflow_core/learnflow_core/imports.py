"""共享 Markdown 导入切章与确认切片逻辑（原 backend/app/services/imports.py）。

- 智能识别：按文档顶层标题层级机械切章（≥2 个 h1 按 h1 切，否则 ≥2 个 h2 按 h2 切，
  否则整文件一章）；章内更低层级标题作为大纲要点。
- 原文保留：章节内容为原文的精确切片（仅统一换行用于行号定位）。
- 纯函数，不读写数据库/文件系统/模型，供桌面与云端共同复用。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

MAX_FILES = 20
MAX_FILE_BYTES = 5 * 1024 * 1024
MD_EXTENSIONS = (".md", ".markdown", ".mdown", ".mkd")
IMPORT_FORMAT_VERSION = 1
IMPORT_TTL_SECONDS = 30 * 60


def decode_text(data: bytes) -> str:
    """中文 Windows 场景：优先 UTF-8，回退 GBK，最后替换式解码。"""
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def normalize(md: str) -> str:
    return md.replace("\r\n", "\n").replace("\r", "\n")


def safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name or "document.md")


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


@dataclass
class HeadingHit:
    level: int
    title: str
    line_start: int


def _headings(lines: list[str]) -> list[HeadingHit]:
    hits: list[HeadingHit] = []
    in_fence = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            hits.append(HeadingHit(len(m.group(1)), m.group(2).strip(), i))
    return hits


def detect_chapters(markdown: str, file_index: int, filename: str) -> list[dict]:
    """返回章节切片（0-based 行号 [start, end)）与每章的大纲要点（次级标题）。"""
    md = normalize(markdown)
    lines = md.split("\n")
    headings = _headings(lines)

    split_level = 0
    h1 = [h for h in headings if h.level == 1]
    h2 = [h for h in headings if h.level == 2]
    if len(h1) >= 2:
        split_level = 1
    elif len(h2) >= 2:
        split_level = 2

    def points_between(start: int, end: int) -> list[str]:
        return [
            h.title
            for h in headings
            if h.level == split_level + 1 and start <= h.line_start < end
        ][:8] or [
            h.title
            for h in headings
            if h.level > split_level and start <= h.line_start < end
        ][:8]

    if split_level == 0:
        title = headings[0].title if headings else filename.rsplit(".", 1)[0]
        return [
            {
                "file_index": file_index,
                "title": title,
                "start_line": 0,
                "end_line": len(lines),
                "points": [h.title for h in headings[1:]][:8],
            }
        ]

    cuts = [h for h in headings if h.level == split_level]
    chapters: list[dict] = []

    # 首个切分标题之前的内容：非空则作为首章（标题取其首个标题或文件名）
    preamble_end = cuts[0].line_start
    if any(l.strip() for l in lines[:preamble_end]):
        preamble_title = next(
            (h.title for h in headings if h.line_start < preamble_end),
            filename.rsplit(".", 1)[0],
        )
        chapters.append(
            {
                "file_index": file_index,
                "title": preamble_title,
                "start_line": 0,
                "end_line": preamble_end,
                "points": points_between(0, preamble_end),
            }
        )

    for j, cut in enumerate(cuts):
        end = cuts[j + 1].line_start if j + 1 < len(cuts) else len(lines)
        chapters.append(
            {
                "file_index": file_index,
                "title": cut.title,
                "start_line": cut.line_start,
                "end_line": end,
                "points": points_between(cut.line_start, end),
            }
        )
    return chapters


def slice_text(markdown: str, start_line: int, end_line: int) -> str:
    """精确切片（analyze 与 confirm 使用同一 normalize，行号空间一致）。"""
    lines = normalize(markdown).split("\n")
    return "\n".join(lines[start_line:end_line]).strip("\n") + "\n"


def default_import_title(names: Iterable[str]) -> str:
    name_list = list(names)
    if len(name_list) == 1:
        return name_list[0].rsplit(".", 1)[0]
    return f"导入课程（{len(name_list)} 个文件）"


def build_markdown_analysis(texts: list[str], names: list[str]) -> dict[str, Any]:
    """无模型机械切章预览（对齐桌面 ImportAnalysis DTO，不包含 import_id/有效期）。"""
    chapters: list[dict] = []
    for i, md in enumerate(texts):
        chapters.extend(detect_chapters(md, file_index=i, filename=names[i]))
    if not chapters:
        raise ValueError("未能从文件中识别出任何内容")
    return {
        "title": default_import_title(names),
        "title_from_llm": False,
        "llm_available": False,
        "files": [{"name": n} for n in names],
        "chapters": chapters,
    }


@dataclass(frozen=True)
class ImportChapterSpec:
    file_index: int
    title: str
    start_line: int
    end_line: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "file_index": self.file_index,
            "title": self.title,
            "start_line": self.start_line,
            "end_line": self.end_line,
        }


@dataclass(frozen=True)
class ImportSpec:
    title: str
    chapters: tuple[ImportChapterSpec, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "chapters": [c.as_dict() for c in self.chapters],
        }


def parse_import_spec(raw: Mapping[str, Any] | str | Any) -> ImportSpec:
    """校验并规范化确认参数；规则与桌面 ImportSpec/ImportChapterSpec 一致。"""
    import json

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"导入参数无效：{e}") from e
    if not isinstance(raw, Mapping):
        raise ValueError("导入参数无效：spec 必须是对象")

    raw_chapters = raw.get("chapters")
    if not isinstance(raw_chapters, list) or not raw_chapters:
        raise ValueError("至少需要一个章节")

    chapters: list[ImportChapterSpec] = []
    for item in raw_chapters:
        if not isinstance(item, Mapping):
            raise ValueError("导入参数无效：章节必须是对象")
        title = str(item.get("title") or "").strip()
        if not title:
            raise ValueError("章节标题为空")
        values: dict[str, int] = {}
        for field in ("file_index", "start_line", "end_line"):
            value = item.get(field)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{field} 必须是整数")
            if value < 0:
                raise ValueError(f"{field} 不能为负数")
            values[field] = value
        if values["end_line"] <= values["start_line"]:
            raise ValueError("end_line 必须大于 start_line")
        chapters.append(ImportChapterSpec(title=title, **values))

    title = str(raw.get("title") or "").strip() or "导入课程"
    return ImportSpec(title=title, chapters=tuple(chapters))


def slice_import_chapters(
    texts: list[str], spec: ImportSpec
) -> list[tuple[str, str]]:
    """按确认切片返回 [(title, markdown)]；越界/空切片抛 ValueError。"""
    out: list[tuple[str, str]] = []
    for ch in spec.chapters:
        if ch.file_index < 0 or ch.file_index >= len(texts):
            raise ValueError("章节引用的文件不存在")
        lines = normalize(texts[ch.file_index]).split("\n")
        if ch.end_line > len(lines):
            raise ValueError(f"章节「{ch.title}」切片超出文件行数")
        content = slice_text(texts[ch.file_index], ch.start_line, ch.end_line)
        if not content.strip():
            raise ValueError(f"章节「{ch.title}」内容为空")
        out.append((ch.title, content))
    return out
