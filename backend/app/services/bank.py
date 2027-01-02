"""题库刷题服务：解析题库文件（xls/xlsx/csv/json/md/txt/pdf）、判分、导入落库、统计派生。

表格布局对齐《浙江省大学生网络与信息安全竞赛题库》（原刷题应用 bank.py 实测验证）：
0 题型 | 1 题干 | 2-9 选项A-H | 10 正确答案 | 11 备用 | 12 解析 | 13 难度。
v0.6.0 扩展：CSV/JSON/Markdown/TXT 确定性解析、PDF 文字层、掌握度与题目标记、AI 补全与导出。
"""
import asyncio
import csv
import json
import logging
import random
import re
import shutil
import uuid
from io import BytesIO, StringIO

from pydantic import BaseModel
from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.base import utcnow_iso
from app.models.bank import (
    JUDGE_OPTIONS,
    QUESTION_ESSAY,
    QUESTION_JUDGE,
    QUESTION_MULTI,
    QUESTION_SINGLE,
    BankAttempt,
    BankQuestion,
    QuestionBank,
    SyncTombstone,
)
from app.services.llm import create_adapter_from_settings
from app.services.prompt import load_prompt, render_prompt

logger = logging.getLogger(__name__)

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
        from openpyxl import load_workbook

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
    from app.services.pdf_extract import extract_pdf_text, pdf_needs_ocr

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


def _has_answer_for_drill(q: BankQuestion) -> bool:
    """非背题抽轮过滤：主观题允许空参考答案自查，客观题缺答案无法判分。"""
    return q.qtype == QUESTION_ESSAY or bool((q.answer or "").strip())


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


def format_correct_answer(q: BankQuestion) -> str:
    """提交结果里的「正确答案」展示串：判断题给 正确/错误，选择题给字母（多选顿号连接），主观题给参考答案。"""
    if q.qtype == QUESTION_JUDGE:
        return "正确" if q.answer == "A" else "错误"
    if q.qtype == QUESTION_ESSAY:
        return q.answer_raw or q.answer or ""
    return q.answer.replace(",", "、")


async def create_bank(
    db: AsyncSession,
    questions: list[dict],
    report: dict,
    file_bytes: bytes,
    document_id: str = "",
    bank_course_id: str = "",
    chapter_order: int = 0,
) -> QuestionBank:
    """落库：题库 + 全部题目，原件归档到 data/banks/{bank_id}/original.{ext}。"""
    clean_course_id = (bank_course_id or "").strip()[:32]
    resolved_order = int(chapter_order or 0)
    if clean_course_id and resolved_order <= 0:
        max_order = (
            await db.scalar(
                select(func.coalesce(func.max(QuestionBank.chapter_order), 0)).where(
                    QuestionBank.bank_course_id == clean_course_id
                )
            )
        )
        resolved_order = int(max_order or 0) + 1
    elif not clean_course_id:
        resolved_order = 0
    bank = QuestionBank(
        name=report["name"] or "导入题库",
        source_file=report["source_file"],
        question_count=len(questions),
        document_id=(document_id or "").strip()[:32],
        bank_course_id=clean_course_id,
        chapter_order=resolved_order,
    )
    db.add(bank)
    await db.flush()

    # 归档先于 commit：写盘失败时整体回滚（不留"有题库记录但无原件归档"的半截数据）
    ext = "." + report["source_file"].rsplit(".", 1)[-1].lower()
    bank_dir = settings.data_dir / "banks" / bank.id

    def _write_archive() -> None:
        bank_dir.mkdir(parents=True, exist_ok=True)
        (bank_dir / f"original{ext}").write_bytes(file_bytes)

    await asyncio.to_thread(_write_archive)

    for q in questions:
        db.add(
            BankQuestion(
                bank_id=bank.id,
                seq=q["seq"],
                qtype=q["qtype"],
                title=q["title"],
                options=json.dumps(q["options"], ensure_ascii=False),
                answer=q["answer"],
                answer_raw=q["answer_raw"],
                difficulty=q["difficulty"],
                explanation=q["explanation"],
                images=json.dumps(q.get("images") or [], ensure_ascii=False),
            )
        )
    try:
        await db.commit()
    except Exception:
        # 落库失败：回滚并清掉已写的归档目录，不留无主孤儿
        await db.rollback()
        shutil.rmtree(bank_dir, ignore_errors=True)
        raise
    return bank


# 按题库 id 的进程内写锁：append/replace 的「读 max_seq/count → 写 → commit」全程串行，
# 防局域网多端并发追加时 seq 撞号与 question_count 丢更新
_bank_locks: dict[str, asyncio.Lock] = {}


def _bank_lock(bank_id: str) -> asyncio.Lock:
    lock = _bank_locks.get(bank_id)
    if lock is None:
        lock = asyncio.Lock()
        _bank_locks[bank_id] = lock
    return lock


def bank_lock(bank_id: str) -> asyncio.Lock:
    """公共访问器：relay pull 等跨模块写路径与本服务共用同一把库级锁，
    防止云端合并绕过本地写锁造成丢失更新（v0.5.2 体检 P1）。"""
    return _bank_lock(bank_id)


async def append_questions(
    db: AsyncSession, bank: QuestionBank, formatted_questions: list[dict]
) -> int:
    """向已有题库追加题目：自动计算 seq 递增、批量落库并同步更新 question_count。"""
    if not formatted_questions:
        return 0

    async with _bank_lock(bank.id):
        count_and_seq = (
            await db.execute(
                select(
                    func.count(BankQuestion.id).label("cnt"),
                    func.coalesce(func.max(BankQuestion.seq), 0).label("max_seq"),
                ).where(BankQuestion.bank_id == bank.id)
            )
        ).one()
        max_seq = int(count_and_seq.max_seq or 0)

        for i, q in enumerate(formatted_questions, 1):
            db.add(
                BankQuestion(
                    bank_id=bank.id,
                    seq=max_seq + i,
                    qtype=q["qtype"],
                    title=q["title"],
                    options=json.dumps(q["options"], ensure_ascii=False),
                    answer=q["answer"],
                    answer_raw=q["answer_raw"],
                    difficulty=q["difficulty"],
                    explanation=q["explanation"],
                    images=json.dumps(q.get("images") or [], ensure_ascii=False),
                )
            )
        # flush 后按真实行数回填 count（消除读改写竞态的丢失更新）
        await db.flush()
        bank.question_count = int(
            (
                await db.execute(
                    select(func.count(BankQuestion.id)).where(BankQuestion.bank_id == bank.id)
                )
            ).scalar_one()
        )
        # issue 20：题量/题目变更刷新题库元数据版本号
        bank.updated_at = utcnow_iso()
        await db.commit()
    return len(formatted_questions)


async def update_question(
    db: AsyncSession,
    q: BankQuestion,
    title: str | None = None,
    options: list[str] | None = None,
    answer: str | None = None,
    explanation: str | None = None,
    difficulty: str | None = None,
    images: list[str] | None = None,
    recalibrate_attempts: bool = True,
) -> tuple[BankQuestion, BankAttempt | None]:
    """更新题目内容/选项/答案，并可选按新答案自动重判最新作答记录（若改错为对则自动移出错题池）。

    选项内容/顺序变更也触发重判：旧作答字母按新选项位置解释，语义可能漂移。
    全程持有 _bank_lock，并在锁内重查题目防与 replace 并发导致 StaleDataError。
    """
    async with _bank_lock(q.bank_id):
        # populate_existing 必须加：同一 Session 此前已加载过该题时，裸 get 命中 identity map
        # 不再发 SQL，「锁内重查」沦为空操作 → 用陈旧答案判分 / 并发删题 commit 时 StaleDataError
        # / 陈旧基线覆盖 replace 校准（lost update）。（v0.5.1 体检 P1，venv 实跑复刻实证）
        fresh_q = await db.get(BankQuestion, q.id, populate_existing=True)
        if fresh_q is None:
            raise ValueError("题目不存在或已被移除")
        q = fresh_q

        if title is not None and title.strip():
            q.title = title.strip()

        content_changed = False
        if q.qtype == QUESTION_JUDGE:
            q.options = "[]"
            if answer is not None and answer.strip():
                clean = answer.strip().upper()
                if clean in ("A", "TRUE", "T", "对", "正确", "1", "YES", "√", "是"):
                    ans_clean = "A"
                elif clean in ("B", "FALSE", "F", "错", "错误", "0", "NO", "×", "否"):
                    ans_clean = "B"
                else:
                    raise ValueError("判断题答案只能是正确(A)或错误(B)")
                if ans_clean != q.answer:
                    content_changed = True
                q.answer = ans_clean
                q.answer_raw = "正确" if ans_clean == "A" else "错误"
        elif q.qtype == QUESTION_ESSAY:
            q.options = "[]"
            if answer is not None:
                ans_clean = answer.strip()
                if ans_clean != q.answer:
                    content_changed = True
                q.answer = ans_clean
                q.answer_raw = ans_clean
        else:
            if options is not None:
                raw_opts = [opt.strip() for opt in options if opt.strip()]
                if len(raw_opts) < 2:
                    raise ValueError("选择题至少需要保留 2 个有效选项")
                # 按位置回填保持 8 列位语义（v0.5.3 体检 P3）：此前去空后从 0 重排会造成列位
                # 漂移（空槽位后的选项整体前移），同一逻辑选项与 parse_bank 的 JSON 不等价
                # → 下次 replace 误判 content_changed，误清 AI 解析并误触发重判
                old_slots = json.loads(q.options) if q.options else []
                if not isinstance(old_slots, list):
                    old_slots = []
                old_slots = (list(old_slots) + [""] * 8)[:8]
                nonempty_idx = [i for i, v in enumerate(old_slots) if str(v).strip()]
                new_slots = [""] * 8
                cursor_pos = 0
                for opt in raw_opts:
                    if cursor_pos < len(nonempty_idx):
                        new_slots[nonempty_idx[cursor_pos]] = opt
                    else:
                        nxt = next((i for i, v in enumerate(new_slots) if not str(v).strip()), None)
                        if nxt is None:
                            break  # 超过 8 列的尾部选项丢弃（与旧 [:8] 口径一致）
                        new_slots[nxt] = opt
                    cursor_pos += 1
                new_options_json = json.dumps(new_slots, ensure_ascii=False)
                if new_options_json != q.options:
                    content_changed = True
                q.options = new_options_json
            if answer is not None and answer.strip():
                ans_norm = normalize_answer(q.qtype, answer.strip(), q.seq)
                if ans_norm != q.answer:
                    content_changed = True
                q.answer = ans_norm
                q.answer_raw = ans_norm.replace(",", "、")

        if explanation is not None:
            q.explanation = explanation.strip()

        if difficulty is not None and difficulty.strip():
            q.difficulty = difficulty.strip()

        if images is not None:
            q.images = json.dumps(validate_question_images(images), ensure_ascii=False)

        # 仅在题目内容/参考答案实际变化时清空旧 AI 解析（只改难度/解析不清，省一次重新生成）
        if content_changed:
            q.ai_explanation = ""

        recalibrated_attempt = None
        # 主观题为参考答案自查：改答案不应把历史作答重新判成“错误”，跳过自动重判。
        if recalibrate_attempts and content_changed and q.qtype != QUESTION_ESSAY:
            # 全量重判该题全部作答（v0.5.3 体检 P3）：只重判最近一次会让
            # bank_stats 的 accuracy（全量聚合）与题目当前答案口径脱钩
            attempts = (
                await db.scalars(
                    select(BankAttempt)
                    .where(BankAttempt.question_id == q.id)
                    .order_by(BankAttempt.created_at)
                )
            ).all()
            for att in attempts:
                submitted = [x.strip() for x in att.content.split(",") if x.strip()]
                new_passed = judge_answer(q.qtype, q.answer, submitted)
                if att.passed != new_passed:
                    att.passed = new_passed
                    att.updated_at = utcnow_iso()
            recalibrated_attempt = attempts[-1] if attempts else None

        # 字段级新者胜时间戳（v0.5.8 体检 P1）：同步 pull 合并据此判定云端值是否覆盖本地
        q.updated_at = utcnow_iso()
        await db.commit()
        return q, recalibrated_attempt


def _normalize_title_for_match(title: str) -> str:
    t = re.sub(r"\s+", " ", (title or "").strip())
    return t.replace("(", "（").replace(")", "）")


def _normalize_options_for_match(options: list[str]) -> frozenset[str]:
    return frozenset(re.sub(r"\s+", " ", opt.strip()) for opt in options if opt and opt.strip())


def align_questions_for_replacement(
    old_questions: list[BankQuestion], new_questions: list[dict]
) -> tuple[list[tuple[BankQuestion, dict]], list[dict], list[BankQuestion]]:
    """将新表格题目与已有题目按内容指纹对齐，区分出：匹配题对（继承旧ID）、新增题、淘汰题。"""
    lvl1_pool: dict[tuple[str, str, frozenset[str]], list[BankQuestion]] = {}
    lvl2_pool: dict[tuple[str, str], list[BankQuestion]] = {}

    for q in old_questions:
        norm_t = _normalize_title_for_match(q.title)
        raw_opts = json.loads(q.options) if q.options else []
        norm_o = (
            _normalize_options_for_match(raw_opts)
            if q.qtype not in (QUESTION_JUDGE, QUESTION_ESSAY)
            else frozenset()
        )

        k1 = (q.qtype, norm_t, norm_o)
        lvl1_pool.setdefault(k1, []).append(q)

        k2 = (q.qtype, norm_t)
        lvl2_pool.setdefault(k2, []).append(q)

    matched: list[tuple[BankQuestion, dict]] = []
    unmatched_new: list[dict] = []
    used_old_ids: set[str] = set()

    # 第一轮：Level 1 严格匹配（题型 + 规范化题干 + 规范化选项集合完全一致）
    for nq in new_questions:
        norm_t = _normalize_title_for_match(nq["title"])
        norm_o = (
            _normalize_options_for_match(nq.get("options", []))
            if nq["qtype"] not in (QUESTION_JUDGE, QUESTION_ESSAY)
            else frozenset()
        )
        k1 = (nq["qtype"], norm_t, norm_o)

        candidates = lvl1_pool.get(k1, [])
        found_old = None
        while candidates:
            cand = candidates.pop(0)
            if cand.id not in used_old_ids:
                found_old = cand
                break

        if found_old:
            used_old_ids.add(found_old.id)
            matched.append((found_old, nq))
        else:
            unmatched_new.append(nq)

    # 第二轮：Level 2 题干唯一回退匹配（针对选项文字修正或增减选项场景，双方题干均唯一）。
    # len(norm_t) >= 2 兼容短题干（如 "1+1=?"），并追加选项集合 Jaccard 相似度 ≥0.5 护栏防误匹配。
    added: list[dict] = []
    for nq in unmatched_new:
        norm_t = _normalize_title_for_match(nq["title"])
        k2 = (nq["qtype"], norm_t)

        candidates = [c for c in lvl2_pool.get(k2, []) if c.id not in used_old_ids]
        if len(norm_t) >= 2 and len(candidates) == 1:
            found_old = candidates[0]
            old_opts = json.loads(found_old.options) if found_old.options else []
            old_set = (
                _normalize_options_for_match(old_opts)
                if found_old.qtype not in (QUESTION_JUDGE, QUESTION_ESSAY)
                else frozenset()
            )
            new_set = (
                _normalize_options_for_match(nq.get("options", []))
                if nq["qtype"] not in (QUESTION_JUDGE, QUESTION_ESSAY)
                else frozenset()
            )
            if found_old.qtype in (QUESTION_JUDGE, QUESTION_ESSAY):
                similar = True
            else:
                union = old_set | new_set
                # 修复原 not union 短路：选择题必须有有效选项并要求交并比 ≥0.5
                similar = bool(union) and (len(old_set & new_set) / len(union) >= 0.5)
            if similar:
                used_old_ids.add(found_old.id)
                matched.append((found_old, nq))
                continue
        added.append(nq)

    removed = [q for q in old_questions if q.id not in used_old_ids]
    return matched, added, removed


def _replacement_content_changed(old_q: BankQuestion, new_q: dict) -> bool:
    """替换对齐对的「内容变化」判定——预览（analyze）与执行（replace）必须共用同一函数，
    保证预览页校准题数与实际重判数一致（v0.5.3 体检 P3：此前预览只算答案、执行还含选项）。

    v0.5.8 体检 P2：判断题跳过 options 比较——存量库有 8 空串格与 "[]" 两种落库形态，
    比较必然不等，编辑过的判断题会被无谓全量重判并清空 AI 解析。
    """
    if old_q.qtype in (QUESTION_JUDGE, QUESTION_ESSAY):
        return old_q.answer != new_q["answer"]
    return old_q.answer != new_q["answer"] or json.dumps(new_q["options"], ensure_ascii=False) != old_q.options


async def analyze_bank_replacement(
    db: AsyncSession,
    bank: QuestionBank,
    new_questions: list[dict],
    new_file_name: str,
    skipped_total: int = 0,
) -> dict:
    """对比当前题库与新表格题目，计算保留、新增、移出以及答案校准指标，纯分析不写库。"""
    old_questions = (
        await db.scalars(
            select(BankQuestion).where(BankQuestion.bank_id == bank.id).order_by(BankQuestion.seq)
        )
    ).all()

    latest_atts = await latest_attempts(db, bank.id)
    matched, added, removed = align_questions_for_replacement(old_questions, new_questions)

    answered_retained = 0
    unanswered_retained = 0
    recalibrated_count = 0
    samples_recalibrated = []

    for old_q, new_q in matched:
        att = latest_atts.get(old_q.id)
        if att:
            answered_retained += 1
        else:
            unanswered_retained += 1

        if _replacement_content_changed(old_q, new_q):
            recalibrated_count += 1
            if len(samples_recalibrated) < 5:
                sample_item = {
                    "title": new_q["title"],
                    "qtype": new_q["qtype"],
                    "old_answer": old_q.answer_raw or old_q.answer,
                    "new_answer": new_q["answer_raw"] or new_q["answer"],
                    "user_answer": None,
                    "recalibrated_passed": None,
                }
                if att and new_q["qtype"] != QUESTION_ESSAY:
                    submitted = [x.strip() for x in att.content.split(",") if x.strip()]
                    new_passed = judge_answer(new_q["qtype"], new_q["answer"], submitted)
                    sample_item["user_answer"] = att.content
                    sample_item["recalibrated_passed"] = new_passed
                samples_recalibrated.append(sample_item)

    return {
        "bank_id": bank.id,
        "bank_name": bank.name,
        "new_source_file": new_file_name,
        "current_total": len(old_questions),
        "new_total": len(new_questions),
        "matched_count": len(matched),
        "answered_retained": answered_retained,
        "unanswered_retained": unanswered_retained,
        "recalibrated_count": recalibrated_count,
        "removed_count": len(removed),
        "added_count": len(added),
        "skipped_total": skipped_total,
        "samples_recalibrated": samples_recalibrated,
        "samples_removed": [q.title for q in removed[:5]],
        "samples_added": [q["title"] for q in added[:5]],
    }


async def replace_bank_with_questions(
    db: AsyncSession,
    bank: QuestionBank,
    new_questions: list[dict],
    new_file_name: str,
    file_bytes: bytes,
) -> QuestionBank:
    """全量替换题库题目并继承历史作答记录：对齐保留旧ID、重排seq、重判改对错题、清理移出题。"""
    async with _bank_lock(bank.id):
        return await _replace_bank_locked(db, bank, new_questions, new_file_name, file_bytes)


async def _replace_bank_locked(
    db: AsyncSession,
    bank: QuestionBank,
    new_questions: list[dict],
    new_file_name: str,
    file_bytes: bytes,
) -> QuestionBank:
    # 锁内重查（populate_existing）：调用方在锁外加载的 bank 可能已被并发删除/修改
    fresh_bank = await db.get(QuestionBank, bank.id, populate_existing=True)
    if fresh_bank is None:
        raise ValueError("题库不存在或已被删除")
    bank = fresh_bank

    old_questions = (
        await db.scalars(
            select(BankQuestion).where(BankQuestion.bank_id == bank.id).order_by(BankQuestion.seq)
        )
    ).all()

    matched, added, removed = align_questions_for_replacement(old_questions, new_questions)

    matched_old_lookup: dict[int, BankQuestion] = {}
    for old_q, nq in matched:
        matched_old_lookup[id(nq)] = old_q

    # 1. 清理被移除的题目（先清理关联作答流水，防外键错误与孤儿脏数据）；
    #    分批 in_（SQLite 绑定变量上限 32766，超大题库一次绑定会 500）。
    #    同步墓碑（v0.5.8 体检 P1）：否则云端残留行会在下次 pull 时复活
    if removed:
        removed_ids = [q.id for q in removed]
        await _record_tombstones(db, "bank_question", removed_ids)
        for i in range(0, len(removed_ids), 500):
            chunk = removed_ids[i : i + 500]
            attempt_ids = await db.scalars(select(BankAttempt.id).where(BankAttempt.question_id.in_(chunk)))
            await _record_tombstones(db, "bank_attempt", list(attempt_ids))
            await db.execute(delete(BankAttempt).where(BankAttempt.question_id.in_(chunk)))
            await db.execute(delete(BankQuestion).where(BankQuestion.id.in_(chunk)))

    # 1.5 两阶段 seq 重排（v0.5.10 体检 A1）：新增的 (bank_id, seq) 立即唯一索引下，
    # 保留题相对换序时原地互换 UPDATE 必中途撞约束（SQLite 唯一约束不可 DEFERRABLE，
    # 真实链路已实证 500 回滚）——先把全部保留题挪到负数暂存位并 flush，再落最终 seq
    for i, old_q in enumerate(matched_old_lookup.values()):
        old_q.seq = -(i + 1)
    if matched_old_lookup:
        await db.flush()

    # 2. 按新表格顺序更新对齐题目并插入新题目。
    #    选项内容/顺序变化同样触发重判：旧作答字母按新选项位置解释，语义可能漂移
    for seq_idx, nq in enumerate(new_questions, 1):
        old_q = matched_old_lookup.get(id(nq))
        if old_q:
            old_options_json = json.dumps(nq["options"], ensure_ascii=False)
            content_changed = _replacement_content_changed(old_q, nq)
            old_q.seq = seq_idx
            old_q.title = nq["title"]
            old_q.options = old_options_json
            old_q.difficulty = nq["difficulty"]
            old_q.explanation = nq["explanation"]
            # 新文件带配图时的替换覆盖；无配图文件（xlsx/csv 等）保留已有配图不被洗掉
            incoming_images = nq.get("images") or []
            if incoming_images:
                old_q.images = json.dumps(incoming_images, ensure_ascii=False)

            if content_changed:
                old_q.answer = nq["answer"]
                old_q.answer_raw = nq["answer_raw"]
                old_q.ai_explanation = ""

                # 全量重判该题全部作答（口径与 bank_stats 的全量 accuracy 一致，v0.5.3 体检 P3）。
                # 主观题为参考答案自查，历史作答的自评结果不因改参考答案而重判。
                if old_q.qtype != QUESTION_ESSAY:
                    atts = (
                        await db.scalars(
                            select(BankAttempt).where(BankAttempt.question_id == old_q.id)
                        )
                    ).all()
                    for att in atts:
                        submitted = [x.strip() for x in att.content.split(",") if x.strip()]
                        new_passed = judge_answer(old_q.qtype, old_q.answer, submitted)
                        if att.passed != new_passed:
                            att.passed = new_passed
                            att.updated_at = utcnow_iso()
        else:
            db.add(
                BankQuestion(
                    bank_id=bank.id,
                    seq=seq_idx,
                    qtype=nq["qtype"],
                    title=nq["title"],
                    options=json.dumps(nq["options"], ensure_ascii=False),
                    answer=nq["answer"],
                    answer_raw=nq["answer_raw"],
                    difficulty=nq["difficulty"],
                    explanation=nq["explanation"],
                    images=json.dumps(nq.get("images") or [], ensure_ascii=False),
                )
            )

    # 3. 更新题库元信息
    bank.question_count = len(new_questions)
    if new_file_name:
        bank.source_file = new_file_name
    # issue 20：替换题库同时刷新元数据版本号
    bank.updated_at = utcnow_iso()
    # 对齐题目的字段被整体重写，刷新新者胜时间戳（v0.5.8 体检 P1）
    for old_q in matched_old_lookup.values():
        old_q.updated_at = utcnow_iso()

    # 4. 安全两阶段替换原件归档文件；顺手清理历史遗留的孤儿临时归档（>1h）
    #    磁盘 IO 全部下线程（v0.5.3 体检 P3）：20MB 文件写在持锁临界区内会冻结事件循环
    ext = "." + new_file_name.rsplit(".", 1)[-1].lower() if "." in new_file_name else ".xlsx"
    bank_dir = settings.data_dir / "banks" / bank.id
    bank_dir.mkdir(parents=True, exist_ok=True)
    import time as _time

    now_ts = _time.time()

    def _prepare_archive_dir() -> None:
        for stale_tmp in bank_dir.glob(".replace_tmp_*"):
            try:
                if now_ts - stale_tmp.stat().st_mtime > 3600:
                    stale_tmp.unlink(missing_ok=True)
            except OSError:
                pass

    await asyncio.to_thread(_prepare_archive_dir)
    temp_archive = bank_dir / f".replace_tmp_{uuid.uuid4().hex[:8]}{ext}"
    await asyncio.to_thread(temp_archive.write_bytes, file_bytes)

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        temp_archive.unlink(missing_ok=True)
        raise

    def _swap_archive() -> None:
        # 先原子改名旧原件再落新件，替换成功后才删旧档（v0.5.3 体检 P3：
        # 此前先 unlink 后 replace，进程崩溃在两步之间会留下 DB 指向新件而归档缺失）
        stale_olds = list(bank_dir.glob("original.*"))
        for i, old_orig in enumerate(stale_olds):
            old_orig.replace(bank_dir / f".old_{uuid.uuid4().hex[:6]}{old_orig.suffix}")
        temp_archive.replace(bank_dir / f"original{ext}")
        for retired in bank_dir.glob(".old_*"):
            retired.unlink(missing_ok=True)

    try:
        await asyncio.to_thread(_swap_archive)
    except Exception as e:
        logger.warning("归档文件重命名异常（不影响数据库正常使用）：%s", e)

    return bank


async def latest_attempts(db: AsyncSession, bank_id: str) -> dict[str, BankAttempt]:
    """每题最近一次作答（created_at 升序遍历，后者覆盖）。"""
    attempts = (
        await db.scalars(
            select(BankAttempt)
            .where(BankAttempt.bank_id == bank_id, BankAttempt.is_revoked.is_(False))
            .order_by(BankAttempt.created_at)
        )
    ).all()
    latest: dict[str, BankAttempt] = {}
    for a in attempts:
        latest[a.question_id] = a
    return latest


async def get_mastery_threshold(db: AsyncSession) -> int:
    """读取掌握阈值偏好（1-5，缺省/损坏回落 2）。"""
    from app.services.prefs import get_preferences

    prefs = await get_preferences(db)
    raw = prefs.get("bank_mastery_threshold", 2) if isinstance(prefs, dict) else 2
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 2
    return max(1, min(5, val))


def _mastered_from_attempts(rows: list[tuple[str, bool]], threshold: int) -> set[str]:
    """按作答时间倒序的行计算已掌握题目 id 集合：最近连续 threshold 次未撤回答对。"""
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


async def mastered_question_ids(
    db: AsyncSession, bank_id: str, threshold: int | None = None
) -> set[str]:
    """已掌握题目 id：最近连续 threshold 次未撤回作答全部 passed=True（按时间倒序）。"""
    if threshold is None:
        threshold = await get_mastery_threshold(db)
    rows = (
        await db.execute(
            select(BankAttempt.question_id, BankAttempt.passed, BankAttempt.is_doubtful)
            .where(BankAttempt.bank_id == bank_id, BankAttempt.is_revoked.is_(False))
            .order_by(BankAttempt.created_at.desc(), BankAttempt.id.desc())
        )
    ).all()
    # 「存疑」即使用户蒙对也强制留在错题池（见 wrong_question_ids）：掌握度同步不把存疑算作通过
    return _mastered_from_attempts(
        [(str(r[0]), bool(r[1]) and not bool(r[2])) for r in rows], threshold
    )


async def wrong_question_ids(db: AsyncSession, bank_id: str) -> list[str]:
    """错题池：最近一次作答未通过或存疑的题目 id（seq 升序由调用方保证，§2）。"""
    latest = await latest_attempts(db, bank_id)
    return [qid for qid, a in latest.items() if not a.passed or getattr(a, "is_doubtful", False)]


async def bank_stats(db: AsyncSession, bank: QuestionBank) -> dict:
    """题库统计：已答/正确率/错题数/按题型分布（错题池口径 = 最近一次作答未过或存疑）。

    全部在 SQL 内聚合（最近一次作答窗口函数 + GROUP BY），不再把题目全文与全部作答拉入内存。
    多查询共享 WAL 快照（v0.5.8 体检 P2）：并发作答下 attempts 总数与 accuracy
    分子/分母不再撕裂错位。
    """
    from app.core.db import read_snapshot

    async with read_snapshot(db):
        return await _bank_stats_snapshot(db, bank)


async def _bank_stats_snapshot(db: AsyncSession, bank: QuestionBank) -> dict:
    # 每题最近一次作答（窗口函数取 rn=1，按时间倒序保证是"最近"而非"最早"）
    from app.services.prefs import local_date_of, local_today, parse_dt

    today = local_today()
    rn = func.row_number().over(
        partition_by=BankAttempt.question_id, order_by=BankAttempt.created_at.desc()
    ).label("rn")
    ranked = (
        select(
            BankAttempt.question_id.label("qid"),
            BankAttempt.passed.label("ok"),
            BankAttempt.is_doubtful.label("is_doubtful"),
            BankAttempt.created_at.label("created_at"),
            rn,
        )
        .where(BankAttempt.bank_id == bank.id, BankAttempt.is_revoked.is_(False))
        .subquery()
    )
    latest = (
        select(ranked.c.qid, ranked.c.ok, ranked.c.is_doubtful, ranked.c.created_at)
        .where(ranked.c.rn == 1)
        .subquery()
        .alias("latest")
    )

    # 总作答次数与正确次数（全量 attempt 聚合，排除已撤回）
    totals = (
        await db.execute(
            select(
                func.count().label("n"),
                func.sum(case((BankAttempt.passed.is_(True), 1), else_=0)).label("ok"),
            ).where(BankAttempt.bank_id == bank.id, BankAttempt.is_revoked.is_(False))
        )
    ).one()
    total_attempts = int(totals.n or 0)
    correct_attempts = int(totals.ok or 0)

    # 按题聚合最近一次作答结果，再与题目 join 得到统计分布（未通过或存疑计入需重练错题池）
    stats_rows = (
        await db.execute(
            select(
                BankQuestion.qtype.label("qtype"),
                func.count().label("total"),
                func.sum(case((latest.c.qid.isnot(None), 1), else_=0)).label("answered_n"),
                func.sum(
                    case(
                        (or_(latest.c.ok.is_(False), latest.c.is_doubtful.is_(True)), 1),
                        else_=0,
                    )
                ).label("wrong_n"),
                func.sum(
                    case(
                        (and_(latest.c.ok.is_(True), latest.c.is_doubtful.is_(False)), 1),
                        else_=0,
                    )
                ).label("correct_n"),
            )
            .outerjoin(latest, latest.c.qid == BankQuestion.id)
            .where(BankQuestion.bank_id == bank.id)
            .group_by(BankQuestion.qtype)
        )
    ).all()

    question_count = answered = correct_latest = wrong_count = 0
    by_type: dict[str, dict] = {}
    for r in stats_rows:
        qtotal = int(r.total or 0)
        q_answered = int(r.answered_n or 0)
        q_wrong = int(r.wrong_n or 0)
        q_correct = int(r.correct_n or 0)
        question_count += qtotal
        answered += q_answered
        correct_latest += q_correct
        wrong_count += q_wrong
        by_type[r.qtype] = {"total": qtotal, "wrong": q_wrong}

    # v0.6.0 新统计：掌握度（连续答对阈值）与题目标记计数
    threshold = await get_mastery_threshold(db)
    mastered_ids = await mastered_question_ids(db, bank.id, threshold)
    q_meta = (
        await db.execute(
            select(
                BankQuestion.id,
                BankQuestion.is_key,
                BankQuestion.is_favorite,
                BankQuestion.is_slain,
            ).where(BankQuestion.bank_id == bank.id)
        )
    ).all()
    mastered_count = sum(1 for r in q_meta if r.id in mastered_ids)
    key_count = sum(1 for r in q_meta if bool(r.is_key))
    favorite_count = sum(1 for r in q_meta if bool(r.is_favorite))
    slain_count = sum(1 for r in q_meta if bool(r.is_slain))

    # new_count 与 draw_round(mode="new") 同口径：指纹去重后从未作答的题数。
    # 否则含重复题的库会出现"看板显示有新题、点击却提示已刷完"的口径分叉
    new_count = question_count
    if question_count and answered:
        # 已作答题 id（来自最近一次作答子查询）
        ans_ids = set(
            (await db.execute(select(latest.c.qid).where(latest.c.qid.isnot(None)))).scalars()
        )
        # 只查指纹所需的轻量列（不拉解析/AI 解析长文本）
        rows2 = (
            await db.execute(
                select(
                    BankQuestion.id,
                    BankQuestion.qtype,
                    BankQuestion.title,
                    BankQuestion.options,
                    BankQuestion.answer,
                ).where(BankQuestion.bank_id == bank.id)
            )
        ).all()
        fp_by_id = {r.id: _question_dedup_key(r) for r in rows2}
        answered_fp = {fp_by_id[q] for q in ans_ids if q in fp_by_id}
        # 按指纹去重计数：与 draw_round("new") 的候选池口径一致（重复题算 1 道）
        new_count = len({key for key in fp_by_id.values() if key not in answered_fp})

    # 今日错题计数：与 draw_round("today_wrong") 同口径（最近一次未撤回在本地今天且未过或存疑）
    today_wrong_count = 0
    if wrong_count:
        today_wrong_rows = (
            await db.execute(
                select(latest.c.qid, latest.c.created_at).where(
                    or_(latest.c.ok.is_(False), latest.c.is_doubtful.is_(True))
                )
            )
        ).all()
        for r in today_wrong_rows:
            created = parse_dt(r.created_at) if r.created_at else None
            if created is not None and local_date_of(created) == today:
                today_wrong_count += 1

    return {
        "question_count": question_count,
        "answered": answered,
        "new_count": new_count,
        "attempts": total_attempts,
        "correct": correct_latest,
        "accuracy": round(correct_attempts / total_attempts * 100, 1) if total_attempts else 0,
        "wrong_count": wrong_count,
        "today_wrong_count": today_wrong_count,
        "by_type": by_type,
        "mastered_count": mastered_count,
        "key_count": key_count,
        "favorite_count": favorite_count,
        "slain_count": slain_count,
    }


async def bulk_bank_stats(db: AsyncSession, bank_ids: list[str]) -> dict[str, dict]:
    """批量统计（list_banks 用）：固定 3 条聚合查询 + 内存组装，消除逐库 bank_stats 的 N+1。

    返回 {bank_id: 与 bank_stats 同构的 dict}，口径与单库版一致。
    """
    out: dict[str, dict] = {
        bid: {
            "question_count": 0,
            "answered": 0,
            "new_count": 0,
            "attempts": 0,
            "correct": 0,
            "accuracy": 0,
            "wrong_count": 0,
            "today_wrong_count": 0,
            "by_type": {},
            "mastered_count": 0,
            "key_count": 0,
            "favorite_count": 0,
            "slain_count": 0,
        }
        for bid in bank_ids
    }
    if not bank_ids:
        return out

    from app.services.prefs import local_date_of, local_today, parse_dt

    today = local_today()
    threshold = await get_mastery_threshold(db)

    # 1) 全量作答次数/正确次数（GROUP BY bank_id 单条聚合）
    totals = (
        await db.execute(
            select(
                BankAttempt.bank_id.label("bid"),
                func.count().label("n"),
                func.sum(case((BankAttempt.passed.is_(True), 1), else_=0)).label("ok"),
            )
            .where(BankAttempt.bank_id.in_(bank_ids), BankAttempt.is_revoked.is_(False))
            .group_by(BankAttempt.bank_id)
        )
    ).all()
    attempts_by_bank = {r.bid: (int(r.n or 0), int(r.ok or 0)) for r in totals}

    # 2) 每题最近一次作答（窗口函数 rn=1，一次取全部库；排除已撤回）
    rn = func.row_number().over(
        partition_by=BankAttempt.question_id, order_by=BankAttempt.created_at.desc()
    ).label("rn")
    ranked = (
        select(
            BankAttempt.bank_id.label("bid"),
            BankAttempt.question_id.label("qid"),
            BankAttempt.passed.label("ok"),
            BankAttempt.is_doubtful.label("is_doubtful"),
            BankAttempt.created_at.label("created_at"),
            rn,
        )
        .where(BankAttempt.bank_id.in_(bank_ids), BankAttempt.is_revoked.is_(False))
        .subquery()
    )
    latest_rows = (
        await db.execute(
            select(
                ranked.c.bid,
                ranked.c.qid,
                ranked.c.ok,
                ranked.c.is_doubtful,
                ranked.c.created_at,
            ).where(ranked.c.rn == 1)
        )
    ).all()
    latest_by_bank: dict[str, dict[str, object]] = {}
    for r in latest_rows:
        latest_by_bank.setdefault(r.bid, {})[r.qid] = r

    # 3) 题目轻量列一次拉全（分布/指纹均在内存计算，不拉解析长文本）
    q_rows = (
        await db.execute(
            select(
                BankQuestion.bank_id.label("bid"),
                BankQuestion.id.label("qid"),
                BankQuestion.qtype.label("qtype"),
                BankQuestion.title.label("title"),
                BankQuestion.options.label("options"),
                BankQuestion.answer.label("answer"),
                BankQuestion.is_key.label("is_key"),
                BankQuestion.is_favorite.label("is_favorite"),
                BankQuestion.is_slain.label("is_slain"),
            ).where(BankQuestion.bank_id.in_(bank_ids))
        )
    ).all()
    qs_by_bank: dict[str, list] = {}
    for r in q_rows:
        qs_by_bank.setdefault(r.bid, []).append(r)

    # 4) 掌握度：全部库的未撤回答作按时间倒序，内存计算每题连续通过（排除存疑，与 mastered_question_ids 同口径）
    attempt_rows = (
        await db.execute(
            select(
                BankAttempt.bank_id,
                BankAttempt.question_id,
                BankAttempt.passed,
                BankAttempt.is_doubtful,
            )
            .where(BankAttempt.bank_id.in_(bank_ids), BankAttempt.is_revoked.is_(False))
            .order_by(BankAttempt.created_at.desc(), BankAttempt.id.desc())
        )
    ).all()
    attempts_by_bank_mastery: dict[str, list[tuple[str, bool]]] = {}
    for r in attempt_rows:
        attempts_by_bank_mastery.setdefault(r.bank_id, []).append(
            (str(r.question_id), bool(r.passed) and not bool(r.is_doubtful))
        )

    for bid, stats in out.items():
        qs = qs_by_bank.get(bid, [])
        latest = latest_by_bank.get(bid, {})
        stats["question_count"] = len(qs)
        stats["answered"] = len(latest)
        stats["wrong_count"] = sum(
            1 for r in latest.values() if (not r.ok) or getattr(r, "is_doubtful", False)
        )
        today_wrong_n = 0
        for r in latest.values():
            if (not r.ok) or getattr(r, "is_doubtful", False):
                created = parse_dt(r.created_at) if r.created_at else None
                if created is not None and local_date_of(created) == today:
                    today_wrong_n += 1
        stats["today_wrong_count"] = today_wrong_n
        stats["correct"] = sum(
            1 for r in latest.values() if r.ok is True and not r.is_doubtful
        )
        mastered_ids = _mastered_from_attempts(
            attempts_by_bank_mastery.get(bid, []), threshold
        )
        stats["mastered_count"] = sum(1 for r in qs if r.qid in mastered_ids)
        stats["key_count"] = sum(1 for r in qs if bool(r.is_key))
        stats["favorite_count"] = sum(1 for r in qs if bool(r.is_favorite))
        stats["slain_count"] = sum(1 for r in qs if bool(r.is_slain))
        by_type: dict[str, dict] = {}
        wrong_ids = {qid for qid, r in latest.items() if (not r.ok) or r.is_doubtful}
        for r in qs:
            slot = by_type.setdefault(r.qtype, {"total": 0, "wrong": 0})
            slot["total"] += 1
            if r.qid in wrong_ids:
                slot["wrong"] += 1
        stats["by_type"] = by_type

        total_attempts, correct_attempts = attempts_by_bank.get(bid, (0, 0))
        stats["attempts"] = total_attempts
        stats["accuracy"] = (
            round(correct_attempts / total_attempts * 100, 1) if total_attempts else 0
        )

        # new_count 与 draw_round("new") 同口径：指纹去重后从未作答的题数
        new_count = len(qs)
        if qs and latest:
            fp_by_id = {r.qid: _question_dedup_key(r) for r in qs}
            answered_fp = {fp_by_id[qid] for qid in latest if qid in fp_by_id}
            new_count = len({key for key in fp_by_id.values() if key not in answered_fp})
        stats["new_count"] = new_count
    return out


def _question_dedup_key(q: BankQuestion) -> tuple:
    """提取题目内容归一化指纹，用于识别完全相同的题目。

    含 answer：题干/选项相同但正确答案不同的变体是不同题目（做新题模式不能跳过）。
    """
    norm_title = " ".join((q.title or "").split())
    norm_opts = ()
    if q.qtype != QUESTION_JUDGE and q.options:
        try:
            raw_opts = json.loads(q.options)
            if isinstance(raw_opts, list):
                norm_opts = tuple(" ".join(str(o).split()) for o in raw_opts if str(o).strip())
        except Exception:
            norm_opts = (" ".join(q.options.split()),)
    return (q.qtype, norm_title, norm_opts, " ".join((q.answer or "").split()))


def _dedup_question_list(questions: list[BankQuestion]) -> list[BankQuestion]:
    """对题目列表按内容指纹去重，保留首次出现的题目，保证同一套题内无重复题。"""
    seen = set()
    unique = []
    for q in questions:
        key = _question_dedup_key(q)
        if key not in seen:
            seen.add(key)
            unique.append(q)
    return unique


async def draw_round(
    db: AsyncSession, bank: QuestionBank, mode: str, size: int
) -> tuple[list[BankQuestion], int]:
    """抽一轮题：(题目列表, 当前模式候选池大小)。

    模式说明：
    - "new": 做新题模式（仅包含从未作答过的新题）
    - "wrong": 错题重刷模式（仅包含当前错题池中的题目）
    - "today_wrong": 今日错题模式（错题池中最近一次未撤回作答发生在本地今天的题）
    - "essay": 主观题模式（仅抽简答/主观题，参考答案自查）
    - "all" / "random": 做题模式（全量题库随机抽取，含新题与复习题）

    去重保障：
    同一套题内部通过 _dedup_question_list 严格去重，绝不出现完全相同的重复题目。
    """
    from app.core.db import read_snapshot

    # 多查询共享 WAL 快照（v0.5.8 体检 P2）：候选池两次查询之间不再被并发写撕开口径
    async with read_snapshot(db):
        return await _draw_round_snapshot(db, bank, mode, size)


async def _draw_round_snapshot(
    db: AsyncSession, bank: QuestionBank, mode: str, size: int
) -> tuple[list[BankQuestion], int]:
    all_questions = (
        await db.scalars(
            select(BankQuestion)
            .where(BankQuestion.bank_id == bank.id)
            .order_by(BankQuestion.seq)
        )
    ).all()
    # 非背题模式默认过滤缺答案客观题（无法判分；背题/编辑/AI 补答案仍可见）
    if mode != "recite":
        all_questions = [q for q in all_questions if _has_answer_for_drill(q)]

    if mode == "wrong":
        wrong_ids = await wrong_question_ids(db, bank.id)
        wrong_id_set = set(wrong_ids)
        wrong_candidates = [q for q in all_questions if q.id in wrong_id_set]
        unique_candidates = _dedup_question_list(wrong_candidates)
    elif mode == "today_wrong":
        from app.services.prefs import local_date_of, local_today, parse_dt

        today = local_today()
        latest = await latest_attempts(db, bank.id)
        today_wrong_ids = set()
        for qid, att in latest.items():
            if att.passed and not getattr(att, "is_doubtful", False):
                continue
            created = parse_dt(att.created_at) if att.created_at else None
            if created is not None and local_date_of(created) == today:
                today_wrong_ids.add(qid)
        today_wrong_candidates = [q for q in all_questions if q.id in today_wrong_ids]
        unique_candidates = _dedup_question_list(today_wrong_candidates)
    elif mode == "new":
        latest = await latest_attempts(db, bank.id)
        attempted_ids = set(latest.keys())
        attempted_keys = {_question_dedup_key(q) for q in all_questions if q.id in attempted_ids}
        new_candidates = [
            q for q in all_questions
            if q.id not in attempted_ids and _question_dedup_key(q) not in attempted_keys
        ]
        unique_candidates = _dedup_question_list(new_candidates)
    elif mode == "essay":
        essay_candidates = [q for q in all_questions if q.qtype == QUESTION_ESSAY]
        unique_candidates = _dedup_question_list(essay_candidates)
    else:  # "all" or "random" 做题模式
        unique_candidates = _dedup_question_list(all_questions)

    pool_size = len(unique_candidates)
    if not unique_candidates:
        return [], 0

    if size and pool_size > size:
        picked = random.sample(unique_candidates, size)
    else:
        picked = list(unique_candidates)
        random.shuffle(picked)

    return picked, pool_size


async def _record_tombstones(db: AsyncSession, kind: str, object_ids: list[str]) -> None:
    """记录同步删除墓碑（v0.5.8 体检 P1）：push 携带 → 云端对已删条目真删除并持久化
    墓碑；pull 侧据其抑制「云端 upsert 快照把已删数据拉回复活」。幂等（OR IGNORE）。"""
    ids = [str(i) for i in object_ids if i]
    if not ids:
        return
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    now = utcnow_iso()
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        await db.execute(
            sqlite_insert(SyncTombstone).on_conflict_do_nothing(),
            [{"object_id": oid, "kind": kind, "deleted_at": now} for oid in chunk],
        )


async def delete_bank(db: AsyncSession, bank: QuestionBank) -> None:
    """级联删除：作答流水 → 题目 → 题库 → 归档目录。

    目录先改名 banks/.trash-{id} 再删：rmtree 中途崩溃不会留下"看似完好"的半删目录。
    全程持写锁防止与并发追加、替换或作答提交冲突。
    """
    async with _bank_lock(bank.id):
        # 锁内重查存在性（v0.5.3 体检 P3）：调用方在锁外加载，与并发删除竞态时
        # db.delete 一个已消失的行会 commit 异常 500
        fresh = await db.get(QuestionBank, bank.id, populate_existing=True)
        if fresh is None:
            return
        # 删除墓碑（v0.5.8 体检 P1）：否则云端 upsert-only 快照会在下次 pull 时复活整库
        qids = (
            await db.scalars(
                select(BankQuestion.id).where(BankQuestion.bank_id == bank.id)
            )
        ).all()
        await _record_tombstones(db, "bank_question", [str(x) for x in qids])
        attempt_ids = await db.scalars(select(BankAttempt.id).where(BankAttempt.bank_id == bank.id))
        await _record_tombstones(db, "bank_attempt", list(attempt_ids))
        await _record_tombstones(db, "bank", [bank.id])
        # 不从 _bank_locks pop（v0.5.2 体检 P3）：已排队的协程持旧锁对象时，
        # pop 会让新请求建新锁立刻获得 → 同一 bank 两段并行临界区
        await db.execute(
            BankAttempt.__table__.delete().where(BankAttempt.bank_id == bank.id)
        )
        await db.execute(
            BankQuestion.__table__.delete().where(BankQuestion.bank_id == bank.id)
        )
        await db.delete(bank)
        await db.commit()

    bank_dir = settings.data_dir / "banks" / bank.id
    trash_dir = settings.data_dir / "banks" / f".trash-{bank.id}"
    if not bank_dir.exists():
        return
    try:
        shutil.rmtree(trash_dir, ignore_errors=True)  # 清掉历史残留的同名回收目录
        bank_dir.rename(trash_dir)
    except OSError as e:
        # 改名失败（如归档被占用）仅记录，直接兜底原地删除，不阻断删除请求
        logger.warning("bank %s archive rename to trash failed: %r", bank.id, e)
        shutil.rmtree(bank_dir, ignore_errors=True)
        return
    shutil.rmtree(trash_dir, ignore_errors=True)


DEFAULT_BANK_AI_PROMPT = load_prompt("bank_default_ai")


def build_explain_messages(
    bank: QuestionBank,
    question: BankQuestion,
    picked_letters: list[str],
    profile_text: str = "",
) -> list[dict]:
    sys_prompt = (bank.ai_prompt or "").strip() or DEFAULT_BANK_AI_PROMPT
    if profile_text and profile_text.strip():
        sys_prompt = f"{sys_prompt}\n\n{profile_text.strip()}"

    options = json.loads(question.options) if question.options else []
    LETTERS = ["A", "B", "C", "D", "E", "F", "G", "H"]
    if question.qtype == QUESTION_JUDGE:
        opts_formatted = "A. 正确\nB. 错误"
    elif question.qtype == QUESTION_ESSAY:
        opts_formatted = "（主观题，无选项）"
    else:
        opts_formatted = "\n".join(
            f"{LETTERS[i]}. {opt}" for i, opt in enumerate(options) if opt and opt.strip()
        ) or "（无选项列表）"

    correct_display = format_correct_answer(question)
    type_display = {
        QUESTION_SINGLE: "单选题",
        QUESTION_MULTI: "多选题",
        QUESTION_JUDGE: "判断题",
        QUESTION_ESSAY: "简答/主观题",
    }.get(question.qtype, question.qtype)

    if question.qtype == QUESTION_JUDGE:
        student_display = "、".join(
            "正确" if x.upper() == "A" else "错误" if x.upper() == "B" else x
            for x in picked_letters
        ) or "（未选）"
    elif question.qtype == QUESTION_ESSAY:
        student_display = "".join(picked_letters).strip() or "（未作答）"
    else:
        student_display = "、".join(sorted(x.upper() for x in picked_letters)) or "（未选）"

    user_content = render_prompt(
        "bank_explain",
        TYPE=type_display,
        TITLE=question.title,
        OPTIONS=opts_formatted,
        CORRECT=correct_display,
        EXPLANATION=question.explanation or "（暂无原题解析）",
        PICKED=student_display,
    )

    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_content},
    ]


POLISH_SYSTEM_PROMPT = load_prompt("bank_polish")


async def polish_prompt_with_llm(
    db: AsyncSession, prompt: str, bank_name: str = ""
) -> str:
    source_prompt = prompt.strip() or DEFAULT_BANK_AI_PROMPT
    user_msg = f"题库名称：{bank_name or '综合题库'}\n\n待润色的原提示词：\n{source_prompt}"
    adapter = await create_adapter_from_settings(db, scene="generation")
    result = await adapter.chat([
        {"role": "system", "content": POLISH_SYSTEM_PROMPT},
        {"role": "user", "content": user_msg},
    ])
    return result.strip()


# ---------------- AI 补答案 / 解析（v0.6.0） ----------------

_AI_FILL_SYSTEM_PROMPT = (
    "你是严谨的题库编校助手。请根据题目内容给出正确答案与解析。\n"
    "要求：\n"
    "1. answer：单选题填单个大写字母；多选题填大写字母并以英文逗号分隔（如 A,C）；"
    "判断题填「正确」或「错误」；简答/主观题填简洁的参考答案要点。\n"
    "2. explanation 使用中文；数学公式保留 LaTeX 原文。\n"
    "3. 只输出 JSON 对象：{\"answer\": \"...\", \"explanation\": \"...\"}，不要输出其他文字或代码块标记。"
)


class _AiFillResult(BaseModel):
    answer: str = ""
    explanation: str = ""


def _normalize_ai_answer(qtype: str, raw: str, row: int) -> str:
    """AI 返回答案归一化：兼容 AC / A、C / A.C 等写法；主观题保留原文。"""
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


def _format_ai_fill_options(qtype: str, options_json: str) -> str:
    if qtype == QUESTION_JUDGE:
        return "A. 正确\nB. 错误"
    if qtype == QUESTION_ESSAY:
        return "（主观题，无选项）"
    try:
        opts = json.loads(options_json) if options_json else []
    except Exception:  # noqa: BLE001
        opts = []
    if not isinstance(opts, list):
        opts = []
    lines = [
        f"{chr(65 + i)}. {str(opt).strip()}"
        for i, opt in enumerate(opts[:8])
        if str(opt).strip()
    ]
    return "\n".join(lines) or "（无选项）"


async def ai_fill_bank(
    db: AsyncSession,
    bank: QuestionBank,
    scope: str = "missing",
    style: str = "normal",
    limit: int = 20,
) -> dict:
    """逐题串行调用 LLM 补全/重写答案与解析。

    - missing：仅补 answer 为空或 explanation 为空的题，且只写缺失字段
    - all：重写 answer 与 explanation
    - minimal：解析截断至 ≤30 字；normal：常规解析
    单题失败计入 failed 不中断；返回 {updated, failed, remaining, errors}。
    未配置 LLM 时由 create_adapter_from_settings 抛 LLMNotConfiguredError（API 转 400）。
    """
    bank_id = bank.id
    # 未配置 LLM：先构建适配器，抛 LLMError（含 LLMNotConfiguredError）
    adapter = await create_adapter_from_settings(db, scene="generation")

    rows = (
        await db.execute(
            select(
                BankQuestion.id,
                BankQuestion.seq,
                BankQuestion.qtype,
                BankQuestion.title,
                BankQuestion.options,
                BankQuestion.answer,
                BankQuestion.explanation,
                BankQuestion.updated_at,
            )
            .where(BankQuestion.bank_id == bank_id)
            .order_by(BankQuestion.seq)
        )
    ).all()
    candidates: list[dict] = []
    for r in rows:
        answer_text = (r.answer or "").strip()
        explanation_text = (r.explanation or "").strip()
        if scope == "missing" and answer_text and explanation_text:
            continue
        candidates.append(
            {
                "id": r.id,
                "seq": r.seq,
                "qtype": r.qtype,
                "title": r.title,
                "options": r.options or "[]",
                "answer": answer_text,
                "explanation": explanation_text,
                "updated_at": str(r.updated_at or ""),
            }
        )
        if len(candidates) >= limit:
            break
    # 释放读事务，避免串行 LLM 长调用期间占用 SQLite 快照
    await db.rollback()

    updated = 0
    failed = 0
    errors: list[str] = []

    type_label = {
        QUESTION_SINGLE: "单选题",
        QUESTION_MULTI: "多选题",
        QUESTION_JUDGE: "判断题",
        QUESTION_ESSAY: "简答/主观题",
    }
    style_instruction = (
        "解析（explanation）必须精简为不超过 30 字的核心依据。"
        if style == "minimal"
        else "解析（explanation）写 1-3 句常规中文解析，说明判断依据与易错点。"
    )
    system_prompt = f"{_AI_FILL_SYSTEM_PROMPT}\n4. {style_instruction}"

    for cand in candidates:
        need_answer = scope == "all" or not cand["answer"]
        need_explanation = scope == "all" or not cand["explanation"]
        user_content = (
            f"题型：{type_label.get(cand['qtype'], cand['qtype'])}\n"
            f"题干：{cand['title']}\n"
            f"选项：\n{_format_ai_fill_options(cand['qtype'], cand['options'])}\n"
            f"当前答案：{cand['answer'] or '（缺）'}\n"
            f"当前解析：{cand['explanation'] or '（缺）'}\n"
            "请严格输出 JSON 对象。"
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        try:
            result = await adapter.chat_json(messages, schema=_AiFillResult)
            new_answer: str | None = None
            new_explanation: str | None = None
            if need_answer:
                try:
                    new_answer = _normalize_ai_answer(cand["qtype"], result.answer, cand["seq"])
                except BankParseError as e:
                    raise ValueError(f"模型返回答案无效：{e}") from e
            if need_explanation:
                exp = (result.explanation or "").strip()
                if not exp:
                    raise ValueError("模型未返回解析")
                if style == "minimal" and len(exp) > 30:
                    exp = exp[:30]
                new_explanation = exp
        except Exception as e:  # noqa: BLE001
            failed += 1
            msg = getattr(e, "message", None) or str(e) or type(e).__name__
            errors.append(f"第 {cand['seq']} 题：{msg}")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            continue

        try:
            async with _bank_lock(bank_id):
                fresh = await db.get(BankQuestion, cand["id"], populate_existing=True)
                if fresh is None:
                    raise ValueError("题目已被移除")
                # AI 生成期间人工可能已修改题目：版本不一致则丢弃旧结果，避免覆盖新编辑
                if str(fresh.updated_at or "") != str(cand.get("updated_at") or ""):
                    raise ValueError("题目在 AI 生成期间已被修改，已跳过写回")
                changed = False
                if (
                    new_answer is not None
                    and (scope == "all" or not (fresh.answer or "").strip())
                ):
                    fresh.answer = new_answer
                    fresh.answer_raw = (
                        ("正确" if new_answer == "A" else "错误")
                        if fresh.qtype == QUESTION_JUDGE
                        else new_answer
                        if fresh.qtype == QUESTION_ESSAY
                        else new_answer.replace(",", "、")
                    )
                    changed = True
                if (
                    new_explanation is not None
                    and (scope == "all" or not (fresh.explanation or "").strip())
                ):
                    fresh.explanation = new_explanation
                    changed = True
                if changed:
                    fresh.updated_at = utcnow_iso()
                    await db.commit()
                    updated += 1
                else:
                    await db.rollback()
        except Exception as e:  # noqa: BLE001
            failed += 1
            msg = getattr(e, "message", None) or str(e) or type(e).__name__
            errors.append(f"第 {cand['seq']} 题：保存失败（{msg}）")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    # remaining = 仍缺答案或解析的题数（全库口径）
    remain_rows = (
        await db.execute(
            select(BankQuestion.answer, BankQuestion.explanation).where(
                BankQuestion.bank_id == bank_id
            )
        )
    ).all()
    remaining = sum(
        1
        for r in remain_rows
        if not (r.answer or "").strip() or not (r.explanation or "").strip()
    )
    await db.rollback()

    return {
        "updated": updated,
        "failed": failed,
        "remaining": remaining,
        "errors": errors,
    }

