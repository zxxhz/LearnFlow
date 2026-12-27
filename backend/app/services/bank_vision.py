"""扫描版 PDF 题库解析（v0.6.0）：复用视觉 LLM 链路转写为结构化题目，不引入重型 OCR 依赖。

文字层 PDF 仍由 services.bank.parse_bank 零 LLM 直接解析；本模块只在检测到扫描版 /
图片型 PDF 时由异步 API 层调用。页面栅格化与 LLM 调用失败全部转 BankParseError（API 转 400）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from app.services.bank import (
    MAX_BANK_BYTES,
    BankParseError,
    _build_question,
    _clean,
    _no_questions_error,
    _parse_text_questions,
    build_bank_report,
    parse_bank,
    parse_bank_bundles,
)
from app.services.images import build_vision_messages
from app.services.llm import create_adapter_from_settings
from app.services.llm.errors import LLMError, LLMNotConfiguredError
from app.services.pdf_extract import (
    MAX_OCR_PAGES,
    extract_pdf_text,
    pdf_needs_ocr,
    rasterize_pdf_to_data_urls,
)

logger = logging.getLogger(__name__)

SCANNED_PDF_HINT = (
    "扫描版 PDF 无法直接解析：请配置支持视觉的模型，或先转为可复制文本 / 用粘贴切题"
)

_SCANNED_PDF_SYSTEM_PROMPT = """你是严谨的题库录入助手。请从所给扫描版试卷页面图片中提取全部题目，并只输出一个 JSON 对象。

输出格式（严格 JSON，不要输出任何解释文字或 Markdown 代码块）：
{"questions": [
  {
    "qtype": "单选题 | 多选题 | 判断题 | 简答题",
    "title": "题干文本",
    "options": ["选项A内容", "选项B内容", "..."],
    "answer": "A 或 A,C 或 正确/错误 或 简答题参考答案；图片中未给出答案时留空字符串",
    "explanation": "解析文本；图片中没有解析时留空字符串",
    "difficulty": "简单 | 普通 | 困难；无法判断时留空字符串"
  }
]}

规则：
1. 按试卷顺序提取全部题目；不要编造题目，也不要遗漏。
2. options 按 A、B、C… 顺序给出选项纯文本，不要带 "A." / "A、" 等前缀；判断题与简答题 options 为空数组。
3. answer 只填选项字母（多选大写字母以英文逗号分隔，如 A,C）或判断题写「正确」/「错误」；简答题给出参考答案原文；若图片未显示答案，必须留空，绝不猜测。
4. explanation 忠实原文解析，没有就留空；数学公式保留 LaTeX 原文。
5. 看不清或信息不足的题目仍按字段填写，不要输出 JSON 以外的内容。"""


class BankVisionQuestion(BaseModel):
    qtype: str = ""
    title: str = ""
    options: list[Any] | dict[str, Any] | str | None = None
    answer: str | list[Any] | None = ""
    explanation: str = ""
    difficulty: str = ""

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, value):
        if isinstance(value, dict):
            data = dict(value)
            if not data.get("qtype"):
                data["qtype"] = data.get("type") or data.get("question_type") or ""
            if not data.get("title"):
                data["title"] = data.get("question") or data.get("stem") or ""
            if not data.get("explanation"):
                data["explanation"] = data.get("analysis") or ""
            return data
        return value

    @field_validator("qtype", "title", "explanation", "difficulty", mode="before")
    @classmethod
    def _coerce_text(cls, v):
        if v is None:
            return ""
        return str(v)

    @field_validator("answer", mode="before")
    @classmethod
    def _coerce_answer(cls, v):
        if v is None:
            return ""
        if isinstance(v, (list, tuple)):
            return ",".join(str(x).strip() for x in v if str(x).strip())
        return str(v)


class BankVisionParseResult(BaseModel):
    """视觉模型返回结构：兼容 {"questions":[...]} / 顶层数组 / {"items":[...]}。"""

    questions: list[BankVisionQuestion] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _wrap_variants(cls, value):
        if isinstance(value, list):
            return {"questions": value}
        if isinstance(value, dict):
            if isinstance(value.get("questions"), list):
                return value
            for key in ("items", "data", "result", "list"):
                if isinstance(value.get(key), list):
                    return {"questions": value[key]}
            if any(k in value for k in ("title", "qtype", "question")):
                return {"questions": [value]}
        return value


def _coerce_options(raw: object) -> list[str]:
    """视觉模型 options 字段归一为按 A-H 顺序的纯文本列表。"""
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [_clean(v) for _, v in sorted(raw.items(), key=lambda kv: str(kv[0])) if _clean(v)]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return _coerce_options(parsed)
            except Exception:  # noqa: BLE001
                pass
        return [line.strip() for line in s.splitlines() if line.strip()]
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            text = _clean(item)
            if text:
                out.append(text)
        return out
    return []


async def parse_scanned_pdf_bank(
    db, data: bytes, filename: str
) -> tuple[list[dict], list[dict]]:
    """扫描版 PDF → 视觉 LLM 转写题目 → 落库字典列表 + skipped。

    失败（未配置 / 无视觉能力 / 模型异常）统一抛 BankParseError，API 层转 400 清晰中文提示。
    """
    try:
        adapter = await create_adapter_from_settings(db, scene="generation")
    except LLMNotConfiguredError as e:
        logger.info("scanned pdf bank parse: LLM not configured")
        raise BankParseError(f"{SCANNED_PDF_HINT}（{e.message}）") from e
    except LLMError as e:
        logger.warning("scanned pdf bank parse: adapter unavailable: %s", e.message)
        raise BankParseError(f"{SCANNED_PDF_HINT}（{e.message}）") from e
    except Exception as e:  # noqa: BLE001
        logger.warning("scanned pdf bank parse: adapter init failed: %r", e)
        raise BankParseError(SCANNED_PDF_HINT) from e

    try:
        # 栅格化是 CPU/内存重活：放线程池，避免阻塞事件循环
        data_urls = await asyncio.to_thread(rasterize_pdf_to_data_urls, data, MAX_OCR_PAGES)
    except HTTPException:
        # 超过 MAX_OCR_PAGES 时 rasterize 抛出友好 400（沿用既有提示分批导入）
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("scanned pdf rasterize failed (%s): %r", filename, e)
        raise BankParseError(f"扫描版 PDF 页面渲染失败（{filename}）：文件可能已损坏或加密") from e
    if not data_urls:
        raise BankParseError("扫描版 PDF 未能渲染出任何页面")

    instruction = (
        f"请提取以下扫描版 PDF（{filename}，共 {len(data_urls)} 页）中的全部试题，"
        "严格按系统要求输出 JSON 对象。"
    )
    messages = build_vision_messages(_SCANNED_PDF_SYSTEM_PROMPT, instruction, data_urls)
    try:
        result = await adapter.chat_json(messages, schema=BankVisionParseResult)
    except LLMNotConfiguredError as e:
        raise BankParseError(f"{SCANNED_PDF_HINT}（{e.message}）") from e
    except LLMError as e:
        logger.warning("scanned pdf vision parse failed: %s", e.message)
        raise BankParseError(f"{SCANNED_PDF_HINT}（模型调用失败：{e.message}）") from e
    except Exception as e:  # noqa: BLE001
        # 常见根因：当前模型不支持 image content part（纯文本模型）
        logger.exception("scanned pdf vision parse failed")
        detail = str(e)[:160] or type(e).__name__
        raise BankParseError(
            f"{SCANNED_PDF_HINT}（模型调用失败：{detail}）"
        ) from e

    questions: list[dict] = []
    skipped: list[dict] = []
    for row, item in enumerate(result.questions, start=1):
        q, reason = _build_question(
            row=row,
            qtype_raw=item.qtype,
            title=item.title,
            options=_coerce_options(item.options),
            answer_input=_clean(item.answer),
            explanation=item.explanation,
            difficulty=item.difficulty,
            default_difficulty="普通",
            images=None,
        )
        if reason:
            skipped.append({"row": row, "reason": reason})
            continue
        q["seq"] = len(questions) + 1
        questions.append(q)
    return questions, skipped


def parse_bank_with_vision(db, data: bytes, filename: str) -> tuple[list[dict], dict]:
    """同步解析入口（仅非 PDF：xls/xlsx/csv/json/md/txt，供后台线程直接调用）。

    PDF 需要异步文字层提取或视觉 LLM 转写，同步入口无法完成，遇到 PDF 会明确
    抛出 RuntimeError；异步调用方请统一使用 parse_bank_with_vision_async
    （内部把非 PDF 的同步解析放到线程池，避免阻塞事件循环）。
    """
    if len(data) > MAX_BANK_BYTES:
        raise BankParseError("题库文件过大（上限 20MB）")

    low_name = (filename or "").lower()
    if not low_name.endswith(".pdf"):
        return parse_bank(data, filename)
    raise RuntimeError("PDF 题库解析必须使用异步入口 parse_bank_with_vision_async")


async def _parse_pdf_bank_with_vision(db, data: bytes, filename: str) -> tuple[list[dict], dict]:
    try:
        text, page_count = await asyncio.to_thread(extract_pdf_text, data)
    except Exception as e:  # noqa: BLE001
        raise BankParseError(f"PDF 文件无法解析（{e}）") from e

    if not (text or "").strip() or pdf_needs_ocr(text, page_count):
        questions, skipped = await parse_scanned_pdf_bank(db, data, filename)
        if not questions:
            raise _no_questions_error(skipped)
        return questions, build_bank_report(questions, skipped, filename, None)

    questions, skipped = await asyncio.to_thread(_parse_text_questions, text)
    if not questions:
        raise _no_questions_error(skipped)
    return questions, build_bank_report(questions, skipped, filename, None)


async def parse_bank_with_vision_async(db, data: bytes, filename: str) -> tuple[list[dict], dict]:
    """异步入口：非 PDF 的同步解析（大表格）放到线程池，避免冻结事件循环。"""
    if len(data) > MAX_BANK_BYTES:
        raise BankParseError("题库文件过大（上限 20MB）")
    low_name = (filename or "").lower()
    if not low_name.endswith(".pdf"):
        return await asyncio.to_thread(parse_bank, data, filename)
    return await _parse_pdf_bank_with_vision(db, data, filename)


async def parse_bank_bundles_with_vision_async(
    db, data: bytes, filename: str
) -> list[dict]:
    """解析为若干题库包（多题库备份 JSON 拆多个）；PDF 走文字层/视觉转写。"""
    if len(data) > MAX_BANK_BYTES:
        raise BankParseError("题库文件过大（上限 20MB）")
    low_name = (filename or "").lower()
    if not low_name.endswith(".pdf"):
        return await asyncio.to_thread(parse_bank_bundles, data, filename)
    questions, report = await _parse_pdf_bank_with_vision(db, data, filename)
    return [
        {
            "name": report["name"],
            "questions": questions,
            "skipped": report.get("skipped") or [],
            "is_backup": False,
        }
    ]
