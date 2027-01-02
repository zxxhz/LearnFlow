"""共享题库纯逻辑（批次 3 第二轮）：文件解析、判分、答案归一化与 AI 提示词辅助。

从桌面 services/bank.py 成熟规则迁移；不导入 app.* 或 server.*，不访问数据库。
"""
from __future__ import annotations

import csv
import json
import logging
import re
from io import BytesIO, StringIO
from typing import Any

from pydantic import BaseModel

logger = logging.getLogger("learnflow_core.bank")

# 题型（对齐桌面 models/bank.py）
QUESTION_SINGLE = "single"
QUESTION_MULTI = "multi"
QUESTION_JUDGE = "judge"
QUESTION_ESSAY = "essay"
JUDGE_OPTIONS = [("A", "正确"), ("B", "错误")]

BANK_EXTENSIONS = (
    ".xls",
    ".xlsx",
    ".csv",
    ".json",
    ".md",
    ".markdown",
    ".txt",
    ".pdf",
)
MAX_BANK_BYTES = 20 * 1024 * 1024

# 表格列位（0 起）
COL_TYPE = 0
COL_TITLE = 1
COL_OPT_A = 2
COL_OPT_H = 9
COL_ANSWER = 10
COL_EXPLANATION = 12
COL_DIFFICULTY = 13
N_COLS = 14  # 只读前 14 列（第 15 列存在于错题表，原题库无）

TYPE_MAP = {
    "单选题": QUESTION_SINGLE,
    "单选": QUESTION_SINGLE,
    "多选题": QUESTION_MULTI,
    "多选": QUESTION_MULTI,
    "判断题": QUESTION_JUDGE,
    "判断": QUESTION_JUDGE,
    "简答题": QUESTION_ESSAY,
    "简答": QUESTION_ESSAY,
    "主观题": QUESTION_ESSAY,
    "不确定": QUESTION_ESSAY,
}

_QTYPE_SYNONYMS = {
    "single": QUESTION_SINGLE,
    "single_choice": QUESTION_SINGLE,
    "single-choice": QUESTION_SINGLE,
    "单选": QUESTION_SINGLE,
    "单选题": QUESTION_SINGLE,
    "单项选择题": QUESTION_SINGLE,
    "multi": QUESTION_MULTI,
    "multiple": QUESTION_MULTI,
    "multiple_choice": QUESTION_MULTI,
    "multiple-choice": QUESTION_MULTI,
    "多选": QUESTION_MULTI,
    "多选题": QUESTION_MULTI,
    "多项选择题": QUESTION_MULTI,
    "judge": QUESTION_JUDGE,
    "true_false": QUESTION_JUDGE,
    "true-false": QUESTION_JUDGE,
    "boolean": QUESTION_JUDGE,
    "判断": QUESTION_JUDGE,
    "判断题": QUESTION_JUDGE,
    "essay": QUESTION_ESSAY,
    "short_answer": QUESTION_ESSAY,
    "short-answer": QUESTION_ESSAY,
    "subjective": QUESTION_ESSAY,
    "concept": QUESTION_ESSAY,
    "简答": QUESTION_ESSAY,
    "简答题": QUESTION_ESSAY,
    "主观题": QUESTION_ESSAY,
    "fill": QUESTION_ESSAY,
    "fill_blank": QUESTION_ESSAY,
    "fill-blank": QUESTION_ESSAY,
    "blank": QUESTION_ESSAY,
    "填空": QUESTION_ESSAY,
    "填空题": QUESTION_ESSAY,
    "不确定": QUESTION_ESSAY,
}

_JUDGE_TRUE = {"正确", "对", "√", "是", "A", "a", "T", "TRUE", "true"}
_JUDGE_FALSE = {"错误", "错", "×", "x", "X", "B", "b", "否", "F", "FALSE", "false"}

# 题干配图约束（v0.6.0）：最多 5 张，单张 data URL ≤ 2,000,000 字符
MAX_BANK_IMAGES = 5
MAX_BANK_IMAGE_DATA_URL_LENGTH = 2_000_000
_BANK_IMAGE_DATA_URL_RE = re.compile(
    r"^data:image/(?:jpeg|png|webp|gif);base64,.+$", re.IGNORECASE | re.DOTALL
)


class BankParseError(ValueError):
    """题库文件无法解析（格式不符 / 空文件等），API 层转 400。"""


def validate_question_images(images: list[str] | None) -> list[str]:
    """校验题干配图 data URL 数组（最多 5 张、单张限长、仅允许图片 data URL）。

    不合法抛 ValueError（schema 校验统一转 400；JSON 导入由调用方转 skipped）。
    """
    if images is None:
        return []
    if not isinstance(images, list):
        raise ValueError("images 必须是图片 data URL 数组")
    if len(images) > MAX_BANK_IMAGES:
        raise ValueError(f"题目配图最多 {MAX_BANK_IMAGES} 张")
    cleaned: list[str] = []
    for idx, item in enumerate(images, 1):
        if not isinstance(item, str) or not item:
            raise ValueError(f"第 {idx} 张配图格式无效")
        if len(item) > MAX_BANK_IMAGE_DATA_URL_LENGTH:
            raise ValueError(
                f"第 {idx} 张配图过大（上限 {MAX_BANK_IMAGE_DATA_URL_LENGTH} 字符），请压缩后再上传"
            )
        if not _BANK_IMAGE_DATA_URL_RE.match(item):
            raise ValueError(
                f"第 {idx} 张配图仅支持 data:image/(jpeg|png|webp|gif);base64 格式"
            )
        cleaned.append(item)
    return cleaned


def parse_question_images(raw: object) -> list[str]:
    """解析落库的 images JSON 字段为 data URL 数组；损坏/非法一律按空数组。"""
    if isinstance(raw, list):
        val = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
        except Exception:  # noqa: BLE001
            return []
    else:
        return []
    if not isinstance(val, list):
        return []
    out: list[str] = []
    for item in val:
        if (
            isinstance(item, str)
            and len(item) <= MAX_BANK_IMAGE_DATA_URL_LENGTH
            and _BANK_IMAGE_DATA_URL_RE.match(item)
        ):
            out.append(item)
        if len(out) >= MAX_BANK_IMAGES:
            break
    return out


def _clean(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).replace("\xa0", " ").replace("&nbsp;", " ").strip()


def _iter_rows(data: bytes, filename: str):
    """按行产出前 14 列原始单元格；跳过首行表头。

    损坏/伪装的表格文件（扩展名对但内容不是表格）统一包装成 BankParseError，
    API 层转 400，而不是把 xlrd/openpyxl 的原始异常漏成 500。
    """
    name = filename.lower()
    if name.endswith(".xls"):
        import xlrd

        try:
            sh = xlrd.open_workbook(file_contents=data, on_demand=True).sheet_by_index(0)
            for r in range(1, sh.nrows):
                yield r + 1, [sh.cell_value(r, c) for c in range(min(N_COLS, sh.ncols))]
        except BankParseError:
            raise
        except Exception as e:
            raise BankParseError(f"题库文件无法解析（{e}）：请确认是有效的 .xls 表格") from e
    elif name.endswith(".xlsx"):
        try:
            from openpyxl import load_workbook
        except ImportError:
            load_workbook = None  # type: ignore[assignment]
        if load_workbook is None:
            # 服务镜像未装 openpyxl 时的标准库降级读取（共享字符串 + 首张工作表）
            import zipfile
            import xml.etree.ElementTree as ET

            try:
                with zipfile.ZipFile(BytesIO(data)) as zf:
                    names = set(zf.namelist())
                    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
                    shared: list[str] = []
                    if "xl/sharedStrings.xml" in names:
                        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                        for si in root.iter(f"{ns}si"):
                            shared.append("".join(t.text or "" for t in si.iter(f"{ns}t")))
                    sheets = sorted(
                        n for n in names
                        if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
                    )
                    if not sheets:
                        raise ValueError("工作簿缺少工作表")
                    root = ET.fromstring(zf.read(sheets[0]))
                    rows_out: list[list[Any]] = []
                    for row in root.iter(f"{ns}row"):
                        slots: list[Any] = [""] * N_COLS
                        for cell in row.findall(f"{ns}c"):
                            ref = str(cell.get("r") or "")
                            letters = re.match(r"[A-Z]+", ref)
                            col = 0
                            if letters:
                                for ch in letters.group(0):
                                    col = col * 26 + (ord(ch) - 64)
                                col -= 1
                            if col < 0 or col >= N_COLS:
                                continue
                            ctype = cell.get("t") or ""
                            if ctype == "inlineStr":
                                val = "".join(
                                    t.text or "" for t in cell.iter(f"{ns}t")
                                )
                            else:
                                v = cell.find(f"{ns}v")
                                raw_v = v.text if v is not None else ""
                                if ctype == "s":
                                    try:
                                        val = shared[int(raw_v or 0)]
                                    except (ValueError, IndexError):
                                        val = ""
                                else:
                                    val = raw_v or ""
                            slots[col] = val
                        rows_out.append(slots)
                    for rno, row in enumerate(rows_out[1:], start=2):
                        yield rno, row
            except BankParseError:
                raise
            except Exception as e:  # noqa: BLE001
                raise BankParseError(
                    f"题库文件无法解析（{e}）：请确认是有效的 .xlsx 表格"
                ) from e
            return
        wb = None
        try:
            wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
            ws = wb[wb.sheetnames[0]]
            rows = ws.iter_rows(values_only=True)
            next(rows, None)  # 表头
            for rno, row in enumerate(rows, start=2):
                yield rno, list(row[:N_COLS])
        except BankParseError:
            raise
        except Exception as e:  # noqa: BLE001
            raise BankParseError(f"题库文件无法解析（{e}）：请确认是有效的 .xlsx 表格") from e
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass
    else:
        raise BankParseError("不支持的题库文件格式，请使用 .xls/.xlsx/.csv/.json/.md/.txt/.pdf")


def normalize_answer(
    qtype: str, raw: str, excel_row: int, *, allow_empty: bool = False
) -> str:
    """答案归一化：single/judge → 单字母；multi → 排序去重大写字母串；essay → 原文。

    兼容中文题库常见的全角逗号「，」、顿号「、」与尾点「A.」写法，以及多选连写 "ABCD"。
    allow_empty=True（题库 JSON 允许缺答案先入库，后续 AI 补全）时空答案返回空串。
    """
    raw = (raw or "").replace("，", ",").replace("、", ",").replace("．", ".")
    if qtype == QUESTION_ESSAY:
        if not raw.strip():
            if allow_empty:
                return ""
            raise BankParseError(f"第 {excel_row} 行答案为空")
        return raw.strip()
    if qtype == QUESTION_JUDGE:
        if raw.strip() in _JUDGE_TRUE:
            return JUDGE_OPTIONS[0][0]
        if raw.strip() in _JUDGE_FALSE:
            return JUDGE_OPTIONS[1][0]
        if not raw.strip() and allow_empty:
            return ""
        raise BankParseError(f"第 {excel_row} 行判断题答案无法识别：{raw!r}")
    # 连写多选答案（如 "ABCD" / "AC"）拆成单字母；单字母保持不变
    compact = re.sub(r"[\s,.;；/]+", "", raw.strip())
    if re.fullmatch(r"[A-Ha-h]{2,8}", compact or ""):
        letters_raw = list(compact.upper())
    else:
        letters_raw = [x.strip().rstrip(".").upper() for x in raw.split(",") if x.strip()]
    letters = sorted(set(letters_raw))
    if not letters:
        if allow_empty:
            return ""
        raise BankParseError(f"第 {excel_row} 行答案为空")
    for ch in letters:
        if not ("A" <= ch <= "H"):
            raise BankParseError(f"第 {excel_row} 行答案含未知选项字母：{ch}")
    if qtype == QUESTION_SINGLE and len(letters) != 1:
        raise BankParseError(f"第 {excel_row} 行单选题答案不止一个：{raw!r}")
    return ",".join(letters)


def _resolve_qtype(raw: str) -> str | None:
    """题型归一：兼容中英文同义写法（单选/多选/判断）。"""
    s = _clean(raw)
    if not s:
        return None
    if s in TYPE_MAP:
        return TYPE_MAP[s]
    return _QTYPE_SYNONYMS.get(s.lower())


def _build_question(
    *,
    row: int,
    qtype_raw: str,
    title: str,
    options: list[str] | None,
    answer_input: str,
    explanation: str,
    difficulty: str,
    default_difficulty: str = "",
    images: object = None,
) -> tuple[dict | None, str | None]:
    """由字段值构造落库题目字典；失败返回 (None, skipped 原因)。"""
    title = _clean(title)
    qtype_raw = _clean(qtype_raw)
    if not title or not qtype_raw:
        return None, "题目标题或题型为空"
    qtype = _resolve_qtype(qtype_raw)
    if qtype is None:
        return None, f"未知题型：{qtype_raw}"
    if images is not None:
        try:
            images_clean = validate_question_images(images)  # type: ignore[arg-type]
        except ValueError as e:
            return None, str(e)
    else:
        images_clean = []
    # 允许答案留空导入：缺答案题库可先入库，再用「AI 补答案」生成（与参考刷题应用一致）
    raw_answer = _clean(answer_input)
    if not raw_answer:
        answer = ""
    else:
        try:
            answer = normalize_answer(qtype, raw_answer, row, allow_empty=True)
        except BankParseError as e:
            return None, str(e)

    if qtype in (QUESTION_JUDGE, QUESTION_ESSAY):
        opts: list[str] = []
    else:
        raw_opts = [_clean(o) for o in (options or [])][:8]
        opts = raw_opts + [""] * (8 - len(raw_opts))
    if not answer:
        answer_raw = ""
    elif qtype == QUESTION_JUDGE:
        answer_raw = "正确" if answer == "A" else "错误"
    elif qtype == QUESTION_ESSAY:
        answer_raw = answer
    else:
        answer_raw = answer.replace(",", "、")
    return {
        "qtype": qtype,
        "title": title,
        "options": opts,
        "answer": answer,
        "answer_raw": answer_raw,
        "difficulty": _clean(difficulty) or default_difficulty,
        "explanation": _clean(explanation),
        "images": images_clean,
    }, None


def _decode_text(data: bytes, filename: str) -> str:
    """文本解码：BOM UTF-16 → UTF-8(BOM) → GB18030 兜底。"""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise BankParseError(f"无法解码文本文件（请使用 UTF-8 或 GBK 编码）：{filename}")


# ---------------- CSV（15 列布局 / 表头字段布局） ----------------

_CSV_FIELD_ALIASES: dict[str, set[str]] = {
    "qtype": {"题型", "类型", "题目类型", "qtype", "type"},
    "title": {"题干", "题目", "题目标题", "标题", "title", "question"},
    "answer": {"正确答案", "答案", "参考答案", "answer"},
    "explanation": {"解析", "答案解析", "试题解析", "explanation", "analysis"},
    "difficulty": {"难度", "难易程度", "difficulty", "level"},
}


def _detect_csv_header(cells: list[str]) -> tuple[dict[str, int], dict[int, int]] | None:
    """识别表头字段布局：返回 ({字段:列}, {选项下标:列})；非表头布局返回 None。"""
    fields: dict[str, int] = {}
    opts: dict[int, int] = {}
    for idx, raw in enumerate(cells):
        key = _clean(raw).lower().replace(" ", "").replace("　", "")
        if not key:
            continue
        matched_field = False
        for fname, aliases in _CSV_FIELD_ALIASES.items():
            if key in {a.lower().replace(" ", "") for a in aliases}:
                fields.setdefault(fname, idx)
                matched_field = True
                break
        if matched_field:
            continue
        for li, letter in enumerate("abcdefgh"):
            if key in (
                letter,
                f"选项{letter}",
                f"option{letter}",
                f"opt{letter}",
                f"选项_{letter}",
                f"option_{letter}",
            ):
                opts.setdefault(li, idx)
                break
    if not fields and not opts:
        return None
    # 至少识别出题型/题干之一才按表头布局；否则按 15 列布局首行表头处理
    if "qtype" not in fields and "title" not in fields:
        return None
    return fields, opts


def _parse_csv_bank(data: bytes, filename: str) -> tuple[list[dict], list[dict], str | None]:
    text = _decode_text(data, filename)
    try:
        rows = list(csv.reader(StringIO(text)))
    except Exception as e:  # noqa: BLE001
        raise BankParseError(f"CSV 文件无法解析（{e}）") from e
    if not rows:
        raise BankParseError("CSV 文件为空")

    questions: list[dict] = []
    skipped: list[dict] = []
    header = _detect_csv_header(rows[0]) if rows else None

    if header:
        fields, opt_map = header
        for rno, row in enumerate(rows[1:], start=2):
            if not any(_clean(c) for c in row):
                continue

            def _cell(name: str) -> str:
                ci = fields.get(name)
                if ci is None or ci >= len(row):
                    return ""
                return row[ci]

            qtype_raw = _cell("qtype")
            title = _cell("title")
            if not _clean(title) or not _clean(qtype_raw):
                skipped.append({"row": rno, "reason": "题目标题或题型为空"})
                continue
            options = [""] * 8
            for li, ci in opt_map.items():
                if 0 <= li < 8 and ci < len(row):
                    options[li] = row[ci]
            q, reason = _build_question(
                row=rno,
                qtype_raw=qtype_raw,
                title=title,
                options=options,
                answer_input=_cell("answer"),
                explanation=_cell("explanation"),
                difficulty=_cell("difficulty"),
                default_difficulty="普通",
            )
            if reason:
                skipped.append({"row": rno, "reason": reason})
                continue
            q["seq"] = len(questions) + 1
            questions.append(q)
    else:
        # 15 列布局：默认首行是表头；若首行首列已是合法题型则视为无表头数据
        start = 0
        if rows and _resolve_qtype(_clean(rows[0][0]) if rows[0] else "") is None:
            start = 1
        for rno, row in enumerate(rows[start:], start=start + 1):
            if not any(_clean(c) for c in row):
                continue
            padded = list(row) + [""] * max(0, N_COLS - len(row))
            qtype_raw = _clean(padded[COL_TYPE])
            title = _clean(padded[COL_TITLE])
            if not title or not qtype_raw:
                skipped.append({"row": rno, "reason": "题目标题或题型为空"})
                continue
            options = [padded[c] for c in range(COL_OPT_A, COL_OPT_H + 1)]
            q, reason = _build_question(
                row=rno,
                qtype_raw=qtype_raw,
                title=title,
                options=options,
                answer_input=padded[COL_ANSWER],
                explanation=padded[COL_EXPLANATION],
                difficulty=padded[COL_DIFFICULTY],
                default_difficulty="普通",
            )
            if reason:
                skipped.append({"row": rno, "reason": reason})
                continue
            q["seq"] = len(questions) + 1
            questions.append(q)

    return questions, skipped, None


# ---------------- JSON（数组 / {name, questions} / 多题库备份 JSON） ----------------

_BACKUP_CATEGORY_ORDER = ("单选", "多选", "判断", "填空", "简答", "不确定")


def _backup_content_text(parts: object) -> str:
    """拼接备份 format 的 content 数组（text / break 片段），无则空串。"""
    if isinstance(parts, str):
        return _clean(parts)
    if not isinstance(parts, list):
        return ""
    out: list[str] = []
    for piece in parts:
        if isinstance(piece, dict):
            if piece.get("type") == "break":
                out.append("\n")
            else:
                out.append(str(piece.get("text") or ""))
        elif piece is not None:
            out.append(str(piece))
    return "".join(out).strip()


def _backup_options_slots(raw: object) -> list[str] | None:
    """备份 JSON 的 options（[{letter,text,content}] 或字符串数组）→ 8 列位选项数组。

    返回 None 表示该题没有可用选项（供调用方决定是否从题干内嵌 A/B/C/D 再提取）。
    """
    if not isinstance(raw, list) or not raw:
        return None
    slots = [""] * 8
    used: set[int] = set()
    for item in raw:
        if isinstance(item, dict):
            letter = str(item.get("letter") or "").strip().upper()
            text = _clean(item.get("text")) or _backup_content_text(item.get("content"))
        else:
            letter = ""
            text = _clean(item)
        if not text:
            continue
        idx: int | None = None
        if len(letter) == 1 and "A" <= letter <= "H":
            cand = ord(letter) - 65
            if 0 <= cand < 8 and cand not in used:
                idx = cand
        if idx is None:
            idx = next((i for i in range(8) if i not in used), None)
        if idx is None:
            break
        used.add(idx)
        slots[idx] = text
    if not any(slots):
        return None
    return slots


_INLINE_OPTION_LINE_RE = re.compile(r"^\s*([A-H])\s*[.．、:：)）]\s*(.*?)\s*$")


def _extract_inline_options(stem: str) -> tuple[str, list[str] | None]:
    """题干里内嵌「A. xxx / B. yyy」选项行时拆出（A 起连续且至少两项才拆）。"""
    lines = stem.splitlines()
    found: dict[str, str] = {}
    kept: list[str] = []
    for line in lines:
        m = _INLINE_OPTION_LINE_RE.match(line)
        if m and m.group(1) not in found:
            found[m.group(1)] = m.group(2).strip()
        else:
            kept.append(line)
    if "A" not in found or len(found) < 2:
        return stem, None
    expected = set("ABCDEFGH"[: len(found)])
    if not set(found).issubset(expected):
        return stem, None
    slots = [""] * 8
    for letter, text in found.items():
        slots[ord(letter) - 65] = text
    return "\n".join(kept).strip(), slots


def _normalize_backup_answer_for_essay(raw: str) -> str:
    """主观题答案保留原文（不折行、不做字母抽取）；空串允许（后续 AI 补全）。"""
    return _clean(raw)


def _parse_backup_question(
    item: object,
    *,
    category: str,
    row: int,
) -> tuple[dict | None, str | None]:
    """解析题库备份 JSON 的单题（按所属分组给默认题型）。

    备份里个别「多选」题可能既无选项也无答案（只录了题干/解析），这类题无法作为
    客观选择题判分，降级为主观题（参考答案自查）保留下来，不丢题。
    """
    if not isinstance(item, dict):
        return None, "题目条目必须为 JSON 对象"
    qtype = _resolve_qtype(category)
    if qtype is None:
        qtype = _resolve_qtype(_clean(item.get("qtype") or item.get("type")))
    if qtype is None:
        qtype = QUESTION_ESSAY
    stem = _clean(item.get("stem"))
    if not stem:
        stem = _backup_content_text(item.get("stemContent"))
    if not stem:
        return None, "题干为空"
    explanation = item.get("explanation")
    if explanation is None:
        explanation = item.get("analysis") or ""
    raw_answer = _clean(item.get("correctAnswer"))
    if not raw_answer:
        raw_answer = _backup_content_text(item.get("correctAnswerContent"))
    if qtype == QUESTION_JUDGE:
        # 备份里判断题答案写作「对/错/正确/错误」，normalize_answer 兼容
        options_slots: list[str] | None = None
    elif qtype == QUESTION_ESSAY:
        options_slots = None
    else:
        options_slots = _backup_options_slots(item.get("options"))
        if options_slots is None:
            stem, options_slots = _extract_inline_options(stem)
        if options_slots is None:
            # 备份中无选项的选择题：无法自动判分 → 降级为主观题保留
            qtype = QUESTION_ESSAY
    if qtype == QUESTION_ESSAY:
        answer_text = _normalize_backup_answer_for_essay(raw_answer)
        clean_options: list[str] = []
        clean_answer = answer_text
        clean_answer_raw = answer_text
        try:
            essay_images = validate_question_images(item.get("images"))
        except ValueError as e:
            return None, str(e)
    else:
        q, reason = _build_question(
            row=row,
            qtype_raw=category if _resolve_qtype(category) == qtype else qtype,
            title=stem,
            options=options_slots,
            answer_input=raw_answer,
            explanation=_clean(explanation),
            difficulty=item.get("difficulty"),
            default_difficulty="普通",
            images=item.get("images"),
        )
        if reason:
            return None, reason
        assert q is not None
        q["seq"] = 0
        return q, None
    return {
        "qtype": QUESTION_ESSAY,
        "title": stem,
        "options": clean_options,
        "answer": clean_answer,
        "answer_raw": clean_answer_raw,
        "difficulty": _clean(item.get("difficulty")) or "普通",
        "explanation": _clean(explanation),
        "images": essay_images,
        "seq": 0,
    }, None


def _parse_backup_bank(bank_obj: dict, idx: int, filename: str) -> dict | None:
    results = bank_obj.get("results")
    if not isinstance(results, dict):
        return None
    key = _clean(bank_obj.get("id")) or _clean(bank_obj.get("name")) or f"bank-{idx}"
    base_name = filename.rsplit(".", 1)[0] if "." in filename else filename
    name = _clean(bank_obj.get("name")) or f"{base_name} #{idx}"
    type_order = bank_obj.get("typeOrder")
    categories: list[str] = []
    if isinstance(type_order, list):
        categories.extend(str(x) for x in type_order if str(x) in results)
    for cat in _BACKUP_CATEGORY_ORDER:
        if cat in results and cat not in categories:
            categories.append(cat)
    for cat in results:
        if cat not in categories:
            categories.append(str(cat))
    questions: list[dict] = []
    skipped: list[dict] = []
    row_no = 0
    for cat in categories:
        arr = results.get(cat)
        if not isinstance(arr, list):
            continue
        for item in arr:
            row_no += 1
            q, reason = _parse_backup_question(item, category=cat, row=row_no)
            if reason:
                skipped.append({"row": row_no, "reason": f"{cat}：{reason}"})
                continue
            assert q is not None
            q["seq"] = len(questions) + 1
            questions.append(q)
    if not questions:
        return None
    return {
        "key": key,
        "name": name,
        "questions": questions,
        "skipped": skipped,
        "is_backup": True,
    }


def _looks_like_backup_json(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("banks"), list) and (
        "schemaVersion" in obj or "exportedAt" in obj or "activeBankId" in obj
    ):
        return True
    return isinstance(obj.get("results"), dict)


def _parse_backup_bundles(obj: dict, filename: str) -> list[dict]:
    raw_banks = obj.get("banks")
    banks = raw_banks if isinstance(raw_banks, list) else [obj]
    bundles: list[dict] = []
    for idx, bank_obj in enumerate(banks, start=1):
        if not isinstance(bank_obj, dict):
            continue
        bundle = _parse_backup_bank(bank_obj, idx, filename)
        if bundle is not None:
            bundles.append(bundle)
    if not bundles:
        raise BankParseError("备份 JSON 中没有可导入的题目（所有题库为空或格式不符）")
    return bundles


def _parse_json_bank(data: bytes, filename: str) -> tuple[list[dict], list[dict], str | None]:
    text = _decode_text(data, filename)
    try:
        obj = json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise BankParseError(f"JSON 文件无法解析（{e}）") from e

    # 备份格式（多题库 results 分组）兼容：返回首个非空题库（用于替换/追加等单库接口）
    if _looks_like_backup_json(obj):
        bundles = _parse_backup_bundles(obj, filename)
        first = bundles[0]
        return first["questions"], first["skipped"], first["name"]

    name_override: str | None = None
    if isinstance(obj, dict):
        name_override = _clean(obj.get("name")) or None
        items = obj.get("questions")
        if not isinstance(items, list):
            raise BankParseError("JSON 题库格式错误：缺少 questions 数组")
    elif isinstance(obj, list):
        items = obj
    else:
        raise BankParseError("JSON 题库格式错误：顶层必须是数组或 {questions:[...]} 对象")

    questions: list[dict] = []
    skipped: list[dict] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            skipped.append({"row": idx, "reason": "题目条目必须为 JSON 对象"})
            continue
        qtype_raw = _clean(item.get("qtype") or item.get("type"))
        title = _clean(item.get("title") or item.get("question"))
        if not title or not qtype_raw:
            skipped.append({"row": idx, "reason": "题目标题或题型为空"})
            continue
        qtype = _resolve_qtype(qtype_raw)
        if qtype is None:
            skipped.append({"row": idx, "reason": f"未知题型：{qtype_raw}"})
            continue
        raw_options = item.get("options")
        options_list: list[str] = []
        if isinstance(raw_options, list):
            options_list = [_clean(x) for x in raw_options if _clean(x)]
        elif isinstance(raw_options, str) and raw_options.strip():
            s = raw_options.strip()
            if s.startswith("["):
                try:
                    parsed_opts = json.loads(s)
                    if isinstance(parsed_opts, list):
                        options_list = [_clean(x) for x in parsed_opts if _clean(x)]
                except Exception:  # noqa: BLE001
                    options_list = []
            if not options_list:
                options_list = [line.strip() for line in s.splitlines() if line.strip()]
        explanation = item.get("explanation")
        if explanation is None:
            explanation = item.get("analysis")
        q, reason = _build_question(
            row=idx,
            qtype_raw=qtype,
            title=title,
            options=options_list,
            answer_input=_clean(item.get("answer")),
            explanation=_clean(explanation),
            difficulty=item.get("difficulty"),
            default_difficulty="普通",
            images=item.get("images"),
        )
        if reason:
            skipped.append({"row": idx, "reason": reason})
            continue
        q["seq"] = len(questions) + 1
        questions.append(q)

    return questions, skipped, name_override


# ---------------- Markdown / TXT / PDF 文字层（确定性正则解析） ----------------

_Q_START_RE = re.compile(
    r"^\s*(?:[（(]\s*(\d{1,5})\s*[）)]|(\d{1,5})\s*(?:[.．](?![0-9])|[、:：)）]))\s*(.*)$"
)
_OPT_START_RE = re.compile(r"^\s*([A-Ha-h])\s*[.．、:：)）]\s*(.*)$")
_ANS_RE = re.compile(
    r"^\s*(?:【\s*(?:参考答案|正确答案|答案)\s*】\s*[:：]?|(?:参考答案|正确答案|答案)\s*[:：])\s*(.*)$"
)
_EXP_RE = re.compile(
    r"^\s*(?:【\s*(?:答案解析|试题解析|解析)\s*】\s*[:：]?|(?:答案解析|试题解析|解析)\s*[:：])\s*(.*)$"
)
_JUDGE_OPT_TEXTS_TRUE = {"正确", "对", "√", "是", "true", "TRUE"}
_JUDGE_OPT_TEXTS_FALSE = {"错误", "错", "×", "否", "false", "FALSE"}


def _split_inline_options(letter: str, text: str) -> list[tuple[str, str]]:
    """把 `A. xx B. yy C. zz` 同一行拆成多选项（仅识别空白/行首后的选项标记）。"""
    letter = letter.upper()
    matches = list(re.finditer(r"(?:(?<=\s)|^)([A-Ha-h])\s*[.．、:：)）]\s*", text))
    segments: list[tuple[str, str]] = []
    if not matches:
        return [(letter, text.strip())]
    first_text = text[: matches[0].start()].strip()
    segments.append((letter, first_text))
    for i, m in enumerate(matches):
        seg_letter = m.group(1).upper()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        segments.append((seg_letter, text[start:end].strip()))
    return segments


def _split_answer_inline_explanation(value: str) -> tuple[str, str]:
    """`答案：B 解析：xxx` 同一行拆分。"""
    m = re.search(r"(?:^|\s)(?:答案解析|试题解析|解析)\s*[:：]\s*", value)
    if not m:
        return value.strip(), ""
    return value[: m.start()].strip(), value[m.end():].strip()


def _extract_choice_letters(raw: str) -> list[str]:
    m = re.match(r"^\s*[【\[]?\s*([A-Ha-h](?:[\s,，、.．/;；]*[A-Ha-h])*)", raw or "")
    if not m:
        return []
    return re.findall(r"[A-Ha-h]", m.group(1).upper())


def _is_judge_raw_answer(raw: str) -> bool:
    """文本题解析用判断题答案识别：不把裸字母 A/B 当作判断答案（可能与单选题 B 冲突）。"""
    s = _clean(raw)
    if not s:
        return False
    head = s.split()[0].strip("。.,，；;")
    if head in ("A", "a", "B", "b"):
        return False
    return head in _JUDGE_TRUE or head in _JUDGE_FALSE


def _options_are_judge_pair(options_map: dict[str, list[str]]) -> bool:
    keys = {k for k, v in options_map.items() if any(x.strip() for x in v)}
    if keys != {"A", "B"}:
        return False
    a_text = _clean(" ".join(options_map.get("A", []))).rstrip("。")
    b_text = _clean(" ".join(options_map.get("B", []))).rstrip("。")
    return a_text in _JUDGE_OPT_TEXTS_TRUE and b_text in _JUDGE_OPT_TEXTS_FALSE


def _parse_text_questions(text: str) -> tuple[list[dict], list[dict]]:
    """确定性正则解析纯文本题目：题号+题干、A./A、选项、答案：/正确答案：、解析：。"""
    questions: list[dict] = []
    skipped: list[dict] = []

    cur: dict | None = None
    section = ""

    def _finish() -> None:
        nonlocal cur, section
        if cur is None:
            return
        row = cur["row"]
        title = "\n".join(cur["title_parts"]).strip()
        if not title:
            skipped.append({"row": row, "reason": "缺少题干"})
            cur = None
            section = ""
            return

        options_map: dict[str, list[str]] = cur["options"]
        raw_answer = "\n".join(cur["answer_parts"]).strip()

        nonempty_letters = sorted(
            k for k, v in options_map.items() if any(x.strip() for x in v)
        )
        is_judge_opts = _options_are_judge_pair(options_map)

        if not raw_answer:
            # 无答案题目也允许入库（后续可由 AI 补答案）：判断题看选项对，其余默认单选
            if is_judge_opts:
                qtype = QUESTION_JUDGE
            elif len(nonempty_letters) >= 2:
                qtype = QUESTION_SINGLE
            else:
                skipped.append({"row": row, "reason": "缺少答案且无法识别题型（选项不足）"})
                cur = None
                section = ""
                return
            answer_input = ""
        elif is_judge_opts and (_is_judge_raw_answer(raw_answer) or re.fullmatch(r"\s*[ABab]\s*", raw_answer)):
            qtype = QUESTION_JUDGE
            answer_input = raw_answer
        elif not nonempty_letters:
            if _is_judge_raw_answer(raw_answer):
                qtype = QUESTION_JUDGE
                answer_input = raw_answer
            else:
                # 无选项但有答案的题（填空/简答），按自评题收录而非直接跳过
                qtype = QUESTION_ESSAY
                answer_input = raw_answer
        else:
            if _is_judge_raw_answer(raw_answer):
                qtype = QUESTION_JUDGE
                answer_input = raw_answer
            else:
                letters = _extract_choice_letters(raw_answer)
                if not letters:
                    skipped.append({"row": row, "reason": f"答案无法识别：{raw_answer[:30]}"})
                    cur = None
                    section = ""
                    return
                unique_letters = sorted(set(letters))
                qtype = QUESTION_MULTI if len(unique_letters) > 1 else QUESTION_SINGLE
                answer_input = ",".join(unique_letters)

        if qtype not in (QUESTION_JUDGE, QUESTION_ESSAY):
            if len(nonempty_letters) < 2:
                skipped.append({"row": row, "reason": "选项不足（至少需要 2 个有效选项）"})
                cur = None
                section = ""
                return
            options_list = [
                "\n".join(options_map.get(letter, [])).strip() for letter in "ABCDEFGH"
            ]
            # 选项字母从 B 开始等非常规布局：无效（字母映射以 A 起）
        else:
            options_list = []

        explanation = "\n".join(cur["explanation_parts"]).strip()
        q, reason = _build_question(
            row=row,
            qtype_raw={"single": "单选题", "multi": "多选题", "judge": "判断题", "essay": "简答题"}[qtype],
            title=title,
            options=options_list,
            answer_input=answer_input,
            explanation=explanation,
            difficulty="",
            default_difficulty="普通",
        )
        if reason:
            skipped.append({"row": row, "reason": reason})
        else:
            q["seq"] = len(questions) + 1
            questions.append(q)
        cur = None
        section = ""

    for lineno, raw_line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        line = raw_line.rstrip()
        stripped = line.strip()

        m_q = _Q_START_RE.match(line)
        if m_q:
            _finish()
            cur = {
                "row": lineno,
                "title_parts": [m_q.group(3).strip()],
                "options": {},
                "answer_parts": [],
                "explanation_parts": [],
            }
            section = "title"
            continue

        if cur is None:
            continue

        if section in ("title", "options") or section.startswith("option:"):
            m_opt = _OPT_START_RE.match(line)
            if m_opt:
                letter = m_opt.group(1).upper()
                for seg_letter, seg_text in _split_inline_options(letter, m_opt.group(2)):
                    cur["options"].setdefault(seg_letter, []).append(seg_text)
                    section = f"option:{seg_letter}"
                continue

        m_ans = _ANS_RE.match(line)
        if m_ans:
            val = m_ans.group(1)
            ans_part, inline_exp = _split_answer_inline_explanation(val)
            if ans_part:
                cur["answer_parts"].append(ans_part)
            if inline_exp:
                cur["explanation_parts"].append(inline_exp)
                section = "explanation"
            else:
                section = "answer"
            continue

        m_exp = _EXP_RE.match(line)
        if m_exp:
            cur["explanation_parts"].append(m_exp.group(1))
            section = "explanation"
            continue

        if not stripped:
            if section == "explanation":
                cur["explanation_parts"].append("")
            continue

        if section == "title":
            cur["title_parts"].append(stripped)
        elif section.startswith("option:"):
            letter = section.split(":", 1)[1]
            cur["options"].setdefault(letter, []).append(stripped)
        elif section == "answer":
            cur["answer_parts"].append(stripped)
        elif section == "explanation":
            cur["explanation_parts"].append(stripped)
        # 其余（未进入任何小节）忽略

    _finish()
    return questions, skipped


def _parse_text_bank(data: bytes, filename: str) -> tuple[list[dict], list[dict], str | None]:
    text = _decode_text(data, filename)
    questions, skipped = _parse_text_questions(text)
    return questions, skipped, None


def _parse_pdf_bank(data: bytes, filename: str) -> tuple[list[dict], list[dict], str | None]:
    """PDF 仅支持文字层（复用 pdf_extract.extract_pdf_text）；扫描版抛 BankParseError。"""
    from learnflow_core.media import extract_pdf_text, pdf_needs_ocr

    try:
        text, page_count = extract_pdf_text(data)
    except Exception as e:  # noqa: BLE001
        raise BankParseError(f"PDF 文件无法解析（{e}）") from e
    if not (text or "").strip() or pdf_needs_ocr(text, page_count):
        raise BankParseError(
            "该 PDF 为扫描版或文字层不足，暂不支持直接解析题目，请先转换为可复制文本或使用拍照/剪贴板导入"
        )
    questions, skipped = _parse_text_questions(text)
    return questions, skipped, None


def _no_questions_error(skipped: list[dict]) -> BankParseError:
    if skipped:
        first = skipped[0]
        return BankParseError(
            f"未能从文件中解析出任何题目（第 {first['row']} 行：{first['reason']}）"
        )
    return BankParseError("未能从文件中解析出任何题目，请检查题库文件格式与内容")


def _parse_single_bundle(data: bytes, filename: str) -> dict:
    """解析单题库文件 → {name, questions, skipped}（xls/xlsx/csv/md/txt/pdf 路径）。"""
    low_name = (filename or "").lower()
    questions: list[dict] = []
    skipped: list[dict] = []
    name_override: str | None = None

    if low_name.endswith((".xls", ".xlsx")):
        for excel_row, raw in _iter_rows(data, filename):
            row = list(raw) + [""] * (N_COLS - len(raw))
            qtype_raw = _clean(row[COL_TYPE])
            title = _clean(row[COL_TITLE])
            if not title or not qtype_raw:
                if any(_clean(c) for c in row):
                    skipped.append({"row": excel_row, "reason": "题目标题或题型为空"})
                continue
            options = [row[c] for c in range(COL_OPT_A, COL_OPT_H + 1)]
            q, reason = _build_question(
                row=excel_row,
                qtype_raw=qtype_raw,
                title=title,
                options=options,
                answer_input=row[COL_ANSWER],
                explanation=row[COL_EXPLANATION],
                difficulty=row[COL_DIFFICULTY],
                default_difficulty="",
            )
            if reason:
                skipped.append({"row": excel_row, "reason": reason})
                continue
            q["seq"] = len(questions) + 1
            questions.append(q)
    elif low_name.endswith(".csv"):
        questions, skipped, name_override = _parse_csv_bank(data, filename)
    elif low_name.endswith(".json"):
        questions, skipped, name_override = _parse_json_bank(data, filename)
    elif low_name.endswith((".md", ".markdown", ".txt")):
        questions, skipped, name_override = _parse_text_bank(data, filename)
    elif low_name.endswith(".pdf"):
        questions, skipped, name_override = _parse_pdf_bank(data, filename)
    else:
        raise BankParseError(
            "不支持的题库文件格式，支持 .xls / .xlsx / .csv / .json / .md / .markdown / .txt / .pdf"
        )

    if not questions:
        raise _no_questions_error(skipped)
    base = filename.rsplit(".", 1)[0] if "." in filename else filename
    return {
        "name": name_override or base,
        "questions": questions,
        "skipped": skipped,
        "is_backup": False,
    }


def parse_bank_bundles(data: bytes, filename: str) -> list[dict]:
    """解析题库文件为「若干题库包」：普通文件=1 个包；多题库备份 JSON=按 bank 拆分。

    每个包：{name, questions, skipped, is_backup}。前端确认导入时可逐个建库。
    """
    if len(data) > MAX_BANK_BYTES:
        raise BankParseError("题库文件过大（上限 20MB）")
    low_name = (filename or "").lower()
    if low_name.endswith(".json"):
        text = _decode_text(data, filename)
        try:
            obj = json.loads(text)
        except Exception as e:  # noqa: BLE001
            raise BankParseError(f"JSON 文件无法解析（{e}）") from e
        if _looks_like_backup_json(obj):
            return _parse_backup_bundles(obj, filename)
    return [_parse_single_bundle(data, filename)]


def parse_bank(data: bytes, filename: str) -> tuple[list[dict], dict]:
    """解析题库文件 → (questions, report)。questions 为落库字典列表，report 供预览。

    支持 .xls/.xlsx（15 列表格）、.csv（15 列或表头字段）、.json、.md/.markdown/.txt
    （确定性正则）与文字层 .pdf；JSON 兼容多题库备份格式（取首个非空题库）。
    """
    bundle = parse_bank_bundles(data, filename)[0]
    return bundle["questions"], build_bank_report(
        bundle["questions"], bundle["skipped"], filename, bundle["name"]
    )


def build_bank_report(
    questions: list[dict],
    skipped: list[dict],
    filename: str,
    name_override: str | None = None,
    bundles: list[dict] | None = None,
) -> dict:
    """构造导入预览报告（parse_bank 与视觉转写路径共用）。"""
    return {
        "name": name_override
        or (filename.rsplit(".", 1)[0] if "." in filename else filename),
        "source_file": filename,
        "question_count": len(questions),
        "skipped": skipped[:20],
        "skipped_total": len(skipped),
        "by_type": _count_by(questions, "qtype"),
        "by_difficulty": _count_by(questions, "difficulty"),
        "bundles": bundles,
    }


def _count_by(questions: list[dict], key: str) -> dict:
    out: dict[str, int] = {}
    for q in questions:
        k = q[key] or "（未标注）"
        out[k] = out.get(k, 0) + 1
    return out


def _f(obj: Any, key: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return obj[key]
    except Exception:  # noqa: BLE001
        return getattr(obj, key, default)


def has_answer_for_drill(q: Any) -> bool:
    """非背题抽轮过滤：主观题允许空参考答案自查，客观题缺答案无法判分。"""
    return _f(q, "qtype") == QUESTION_ESSAY or bool((_f(q, "answer") or "").strip())


_has_answer_for_drill = has_answer_for_drill


def judge_answer(qtype: str, answer: str, submitted: list[str]) -> bool:
    """判分纯函数：提交字母集合与正确答案集合比对（single/judge/multi 统一）。

    主观题（essay）为参考答案自查，不走该自动判分；调用方应跳过重判/使用 self_passed。
    """
    if qtype == QUESTION_ESSAY:
        return False
    picks = {s.strip().upper() for s in submitted if s and s.strip()}
    if not picks:
        return False
    return picks == set(answer.split(","))


def format_correct_answer(q: Any) -> str:
    """提交结果里的「正确答案」展示串：判断题给 正确/错误，选择题给字母（多选顿号连接），主观题给参考答案。"""
    qtype = _f(q, "qtype")
    answer = _f(q, "answer") or ""
    if qtype == QUESTION_JUDGE:
        return "正确" if answer == "A" else "错误"
    if qtype == QUESTION_ESSAY:
        return _f(q, "answer_raw") or answer
    return answer.replace(",", "、")


# ----------------------------------------------------
# 替换对齐 / 去重 / 掌握度 / 导出 / AI 辅助（支持 dict 与 ORM 对象）
# ----------------------------------------------------
def _parse_options_json(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    return [str(x) for x in data] if isinstance(data, list) else []


def normalize_title_for_match(title: str) -> str:
    t = re.sub(r"\s+", " ", (title or "").strip())
    return t.replace("(", "（").replace(")", "）")


def normalize_options_for_match(options: list[str]) -> frozenset[str]:
    return frozenset(
        re.sub(r"\s+", " ", str(opt).strip()) for opt in options if opt and str(opt).strip()
    )


def align_questions_for_replacement(
    old_questions: list[Any], new_questions: list[dict]
) -> tuple[list[tuple[Any, dict]], list[dict], list[Any]]:
    """将新题目与已有题目按内容指纹对齐：匹配对（继承旧 ID）、新增题、淘汰题。"""
    lvl1_pool: dict[tuple[str, str, frozenset[str]], list[Any]] = {}
    lvl2_pool: dict[tuple[str, str], list[Any]] = {}
    for q in old_questions:
        qtype = _f(q, "qtype")
        norm_t = normalize_title_for_match(_f(q, "title") or "")
        raw_opts = _parse_options_json(_f(q, "options"))
        norm_o = (
            normalize_options_for_match(raw_opts)
            if qtype not in (QUESTION_JUDGE, QUESTION_ESSAY)
            else frozenset()
        )
        lvl1_pool.setdefault((qtype, norm_t, norm_o), []).append(q)
        lvl2_pool.setdefault((qtype, norm_t), []).append(q)

    matched: list[tuple[Any, dict]] = []
    unmatched_new: list[dict] = []
    used_old_ids: set[str] = set()
    for nq in new_questions:
        norm_t = normalize_title_for_match(nq["title"])
        norm_o = (
            normalize_options_for_match(nq.get("options", []))
            if nq["qtype"] not in (QUESTION_JUDGE, QUESTION_ESSAY)
            else frozenset()
        )
        candidates = lvl1_pool.get((nq["qtype"], norm_t, norm_o), [])
        found_old = None
        while candidates:
            cand = candidates.pop(0)
            if str(_f(cand, "id")) not in used_old_ids:
                found_old = cand
                break
        if found_old is not None:
            used_old_ids.add(str(_f(found_old, "id")))
            matched.append((found_old, nq))
        else:
            unmatched_new.append(nq)

    added: list[dict] = []
    for nq in unmatched_new:
        norm_t = normalize_title_for_match(nq["title"])
        candidates = [
            c
            for c in lvl2_pool.get((nq["qtype"], norm_t), [])
            if str(_f(c, "id")) not in used_old_ids
        ]
        if len(norm_t) >= 2 and len(candidates) == 1:
            found_old = candidates[0]
            old_qtype = _f(found_old, "qtype")
            old_opts = _parse_options_json(_f(found_old, "options"))
            old_set = (
                normalize_options_for_match(old_opts)
                if old_qtype not in (QUESTION_JUDGE, QUESTION_ESSAY)
                else frozenset()
            )
            new_set = (
                normalize_options_for_match(nq.get("options", []))
                if nq["qtype"] not in (QUESTION_JUDGE, QUESTION_ESSAY)
                else frozenset()
            )
            if old_qtype in (QUESTION_JUDGE, QUESTION_ESSAY):
                similar = True
            else:
                union = old_set | new_set
                similar = bool(union) and (len(old_set & new_set) / len(union) >= 0.5)
            if similar:
                used_old_ids.add(str(_f(found_old, "id")))
                matched.append((found_old, nq))
                continue
        added.append(nq)
    removed = [q for q in old_questions if str(_f(q, "id")) not in used_old_ids]
    return matched, added, removed


def replacement_content_changed(old_q: Any, new_q: dict) -> bool:
    old_qtype = _f(old_q, "qtype")
    if old_qtype in (QUESTION_JUDGE, QUESTION_ESSAY):
        return _f(old_q, "answer") != new_q["answer"]
    old_opts = _f(old_q, "options")
    if not isinstance(old_opts, str):
        old_opts = json.dumps(old_opts or [], ensure_ascii=False)
    return _f(old_q, "answer") != new_q["answer"] or json.dumps(
        new_q["options"], ensure_ascii=False
    ) != old_opts


def mastered_from_attempts(rows: list[tuple[str, bool]], threshold: int) -> set[str]:
    """按作答时间倒序的行计算已掌握题目 id：最近连续 threshold 次未撤回答对。"""
    streak: dict[str, int] = {}
    broken: set[str] = set()
    mastered: set[str] = set()
    for qid, passed in rows:
        if not qid or qid in mastered or qid in broken:
            continue
        if passed:
            n = streak.get(qid, 0) + 1
            streak[qid] = n
            if n >= threshold:
                mastered.add(qid)
        else:
            broken.add(qid)
    return mastered


_mastered_from_attempts = mastered_from_attempts


def question_dedup_key(q: Any) -> tuple:
    """题目内容归一化指纹（含答案，与桌面 _question_dedup_key 同口径）。"""
    qtype = _f(q, "qtype")
    norm_title = " ".join((_f(q, "title") or "").split())
    norm_opts: tuple = ()
    options_raw = _f(q, "options")
    if qtype != QUESTION_JUDGE and options_raw:
        raw_opts = _parse_options_json(options_raw)
        if raw_opts:
            norm_opts = tuple(" ".join(str(o).split()) for o in raw_opts if str(o).strip())
    return (
        qtype,
        norm_title,
        norm_opts,
        " ".join((_f(q, "answer") or "").split()),
    )


_question_dedup_key = question_dedup_key


def dedup_question_list(questions: list[Any]) -> list[Any]:
    seen = set()
    unique = []
    for q in questions:
        key = question_dedup_key(q)
        if key not in seen:
            seen.add(key)
            unique.append(q)
    return unique


_dedup_question_list = dedup_question_list


def build_explain_messages(
    bank: Any,
    question: Any,
    picked_letters: list[str],
    profile_text: str = "",
    default_prompt: str = "",
) -> list[dict]:
    from learnflow_core.prompt import render_prompt

    sys_prompt = (_f(bank, "ai_prompt") or "").strip() or default_prompt
    if profile_text and profile_text.strip():
        sys_prompt = f"{sys_prompt}\n\n{profile_text.strip()}"
    qtype = _f(question, "qtype")
    options = _parse_options_json(_f(question, "options"))
    letters = ["A", "B", "C", "D", "E", "F", "G", "H"]
    if qtype == QUESTION_JUDGE:
        opts_formatted = "A. 正确\nB. 错误"
    elif qtype == QUESTION_ESSAY:
        opts_formatted = "（主观题，无选项）"
    else:
        opts_formatted = "\n".join(
            f"{letters[i]}. {opt}" for i, opt in enumerate(options[:8]) if opt and str(opt).strip()
        ) or "（无选项列表）"
    correct_display = format_correct_answer(question)
    type_display = {
        QUESTION_SINGLE: "单选题",
        QUESTION_MULTI: "多选题",
        QUESTION_JUDGE: "判断题",
        QUESTION_ESSAY: "简答/主观题",
    }.get(qtype, qtype)
    if qtype == QUESTION_JUDGE:
        student_display = "、".join(
            "正确" if x.upper() == "A" else "错误" if x.upper() == "B" else x
            for x in picked_letters
        ) or "（未选）"
    elif qtype == QUESTION_ESSAY:
        student_display = "".join(picked_letters).strip() or "（未作答）"
    else:
        student_display = "、".join(sorted(x.upper() for x in picked_letters)) or "（未选）"
    user_content = render_prompt(
        "bank_explain",
        TYPE=type_display,
        TITLE=_f(question, "title") or "",
        OPTIONS=opts_formatted,
        CORRECT=correct_display,
        EXPLANATION=_f(question, "explanation") or "（暂无原题解析）",
        PICKED=student_display,
    )
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_content},
    ]


class AiFillResult(BaseModel):
    answer: str = ""
    explanation: str = ""


def normalize_ai_answer(qtype: str, raw: str, row: int) -> str:
    raw_clean = _clean(raw)
    if qtype == QUESTION_ESSAY:
        if not raw_clean:
            raise BankParseError(f"第 {row} 行主观题参考答案为空")
        return raw_clean
    if qtype != QUESTION_JUDGE:
        compact = re.sub(r"[\s,，、.．;；/]+", "", raw_clean)
        if re.fullmatch(r"[A-Ha-h]+", compact or "") and len(compact) > 1:
            raw_clean = ",".join(sorted(set(compact.upper())))
        else:
            letters = _extract_choice_letters(raw_clean)
            if letters:
                raw_clean = ",".join(sorted(set(letters)))
    return normalize_answer(qtype, raw_clean, row, allow_empty=True)


def format_ai_fill_options(qtype: str, options_json: str) -> str:
    if qtype == QUESTION_JUDGE:
        return "A. 正确\nB. 错误"
    if qtype == QUESTION_ESSAY:
        return "（主观题，无选项）"
    opts = _parse_options_json(options_json)
    lines = [
        f"{chr(65 + i)}. {str(opt).strip()}"
        for i, opt in enumerate(opts[:8])
        if str(opt).strip()
    ]
    return "\n".join(lines) or "（无选项）"


_format_ai_fill_options = format_ai_fill_options


# ----------------------------------------------------
# 导出（JSON / 独立可打印 HTML）
# ----------------------------------------------------
_BANK_QTYPE_LABELS = {"single": "单选题", "multi": "多选题", "judge": "判断题", "essay": "简答题"}


def _bank_question_image_list(images: Any) -> list[str]:
    return [u for u in parse_question_images(images) if u.startswith("data:image/")]


def build_bank_export_payload(bank: Any, questions: list[Any], exported_at: str) -> dict:
    items = []
    for q in questions:
        items.append(
            {
                "qtype": _f(q, "qtype"),
                "title": _f(q, "title") or "",
                "options": _parse_options_json(_f(q, "options")),
                "answer": _f(q, "answer") or "",
                "answer_raw": _f(q, "answer_raw") or "",
                "explanation": _f(q, "explanation") or "",
                "difficulty": _f(q, "difficulty") or "",
                "images": _bank_question_image_list(_f(q, "images")),
                "knowledge_point_id": _f(q, "knowledge_point_id") or "",
            }
        )
    return {
        "name": _f(bank, "name") or "",
        "source_file": _f(bank, "source_file") or "",
        "exported_at": exported_at,
        "questions": items,
    }


def render_bank_export_html(bank: Any, questions: list[Any], exported_at: str) -> str:
    import html as html_mod

    esc = html_mod.escape
    parts: list[str] = []
    for idx, q in enumerate(questions, 1):
        qtype = _f(q, "qtype")
        type_label = _BANK_QTYPE_LABELS.get(qtype, qtype)
        options = _parse_options_json(_f(q, "options"))
        opts_html = ""
        if qtype not in ("judge", "essay"):
            opt_lines = [
                f'<div class="opt"><span class="opt-letter">{chr(65 + i)}.</span> {esc(str(opt))}</div>'
                for i, opt in enumerate(options[:8])
                if str(opt).strip()
            ]
            if opt_lines:
                opts_html = f'<div class="options">{"".join(opt_lines)}</div>'
        answer = _f(q, "answer") or ""
        if answer:
            answer_text = _f(q, "answer_raw") or (
                ("正确" if answer == "A" else "错误")
                if qtype == "judge"
                else answer.replace(",", "、")
            )
        else:
            answer_text = "（待补全）"
        explanation = _f(q, "explanation") or ""
        explanation_html = (
            f'<div class="explanation">{esc(explanation).replace(chr(10), "<br>")}</div>'
            if explanation.strip()
            else '<div class="explanation muted">（暂无解析）</div>'
        )
        title_html = esc(_f(q, "title") or "").replace("\n", "<br>")
        q_images = _bank_question_image_list(_f(q, "images"))
        images_html = ""
        if q_images:
            imgs = "".join(
                f'<img src="{esc(u)}" alt="题干配图" style="max-width:100%">' for u in q_images
            )
            images_html = f'<div class="q-images">{imgs}</div>'
        difficulty = _f(q, "difficulty") or ""
        diff_html = (
            f'<span class="tag">难度：{esc(difficulty)}</span>' if difficulty.strip() else ""
        )
        answer_html = (
            f'<div class="answer"><span class="label">参考答案：</span>'
            f'<span class="answer-text">{esc(answer_text).replace(chr(10), "<br>")}</span></div>'
            if qtype == "essay"
            else f'<div class="answer"><span class="label">答案：</span>{esc(answer_text)}</div>'
        )
        parts.append(
            '<section class="question">'
            f'<div class="q-head"><span class="q-no">第 {idx} 题</span>'
            f'<span class="tag">{esc(type_label)}</span>{diff_html}</div>'
            f'<div class="title">{title_html}</div>'
            f"{images_html}{opts_html}{answer_html}"
            f'<div class="exp-label">解析</div>{explanation_html}'
            "</section>"
        )
    body = "\n".join(parts)
    name = esc(_f(bank, "name") or "题库")
    source = esc(_f(bank, "source_file") or "")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name} - 题库导出</title>
<style>
  @page {{ size: A4; margin: 14mm 12mm; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px; background: #f5f6f8; color: #1f2328;
    font-family: -apple-system, "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif;
    font-size: 14px; line-height: 1.65; }}
  .sheet {{ max-width: 820px; margin: 0 auto; background: #fff; padding: 32px 36px;
    border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,.08); }}
  header {{ border-bottom: 2px solid #d0d7de; padding-bottom: 14px; margin-bottom: 18px; }}
  h1 {{ margin: 0 0 6px; font-size: 22px; }}
  .meta {{ color: #656d76; font-size: 12px; }}
  .question {{ border: 1px solid #d0d7de; border-radius: 6px; padding: 14px 16px;
    margin: 0 0 14px; page-break-inside: avoid; break-inside: avoid; }}
  .q-head {{ display: flex; align-items: center; gap: 8px; margin-bottom: 8px; flex-wrap: wrap; }}
  .q-no {{ font-weight: 600; }}
  .tag {{ font-size: 12px; background: #eef2f7; color: #3b4652; border-radius: 4px; padding: 1px 6px; }}
  .title {{ white-space: normal; word-break: break-word; margin-bottom: 8px; }}
  .q-images {{ margin: 6px 0 8px; display: flex; flex-direction: column; gap: 6px; }}
  .q-images img {{ max-width: 100%; height: auto; border-radius: 4px; border: 1px solid #d0d7de; }}
  .options {{ margin: 4px 0 8px 4px; }}
  .opt {{ padding: 2px 0; word-break: break-word; }}
  .opt-letter {{ font-weight: 600; margin-right: 2px; }}
  .answer {{ margin-top: 6px; padding: 6px 10px; background: #eef7ee; border-radius: 4px; }}
  .answer .label {{ font-weight: 600; }}
  .answer-raw {{ color: #656d76; font-size: 12px; margin-left: 4px; }}
  .exp-label {{ margin-top: 8px; font-weight: 600; font-size: 13px; color: #3b4652; }}
  .explanation {{ margin-top: 2px; color: #30363d; word-break: break-word; }}
  .explanation.muted {{ color: #8c959f; }}
  @media print {{
    body {{ background: #fff; padding: 0; font-size: 12.5px; }}
    .sheet {{ max-width: none; margin: 0; padding: 0; box-shadow: none; border-radius: 0; }}
    .question {{ border-color: #bbb; }}
  }}
</style>
</head>
<body>
<div class="sheet">
<header>
  <h1>{name}</h1>
  <div class="meta">来源文件：{source or "（无）"} · 共 {len(questions)} 题 · 导出时间：{esc(exported_at)}</div>
</header>
{body}
</div>
</body>
</html>
"""

