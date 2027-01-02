"""云端独立题库路由（批次 3 第二轮）。

对接现有前端 /api/banks 全量 DTO；全部数据落租户 ``learnflow.db``；
模型调用走 ``ModelCaller`` 记录 ``model_attempts``；不依赖桌面后端、旧隧道或 ``relay.db``。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import text

from learnflow_core import bank as logic
from learnflow_core.recompute import RecomputeKind
from server.recompute_service import RecomputeFailedError, run_recompute
from learnflow_core.prompt import load_prompt, render_prompt

from server import bank_store as store
from server.admin_db import now_iso
from server.api_courses import _request_id
from server.api_generation import (
    SSE_HEADERS,
    _error_json,
    _model_error_response,
    _peek_cached_idempotent,
)
from server.api_practice import _persist_idempotent
from server.bank_store import (
    BankConflictError,
    BankNotFoundError,
    attempt_result,
    question_out,
    wrong_out,
)
from server.course_store import canonical_digest
from server.model_client import ModelCaller, ModelError
from server.practice_store import new_id
from server.tenant_config import ModelConfigError, load_llm_runtime_config
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_bank")
router = APIRouter(tags=["bank"])

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_BANK_IMAGE_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_BANK_IMAGES = logic.MAX_BANK_IMAGES


# ----------------------------------------------------
# 请求模型（对齐 backend/app/schemas/bank.py）
# ----------------------------------------------------
class ParsedTextQuestionItem(BaseModel):
    qtype: str = "single"
    title: str
    options: list[str] = []
    answer: str = "A"
    difficulty: str = "普通"
    explanation: str = ""


class PasteParseRequest(BaseModel):
    text: str = Field(max_length=400_000)


class PasteParseResponse(BaseModel):
    bank_title: str
    questions: list[ParsedTextQuestionItem]


class PasteImportRequest(BaseModel):
    name: str
    questions: list[ParsedTextQuestionItem]
    bank_course_id: Optional[str] = None
    document_id: Optional[str] = None


class BankAddQuestionsRequest(BaseModel):
    questions: list[ParsedTextQuestionItem]


class BankCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    bank_course_id: str = ""

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("题库名称不能为空")
        return s[:200]


class BankUpdateIn(BaseModel):
    name: Optional[str] = None
    ai_prompt: Optional[str] = None
    bank_course_id: Optional[str] = None
    chapter_order: Optional[int] = Field(default=None, ge=0)
    sort_order: Optional[int] = Field(default=None, ge=0)
    document_id: Optional[str] = None
    question_count: Optional[int] = Field(default=None, ge=0)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("题库名称不能为空")
        return s[:200]

    @field_validator("bank_course_id", "document_id")
    @classmethod
    def _clean_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip()[:32]


class BankCourseCreateIn(BaseModel):
    name: str
    description: str = ""
    linked_course_id: str = ""

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("题库课程名称不能为空")
        return s[:200]

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        return (v or "").strip()[:1000]

    @field_validator("linked_course_id")
    @classmethod
    def _clean_linked(cls, v: str) -> str:
        return (v or "").strip()[:32]


class BankCourseUpdateIn(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    linked_course_id: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("题库课程名称不能为空")
        return s[:200]

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip()[:1000]

    @field_validator("linked_course_id")
    @classmethod
    def _clean_linked(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return v.strip()[:32]


class BankCourseReorderIn(BaseModel):
    bank_ids: list[str] = Field(default_factory=list)


class BankListOrderItem(BaseModel):
    kind: Literal["course", "bank"]
    id: str


class BankListReorderIn(BaseModel):
    items: list[BankListOrderItem] = Field(default_factory=list)
    course_chapters: dict[str, list[str]] = Field(default_factory=dict)


class BankRoundRequest(BaseModel):
    mode: str = Field(
        default="all",
        pattern="^(all|random|new|wrong|today_wrong|speed|recite|exam|essay)$",
    )
    size: int = Field(default=20, ge=1, le=500)

    @model_validator(mode="after")
    def _check_size_limit(self):
        limit = 500 if self.mode == "exam" else 100
        if self.size > limit:
            raise ValueError(f"size 上限为 {limit}（当前模式：{self.mode}）")
        return self


class BankCourseRoundRequest(BankRoundRequest):
    bank_ids: Optional[list[str]] = None


class BankAttemptRequest(BaseModel):
    question_id: str
    content: list[str] = Field(default_factory=list, max_length=64)
    is_doubtful: bool = False
    self_passed: Optional[bool] = None
    attempt_id: Optional[str] = Field(default=None, max_length=64)


class BankMarkIn(BaseModel):
    is_favorite: Optional[bool] = None
    is_key: Optional[bool] = None
    is_slain: Optional[bool] = None

    @model_validator(mode="after")
    def _at_least_one(self):
        if self.is_favorite is None and self.is_key is None and self.is_slain is None:
            raise ValueError("至少需要提供 is_favorite / is_key / is_slain 中的一个字段")
        return self


class BankQuestionKnowledgePointIn(BaseModel):
    knowledge_point_id: str = ""


class BankQuestionUpdateIn(BaseModel):
    title: Optional[str] = None
    options: Optional[list[str]] = None
    answer: Optional[str] = None
    explanation: Optional[str] = None
    difficulty: Optional[str] = None
    images: Optional[list[str]] = None
    recalibrate_attempts: bool = True


class BankAiFillIn(BaseModel):
    scope: Literal["missing", "all"] = "missing"
    style: Literal["minimal", "normal"] = "normal"
    limit: int = Field(default=20, ge=1, le=20)


class BankAiLinkIn(BaseModel):
    scope: Literal["wrong_unlinked", "unlinked", "wrong"] = "wrong_unlinked"
    limit: int = Field(default=20, ge=1, le=20)


class BankPromptPolishIn(BaseModel):
    prompt: str = ""
    bank_name: str = ""


class BankAiExplainIn(BaseModel):
    picked: list[str] = Field(default_factory=list)


class QuestionIdsIn(BaseModel):
    question_ids: list[str] = Field(min_length=1, max_length=50)


class AiFillResult(BaseModel):
    answer: str = ""
    explanation: str = ""


class AiLinkResult(BaseModel):
    seq: int = 0
    knowledge_point_id: str = ""


# ----------------------------------------------------
# 辅助
# ----------------------------------------------------
async def _run_write(
    workspace: Any,
    *,
    operation: str,
    request_id: Optional[str],
    digest: str,
    action: Any,
) -> JSONResponse:
    async def wrapped(db):
        try:
            return await action(db)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BankConflictError as exc:
            payload: dict[str, Any] = {"detail": exc.detail}
            if exc.conflict is not None:
                payload["conflict_source"] = "local"
                payload["conflict"] = exc.conflict
            return payload, 409
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=wrapped,
    )


def _preview_question(q: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "",
        "seq": int(q.get("seq") or 0),
        "qtype": str(q.get("qtype") or ""),
        "title": str(q.get("title") or ""),
        "options": [str(x) for x in (q.get("options") or [])],
        "difficulty": str(q.get("difficulty") or ""),
        "images": [],
        "ai_explanation": "",
        "is_favorite": False,
        "is_key": False,
        "is_slain": False,
        "mastered": False,
        "knowledge_point_id": "",
        "answer": "",
        "answer_raw": "",
        "explanation": "",
        "last_answer": "",
        "bank_id": "",
        "bank_name": "",
    }


async def _read_upload(file: UploadFile) -> tuple[bytes, str]:
    name = file.filename or "bank.xlsx"
    if not name.lower().endswith(logic.BANK_EXTENSIONS):
        raise HTTPException(
            status_code=400,
            detail=(
                "仅支持 .xls / .xlsx / .csv / .json / .md / .markdown / .txt / .pdf "
                f"题库文件，收到：{name}"
            ),
        )
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail=f"文件过大（上限 5MB）：{name}")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail=f"文件过大（上限 5MB）：{name}")
    return data, name


def _format_parsed_questions(questions: list[ParsedTextQuestionItem]) -> list[dict[str, Any]]:
    formatted = []
    for i, q in enumerate(questions, 1):
        title = q.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail=f"第 {i} 题题干不能为空")
        raw_qtype = (q.qtype or "").strip().lower()
        qtype = raw_qtype if raw_qtype in ("single", "multi", "judge", "essay") else "single"
        if qtype == "judge":
            opts: list[str] = []
            ans = (
                "A"
                if q.answer.strip().upper()
                in ("A", "TRUE", "T", "对", "正确", "1", "YES", "√", "是")
                else "B"
            )
            ans_raw = "正确" if ans == "A" else "错误"
        elif qtype == "essay":
            opts = []
            ans = q.answer.strip()
            ans_raw = ans
        else:
            raw_opts = [opt.strip() for opt in q.options if opt.strip()]
            if len(raw_opts) < 2:
                raise HTTPException(
                    status_code=400,
                    detail=f"第 {i} 题「{title[:20]}」至少需要提供 2 个非空选项",
                )
            opts = (raw_opts + [""] * 8)[:8]
            try:
                ans = logic.normalize_answer(qtype, q.answer.strip(), i, allow_empty=True)
            except logic.BankParseError as exc:
                raise HTTPException(status_code=400, detail=f"第 {i} 题：{exc}") from exc
            ans_raw = ans.replace(",", "、") if ans else ""
        formatted.append(
            {
                "seq": i,
                "qtype": qtype,
                "title": title,
                "options": opts,
                "answer": ans,
                "answer_raw": ans_raw,
                "difficulty": q.difficulty or "普通",
                "explanation": q.explanation or "",
                "images": [],
            }
        )
    return formatted


def _model_caller(workspace: Any, config: Any, operation: str) -> ModelCaller:
    return ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=new_id(),
        step_id=new_id(),
        config=config,
        chapter_index=0,
        operation=operation,
        round=1,
    )


async def _parse_upload(kind: RecomputeKind, data: bytes, **meta: Any) -> dict:
    workspace = get_current_server_workspace()
    try:
        return await run_recompute(kind, workspace.workspace_id, data, meta)
    except RecomputeFailedError as exc:
        raise HTTPException(status_code=504 if exc.status == "timeout" else 400, detail=exc.error) from exc


async def _parse_bundles(data: bytes, filename: str) -> list[dict[str, Any]]:
    parsed = await _parse_upload(RecomputeKind.BANK_PARSE, data, filename=filename, bundles=True)
    return parsed["result"]


async def _parse_one(data: bytes, filename: str) -> tuple[list[dict], dict]:
    parsed = await _parse_upload(RecomputeKind.BANK_PARSE, data, filename=filename)
    questions, report = parsed["result"]
    return questions, report


async def _ensure_bank_owned(workspace: Any, bank_id: str) -> None:
    async with workspace.session() as db:
        try:
            await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


# ----------------------------------------------------
# 导入 / 粘贴 / 文件
# ----------------------------------------------------
@router.post("/api/banks/import/analyze")
async def import_analyze(file: UploadFile = File(...)):
    data, name = await _read_upload(file)
    bundles = await _parse_bundles(data, name)
    if len(bundles) > 1 or (bundles and bundles[0].get("is_backup")):
        bank_bundles = [
            {
                "key": b["name"],
                "name": b["name"],
                "question_count": len(b["questions"]),
                "skipped_total": len(b["skipped"]),
                "by_type": logic._count_by(b["questions"], "qtype"),
                "samples": [_preview_question(q) for q in b["questions"][:3]],
            }
            for b in bundles
        ]
        first = bundles[0]
        report = logic.build_bank_report(
            first["questions"], first["skipped"], name, first["name"]
        )
        return {
            "name": first["name"],
            "source_file": report["source_file"],
            "question_count": report["question_count"],
            "skipped_total": report["skipped_total"],
            "skipped": report["skipped"],
            "by_type": report["by_type"],
            "by_difficulty": report["by_difficulty"],
            "samples": [_preview_question(q) for q in first["questions"][:5]],
            "bundles": bank_bundles,
        }
    bundle = bundles[0]
    report = logic.build_bank_report(
        bundle["questions"], bundle["skipped"], name, bundle["name"]
    )
    return {
        "name": report["name"],
        "source_file": report["source_file"],
        "question_count": report["question_count"],
        "skipped_total": report["skipped_total"],
        "skipped": report["skipped"],
        "by_type": report["by_type"],
        "by_difficulty": report["by_difficulty"],
        "samples": [_preview_question(q) for q in bundle["questions"][:5]],
        "bundles": [],
    }


@router.post("/api/banks/import")
async def import_confirm(
    request: Request,
    file: UploadFile = File(...),
    name: str = Form(""),
    document_id: str = Form(""),
    bank_course_id: str = Form(""),
):
    data, file_name = await _read_upload(file)
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "op": "import",
            "file": file_name,
            "len": len(data),
            "name": name,
            "document_id": document_id,
            "bank_course_id": bank_course_id,
        }
    )
    bundles = await _parse_bundles(data, file_name)

    async def action(db):
        doc_id = await store.normalize_document_id(db, document_id)
        bc_id = await store.normalize_bank_course_id(db, bank_course_id)
        if len(bundles) > 1 and not name.strip():
            created = []
            base_order = await store.next_chapter_order(db, bc_id) if bc_id else 0
            for idx, b in enumerate(bundles):
                report = logic.build_bank_report(
                    b["questions"], b["skipped"], file_name, b["name"]
                )
                created.append(
                    await store.create_bank(
                        db,
                        workspace,
                        b["questions"],
                        report,
                        data,
                        document_id=doc_id,
                        bank_course_id=bc_id,
                        chapter_order=(base_order + idx) if bc_id else 0,
                    )
                )
            return await store.bank_out_one(db, created[0]), 200
        bundle = bundles[0]
        report = logic.build_bank_report(
            bundle["questions"], bundle["skipped"], file_name, bundle["name"]
        )
        if name.strip():
            report["name"] = name.strip()
        bank = await store.create_bank(
            db,
            workspace,
            bundle["questions"],
            report,
            data,
            document_id=doc_id,
            bank_course_id=bc_id,
        )
        return await store.bank_out_one(db, bank), 200

    return await _run_write(
        workspace,
        operation="banks.import",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/banks/import-bundles")
async def import_bundles(
    request: Request,
    file: UploadFile = File(...),
    document_id: str = Form(""),
    bank_course_id: str = Form(""),
    new_course_name: str = Form(""),
):
    data, file_name = await _read_upload(file)
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "op": "import_bundles",
            "file": file_name,
            "len": len(data),
            "document_id": document_id,
            "bank_course_id": bank_course_id,
            "new_course_name": new_course_name,
        }
    )
    bundles = await _parse_bundles(data, file_name)

    async def action(db):
        doc_id = await store.normalize_document_id(db, document_id)
        bc_id = await store.normalize_bank_course_id(db, bank_course_id)
        clean_new_course = (new_course_name or "").strip()[:200]
        if not bc_id and clean_new_course:
            course = await store.create_bank_course(
                db, clean_new_course, "", ""
            )
            bc_id = str(course["id"])
        base_order = await store.next_chapter_order(db, bc_id) if bc_id else 0
        created = []
        skipped_total = 0
        for idx, b in enumerate(bundles):
            report = logic.build_bank_report(
                b["questions"], b["skipped"], file_name, b["name"]
            )
            skipped_total += len(b["skipped"])
            created.append(
                await store.create_bank(
                    db,
                    workspace,
                    b["questions"],
                    report,
                    data,
                    document_id=doc_id,
                    bank_course_id=bc_id,
                    chapter_order=(base_order + idx) if bc_id else 0,
                )
            )
        chapter_map = await store.resolve_chapter_info(db, [doc_id])
        course_name_map = await store.resolve_bank_course_names(db, [bc_id])
        banks_out = []
        for b in created:
            stats = await store.stats_for_banks(db, [str(b["id"])])
            banks_out.append(
                await store.bank_out(
                    db,
                    b,
                    stats=stats,
                    chapter_map=chapter_map,
                    course_name_map=course_name_map,
                )
            )
        return {
            "ok": True,
            "banks": banks_out,
            "skipped_total": skipped_total,
            "bank_course_id": bc_id,
        }, 200

    return await _run_write(
        workspace,
        operation="banks.import_bundles",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/banks/images/compress")
async def compress_bank_images(files: list[UploadFile] = File(...)):
    if not files:
        raise HTTPException(status_code=400, detail="请选择至少一张配图")
    if len(files) > MAX_BANK_IMAGES:
        raise HTTPException(status_code=400, detail=f"题目配图最多 {MAX_BANK_IMAGES} 张")
    images: list[str] = []
    for i, f in enumerate(files):
        name = f.filename or f"image_{i + 1}"
        ctype = (f.content_type or "").lower()
        if (
            not ctype.startswith("image/")
            or ctype in ("image/svg+xml", "image/svg", "image/x-ms-bmp")
            or ctype.endswith("/svg")
        ):
            raise HTTPException(
                status_code=400,
                detail=f"第 {i + 1} 个文件不是支持的图片类型（{name}），请上传 JPG/PNG/WebP/GIF",
            )
        raw = await f.read(MAX_BANK_IMAGE_UPLOAD_BYTES + 1)
        if not raw or len(raw) > MAX_BANK_IMAGE_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail=f"第 {i + 1} 张图片为空或超过 5MB")
        parsed = await _parse_upload(RecomputeKind.IMAGE_PARSE, raw, index=i)
        images.append(parsed["data_url"])
    return {"images": images}


@router.post("/api/banks/paste-parse")
async def paste_parse(body: PasteParseRequest):
    raw_text = body.text.strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="待解析的试题文本不能为空")
    workspace = get_current_server_workspace()
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    prompt = render_prompt("bank_text_parse")
    caller = _model_caller(workspace, config, "bank_paste_parse")
    try:
        parsed = await caller.call_json(
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"请解析以下试题文本并结构化输出：\n\n{raw_text}"},
            ],
            PasteParseResponse.model_validate,
            max_retries=2,
            temperature=0.2,
        )
    except ModelError as exc:
        return _error_json(exc.http_status, exc.code, exc.message)
    return parsed.model_dump()


@router.post("/api/banks/paste-import")
async def paste_import(body: PasteImportRequest, request: Request):
    if not body.questions:
        raise HTTPException(status_code=400, detail="导入题目列表不能为空")
    formatted = _format_parsed_questions(body.questions)
    report = {
        "name": body.name.strip() or "剪贴板切题题库",
        "source_file": "clipboard_paste.txt",
    }
    file_bytes = json.dumps(
        [q.model_dump() for q in body.questions], ensure_ascii=False, indent=2
    ).encode("utf-8")
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "op": "paste_import",
            "name": body.name,
            "questions": [q.model_dump() for q in body.questions],
            "bank_course_id": body.bank_course_id,
            "document_id": body.document_id,
        }
    )

    async def action(db):
        doc_id = await store.normalize_document_id(db, body.document_id or "")
        bc_id = await store.normalize_bank_course_id(db, body.bank_course_id or "")
        bank = await store.create_bank(
            db,
            workspace,
            formatted,
            report,
            file_bytes,
            document_id=doc_id,
            bank_course_id=bc_id,
        )
        return await store.bank_out_one(db, bank), 200

    return await _run_write(
        workspace,
        operation="banks.paste_import",
        request_id=request_id,
        digest=digest,
        action=action,
    )


# ----------------------------------------------------
# 静态查询 / 题库课程
# ----------------------------------------------------
@router.get("/api/banks/knowledge-point-targets")
async def knowledge_point_targets(bank_course_id: str = "", question_id: str = ""):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        if question_id:
            q = await store.fetch_question(db, question_id)
            course_id = (
                await store.linked_course_id_for_bank(db, str(q["bank_id"]))
                if q is not None
                else ""
            )
        elif bank_course_id:
            course = await store.fetch_bank_course(db, bank_course_id)
            course_id = str(course.get("linked_course_id") or "") if course else ""
        else:
            return []
        return await store.list_knowledge_point_targets(db, course_id)


@router.get("/api/banks/chapter-options")
async def bank_chapter_options():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await store.list_chapter_options(db)


@router.get("/api/banks/course-options")
async def bank_course_options():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await store.list_linked_course_options(db)


@router.get("/api/banks/courses")
async def list_bank_courses(linked_course_id: Optional[str] = Query(None)):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await store.list_bank_courses(db, linked_course_id)


@router.post("/api/banks/courses")
async def create_bank_course(body: BankCourseCreateIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "name": body.name,
            "description": body.description,
            "linked_course_id": body.linked_course_id,
        }
    )

    async def action(db):
        course = await store.create_bank_course(
            db, body.name, body.description, body.linked_course_id
        )
        return await store.bank_course_out_one(db, course), 200

    return await _run_write(
        workspace,
        operation="banks.courses.create",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.get("/api/banks/courses/{course_id}")
async def get_bank_course(course_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            course = await store.require_bank_course(db, course_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return await store.bank_course_out_one(db, course)


@router.patch("/api/banks/courses/{course_id}")
async def update_bank_course(course_id: str, body: BankCourseUpdateIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    fields = body.model_dump(exclude_unset=True)
    digest = canonical_digest({"course_id": course_id, "fields": fields})

    async def action(db):
        course = await store.update_bank_course(db, course_id, fields)
        return await store.bank_course_out_one(db, course), 200

    return await _run_write(
        workspace,
        operation="banks.courses.update",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.delete("/api/banks/courses/{course_id}")
async def delete_bank_course(
    course_id: str, request: Request, delete_banks: bool = Query(False)
):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"course_id": course_id, "delete_banks": delete_banks})

    async def action(db):
        await store.delete_bank_course(db, workspace, course_id, delete_banks=delete_banks)
        return {"ok": True}, 200

    return await _run_write(
        workspace,
        operation="banks.courses.delete",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.put("/api/banks/courses/{course_id}/reorder")
async def reorder_bank_course(course_id: str, body: BankCourseReorderIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"course_id": course_id, "bank_ids": body.bank_ids})

    async def action(db):
        await store.require_bank_course(db, course_id)
        await store.reorder_course_chapters(db, course_id, body.bank_ids)
        course = await store.require_bank_course(db, course_id)
        return await store.bank_course_out_one(db, course), 200

    return await _run_write(
        workspace,
        operation="banks.courses.reorder",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.put("/api/banks/reorder")
async def reorder_bank_list(body: BankListReorderIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    items = [it.model_dump() for it in body.items]
    digest = canonical_digest(
        {"items": items, "course_chapters": body.course_chapters}
    )

    async def action(db):
        await store.reorder_bank_list(db, items, body.course_chapters)
        return {"ok": True}, 200

    return await _run_write(
        workspace,
        operation="banks.reorder",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.get("/api/banks/courses/{course_id}/stats")
async def bank_course_stats(course_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            await store.require_bank_course(db, course_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        chapters = (
            await db.execute(
                text("SELECT id FROM question_banks WHERE bank_course_id = :cid"),
                {"cid": course_id},
            )
        ).all()
        return await store.stats_for_banks(db, [str(r[0]) for r in chapters])


@router.post("/api/banks/courses/{course_id}/question-images")
async def bank_course_question_images(course_id: str, body: QuestionIdsIn):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            await store.require_bank_course(db, course_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        rows = (
            await db.execute(
                text("SELECT id FROM question_banks WHERE bank_course_id = :cid"),
                {"cid": course_id},
            )
        ).all()
        return {
            "images": await store.question_images(
                db, [str(r[0]) for r in rows], body.question_ids
            )
        }


@router.post("/api/banks/courses/{course_id}/round")
async def draw_bank_course_round(course_id: str, body: BankCourseRoundRequest):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            return await store.course_round(
                db, course_id, body.mode, body.size, body.bank_ids
            )
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/banks/courses/{course_id}/wrong")
async def bank_course_wrong_book(course_id: str, group: str = Query("unmastered")):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            return await store.course_wrong_questions(db, course_id, group)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


# ----------------------------------------------------
# 题库创建 / 列表 / 详情
# ----------------------------------------------------
@router.post("/api/banks")
async def create_empty_bank(body: BankCreateIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {"name": body.name, "bank_course_id": body.bank_course_id}
    )

    async def action(db):
        bank = await store.create_empty_bank(db, body.name, body.bank_course_id)
        return await store.bank_out_one(db, bank), 200

    return await _run_write(
        workspace,
        operation="banks.create",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.get("/api/banks")
async def list_banks(
    document_id: Optional[str] = Query(None),
    bank_course_id: Optional[str] = Query(None),
):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await store.list_banks(db, document_id, bank_course_id)


@router.get("/api/banks/default-prompt")
async def get_default_prompt():
    return {"default_prompt": load_prompt("bank_default_ai")}


@router.post("/api/banks/polish-prompt")
async def polish_bank_prompt(body: BankPromptPolishIn):
    workspace = get_current_server_workspace()
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    source_prompt = body.prompt.strip() or load_prompt("bank_default_ai")
    user_msg = f"题库名称：{body.bank_name or '综合题库'}\n\n待润色的原提示词：\n{source_prompt}"
    caller = _model_caller(workspace, config, "bank_polish_prompt")
    try:
        text_out = await caller.call(
            [
                {"role": "system", "content": load_prompt("bank_polish")},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.4,
        )
    except ModelError as exc:
        return _error_json(exc.http_status, exc.code, exc.message)
    return {"polished_prompt": text_out.strip()}


# ----------------------------------------------------
# 作答 / 撤回 / 错题分组
# ----------------------------------------------------
@router.post("/api/banks/attempts")
async def submit_attempt(body: BankAttemptRequest, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "question_id": body.question_id,
            "content": body.content,
            "is_doubtful": body.is_doubtful,
            "self_passed": body.self_passed,
            "attempt_id": body.attempt_id,
        }
    )

    async def action(db):
        result = await store.submit_attempt(
            db,
            question_id=body.question_id,
            content=body.content,
            is_doubtful=body.is_doubtful,
            self_passed=body.self_passed,
            attempt_id=body.attempt_id,
        )
        return result, 200

    return await _run_write(
        workspace,
        operation="banks.attempts.submit",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.get("/api/banks/attempts/{attempt_id}")
async def get_attempt(attempt_id: str, question_id: str = Query("")):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            return await store.get_attempt_result(db, attempt_id, question_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BankConflictError as exc:
            raise HTTPException(status_code=409, detail=exc.detail) from exc


@router.post("/api/banks/attempts/{attempt_id}/revoke")
async def revoke_attempt(attempt_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"attempt_id": attempt_id})

    async def action(db):
        qid = await store.revoke_attempt(db, attempt_id)
        return {"ok": True, "question_id": qid}, 200

    return await _run_write(
        workspace,
        operation="banks.attempts.revoke",
        request_id=request_id,
        digest=digest,
        action=action,
    )


# ----------------------------------------------------
# 题目级接口（静态前缀须在 /{bank_id} 前）
# ----------------------------------------------------
@router.patch("/api/banks/questions/{question_id}/mark")
async def mark_bank_question(question_id: str, body: BankMarkIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    fields = body.model_dump(exclude_unset=True)
    digest = canonical_digest({"question_id": question_id, "fields": fields})

    async def action(db):
        q = await store.mark_question(
            db,
            question_id,
            is_favorite=body.is_favorite,
            is_key=body.is_key,
            is_slain=body.is_slain,
        )
        mastered = await store.mastered_ids_multi(db, [str(q["bank_id"])])
        return {
            "ok": True,
            "question": wrong_out(q, mastered=str(q["id"]) in mastered),
        }, 200

    return await _run_write(
        workspace,
        operation="banks.questions.mark",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.patch("/api/banks/questions/{question_id}/knowledge-point")
async def set_bank_question_knowledge_point(
    question_id: str, body: BankQuestionKnowledgePointIn, request: Request
):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {"question_id": question_id, "knowledge_point_id": body.knowledge_point_id}
    )

    async def action(db):
        q = await store.set_question_knowledge_point(
            db, question_id, body.knowledge_point_id
        )
        mastered = await store.mastered_ids_multi(db, [str(q["bank_id"])])
        return {
            "ok": True,
            "question": wrong_out(q, mastered=str(q["id"]) in mastered),
        }, 200

    return await _run_write(
        workspace,
        operation="banks.questions.knowledge_point",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.patch("/api/banks/questions/{question_id}")
async def update_bank_question(
    question_id: str, body: BankQuestionUpdateIn, request: Request
):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {"question_id": question_id, "body": body.model_dump(mode="json")}
    )
    images: Optional[list[str]] = None
    if body.images is not None:
        try:
            images = logic.validate_question_images(body.images)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def action(db):
        updated_q, recalibrated_att = await store.update_question(
            db,
            question_id,
            title=body.title,
            options=body.options,
            answer=body.answer,
            explanation=body.explanation,
            difficulty=body.difficulty,
            images=images,
            recalibrate_attempts=body.recalibrate_attempts,
        )
        mastered = await store.mastered_ids_multi(db, [str(updated_q["bank_id"])])
        question_payload = wrong_out(updated_q, mastered=str(updated_q["id"]) in mastered)
        recalibrated_result = (
            attempt_result(recalibrated_att, updated_q)
            if recalibrated_att is not None
            else None
        )
        return {
            "ok": True,
            "question": question_payload,
            "recalibrated_result": recalibrated_result,
        }, 200

    return await _run_write(
        workspace,
        operation="banks.questions.update",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/banks/questions/{question_id}/ai-explain")
async def ai_explain_question(question_id: str, body: BankAiExplainIn):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        q = await store.fetch_question(db, question_id)
        if q is None:
            raise HTTPException(status_code=404, detail="题目不存在")
        try:
            bank = await store.require_bank(db, str(q["bank_id"]))
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        q_snapshot = dict(q)
        bank_snapshot = dict(bank)
    try:
        config = await load_llm_runtime_config(workspace, scene="chat")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    messages = logic.build_explain_messages(
        bank_snapshot,
        q_snapshot,
        body.picked,
        default_prompt=load_prompt("bank_default_ai"),
    )
    caller = _model_caller(workspace, config, "bank_ai_explain")
    try:
        full_text = (await caller.call(messages, json_mode=False, temperature=0.7)).strip()
    except ModelError as exc:
        return _error_json(exc.http_status, exc.code, exc.message)

    async def gen():
        if full_text:
            yield f"data: {json.dumps({'type': 'delta', 'text': full_text}, ensure_ascii=False)}\n\n"
            try:
                async with workspace.session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    fresh = await store.fetch_question(db, question_id)
                    if (
                        fresh is not None
                        and str(fresh.get("answer") or "") == str(q_snapshot.get("answer") or "")
                        and str(fresh.get("options") or "") == str(q_snapshot.get("options") or "")
                    ):
                        await db.execute(
                            text(
                                "UPDATE bank_questions SET ai_explanation = :txt, "
                                "updated_at = :now WHERE id = :qid"
                            ),
                            {"txt": full_text, "now": store.utcnow_iso(), "qid": question_id},
                        )
                    await db.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("保存题库 AI 解析失败：%s", exc)
        yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


# ----------------------------------------------------
# 题库级接口 /api/banks/{bank_id}
# ----------------------------------------------------
@router.get("/api/banks/{bank_id}/stats")
async def bank_stats(bank_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return await store.stats_for_banks(db, [bank_id])


@router.post("/api/banks/{bank_id}/question-images")
async def question_images(bank_id: str, body: QuestionIdsIn):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"images": await store.question_images(db, [bank_id], body.question_ids)}


@router.post("/api/banks/{bank_id}/round")
async def draw_round(bank_id: str, body: BankRoundRequest):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            return await store.bank_round(db, bank_id, body.mode, body.size)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/banks/{bank_id}/wrong")
async def wrong_book(bank_id: str, group: str = Query("unmastered")):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            return await store.wrong_questions(db, bank_id, group)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/banks/{bank_id}/knowledge-report")
async def bank_knowledge_report(bank_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"items": await store.knowledge_report(db, bank_id)}


@router.post("/api/banks/{bank_id}/questions")
async def add_questions(
    bank_id: str, body: BankAddQuestionsRequest, request: Request
):
    workspace = get_current_server_workspace()
    await _ensure_bank_owned(workspace, bank_id)
    if not body.questions:
        raise HTTPException(status_code=400, detail="添加题目列表不能为空")
    formatted = _format_parsed_questions(body.questions)
    request_id = _request_id(request)
    digest = canonical_digest(
        {"bank_id": bank_id, "questions": [q.model_dump() for q in body.questions]}
    )

    async def action(db):
        try:
            bank = await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        added = await store.append_questions(db, bank_id, formatted)
        fresh = await store.fetch_bank(db, bank_id)
        return {
            "ok": True,
            "added": added,
            "question_count": int(fresh.get("question_count") or 0) if fresh else 0,
        }, 200

    return await _run_write(
        workspace,
        operation="banks.questions.add",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/banks/{bank_id}/import-file")
async def import_file_to_bank(
    bank_id: str, request: Request, file: UploadFile = File(...)
):
    workspace = get_current_server_workspace()
    await _ensure_bank_owned(workspace, bank_id)
    data, file_name = await _read_upload(file)
    questions, report = await _parse_one(data, file_name)
    if not questions:
        raise HTTPException(status_code=400, detail="文件中未解析出有效试题")
    request_id = _request_id(request)
    digest = canonical_digest(
        {"bank_id": bank_id, "file": file_name, "len": len(data)}
    )

    async def action(db):
        try:
            await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        added = await store.append_questions(db, bank_id, questions)
        fresh = await store.fetch_bank(db, bank_id)
        return {
            "ok": True,
            "added": added,
            "question_count": int(fresh.get("question_count") or 0) if fresh else 0,
        }, 200

    return await _run_write(
        workspace,
        operation="banks.import_file",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/banks/{bank_id}/replace-analyze")
async def replace_bank_analyze(bank_id: str, file: UploadFile = File(...)):
    workspace = get_current_server_workspace()
    await _ensure_bank_owned(workspace, bank_id)
    data, file_name = await _read_upload(file)
    questions, report = await _parse_one(data, file_name)
    if not questions:
        raise HTTPException(status_code=400, detail="新表格中未解析出有效试题")
    async with workspace.session() as db:
        try:
            bank = await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return await store.analyze_bank_replacement(
            db, bank, questions, file_name, skipped_total=report.get("skipped_total", 0)
        )


@router.post("/api/banks/{bank_id}/replace")
async def replace_bank_confirm(
    bank_id: str, request: Request, file: UploadFile = File(...)
):
    workspace = get_current_server_workspace()
    await _ensure_bank_owned(workspace, bank_id)
    data, file_name = await _read_upload(file)
    questions, _report = await _parse_one(data, file_name)
    if not questions:
        raise HTTPException(status_code=400, detail="新表格中未解析出有效试题")
    request_id = _request_id(request)
    digest = canonical_digest(
        {"bank_id": bank_id, "file": file_name, "len": len(data)}
    )

    async def action(db):
        updated = await store.replace_bank_with_questions(
            db, workspace, bank_id, questions, file_name, data
        )
        return await store.bank_out_one(db, updated), 200

    return await _run_write(
        workspace,
        operation="banks.replace",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/banks/{bank_id}/ai-fill")
async def ai_fill_bank(bank_id: str, body: BankAiFillIn):
    workspace = get_current_server_workspace()
    await _ensure_bank_owned(workspace, bank_id)
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    async with workspace.session() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT id, seq, qtype, title, options, answer, explanation, updated_at "
                    "FROM bank_questions WHERE bank_id = :bid ORDER BY seq ASC"
                ),
                {"bid": bank_id},
            )
        ).mappings().all()
    candidates = []
    for r in rows:
        answer_text = str(r.get("answer") or "").strip()
        explanation_text = str(r.get("explanation") or "").strip()
        if body.scope == "missing" and answer_text and explanation_text:
            continue
        candidates.append(
            {
                "id": str(r["id"]),
                "seq": int(r.get("seq") or 0),
                "qtype": str(r.get("qtype") or ""),
                "title": str(r.get("title") or ""),
                "options": str(r.get("options") or "[]"),
                "answer": answer_text,
                "explanation": explanation_text,
                "updated_at": str(r.get("updated_at") or ""),
            }
        )
        if len(candidates) >= body.limit:
            break

    type_label = {
        logic.QUESTION_SINGLE: "单选题",
        logic.QUESTION_MULTI: "多选题",
        logic.QUESTION_JUDGE: "判断题",
        logic.QUESTION_ESSAY: "简答/主观题",
    }
    style_instruction = (
        "解析（explanation）必须精简为不超过 30 字的核心依据。"
        if body.style == "minimal"
        else "解析（explanation）写 1-3 句常规中文解析，说明判断依据与易错点。"
    )
    system_prompt = (
        "你是严谨的题库编校助手。请根据题目内容给出正确答案与解析。\n"
        "要求：\n"
        "1. answer：单选题填单个大写字母；多选题填大写字母并以英文逗号分隔（如 A,C）；"
        "判断题填「正确」或「错误」；简答/主观题填简洁的参考答案要点。\n"
        "2. explanation 使用中文；数学公式保留 LaTeX 原文。\n"
        "3. 只输出 JSON 对象：{\"answer\": \"...\", \"explanation\": \"...\"}，不要输出其他文字或代码块标记。\n"
        f"4. {style_instruction}"
    )
    caller = _model_caller(workspace, config, "bank_ai_fill")
    updated = failed = 0
    errors: list[str] = []
    for cand in candidates:
        need_answer = body.scope == "all" or not cand["answer"]
        need_explanation = body.scope == "all" or not cand["explanation"]
        user_content = (
            f"题型：{type_label.get(cand['qtype'], cand['qtype'])}\n"
            f"题干：{cand['title']}\n"
            f"选项：\n{logic.format_ai_fill_options(cand['qtype'], cand['options'])}\n"
            f"当前答案：{cand['answer'] or '（缺）'}\n"
            f"当前解析：{cand['explanation'] or '（缺）'}\n"
            "请严格输出 JSON 对象。"
        )
        try:
            result = await caller.call_json(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                AiFillResult.model_validate,
                max_retries=2,
                temperature=0.2,
            )
            new_answer = None
            new_explanation = None
            if need_answer:
                try:
                    new_answer = logic.normalize_ai_answer(
                        cand["qtype"], result.answer, cand["seq"]
                    )
                except logic.BankParseError as exc:
                    raise ValueError(f"模型返回答案无效：{exc}") from exc
            if need_explanation:
                exp = (result.explanation or "").strip()
                if not exp:
                    raise ValueError("模型未返回解析")
                if body.style == "minimal" and len(exp) > 30:
                    exp = exp[:30]
                new_explanation = exp
        except Exception as exc:  # noqa: BLE001
            failed += 1
            msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            errors.append(f"第 {cand['seq']} 题：{msg}")
            continue
        try:
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                fresh = await store.fetch_question(db, cand["id"])
                if fresh is None:
                    raise ValueError("题目已被移除")
                if str(fresh.get("updated_at") or "") != cand["updated_at"]:
                    raise ValueError("题目在 AI 生成期间已被修改，已跳过写回")
                updates: dict[str, Any] = {}
                if new_answer is not None and (
                    body.scope == "all" or not str(fresh.get("answer") or "").strip()
                ):
                    updates["answer"] = new_answer
                    updates["answer_raw"] = (
                        ("正确" if new_answer == "A" else "错误")
                        if fresh.get("qtype") == logic.QUESTION_JUDGE
                        else new_answer
                        if fresh.get("qtype") == logic.QUESTION_ESSAY
                        else new_answer.replace(",", "、")
                    )
                if new_explanation is not None and (
                    body.scope == "all"
                    or not str(fresh.get("explanation") or "").strip()
                ):
                    updates["explanation"] = new_explanation
                if updates:
                    updates["updated_at"] = store.utcnow_iso()
                    sets = ", ".join(f"{k} = :{k}" for k in updates)
                    await db.execute(
                        text(f"UPDATE bank_questions SET {sets} WHERE id = :qid"),
                        {**updates, "qid": cand["id"]},
                    )
                    await db.commit()
                    updated += 1
                else:
                    await db.rollback()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            errors.append(f"第 {cand['seq']} 题：保存失败（{msg}）")
    async with workspace.session() as db:
        remain_rows = (
            await db.execute(
                text(
                    "SELECT answer, explanation FROM bank_questions WHERE bank_id = :bid"
                ),
                {"bid": bank_id},
            )
        ).mappings().all()
    remaining = sum(
        1
        for r in remain_rows
        if not str(r.get("answer") or "").strip()
        or not str(r.get("explanation") or "").strip()
    )
    return {
        "updated": updated,
        "failed": failed,
        "remaining": remaining,
        "errors": errors,
    }


@router.post("/api/banks/{bank_id}/ai-link-knowledge-points")
async def ai_link_knowledge_points(bank_id: str, body: BankAiLinkIn):
    workspace = get_current_server_workspace()
    await _ensure_bank_owned(workspace, bank_id)
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    async with workspace.session() as db:
        course_id = await store.linked_course_id_for_bank(db, bank_id)
        all_targets = await store.list_knowledge_point_targets(db, course_id)
        target_truncated = len(all_targets) > 300
        targets = all_targets[:300]
        target_ids = {t["id"] for t in targets}
        wrong_ids = (
            set(await store.wrong_ids_multi(db, [bank_id]))
            if body.scope in ("wrong_unlinked", "wrong")
            else None
        )
        clauses = ["bank_id = :bid"]
        params: dict[str, Any] = {"bid": bank_id}
        if body.scope == "unlinked":
            clauses.append("(knowledge_point_id = '' OR knowledge_point_id IS NULL)")
        elif body.scope == "wrong_unlinked":
            clauses.append("(knowledge_point_id = '' OR knowledge_point_id IS NULL)")
        if wrong_ids is not None:
            if not wrong_ids:
                candidates = []
            else:
                ph, wparams = _in_clause_local(list(wrong_ids), "wid")
                clauses.append(f"id IN ({ph})")
                params.update(wparams)
        rows = (
            await db.execute(
                text(
                    f"SELECT id, seq, qtype, title, options, explanation, knowledge_point_id "
                    f"FROM bank_questions WHERE {' AND '.join(clauses)} "
                    f"ORDER BY seq ASC, id ASC LIMIT :limit"
                ),
                {**params, "limit": body.limit},
            )
        ).mappings().all() if not (wrong_ids is not None and not wrong_ids) else []
        candidates = [
            {
                "id": str(r["id"]),
                "seq": int(r.get("seq") or 0),
                "qtype": str(r.get("qtype") or ""),
                "title": str(r.get("title") or ""),
                "options": str(r.get("options") or "[]"),
                "explanation": str(r.get("explanation") or ""),
            }
            for r in rows
        ]
    if not candidates:
        async with workspace.session() as db:
            remaining = await _count_unlinked(db, bank_id)
        return {"linked": 0, "failed": 0, "remaining": remaining, "errors": []}
    if not targets:
        async with workspace.session() as db:
            remaining = await _count_unlinked(db, bank_id)
        return {
            "linked": 0,
            "failed": 0,
            "remaining": remaining,
            "errors": ["没有可关联的知识点：请先在课程文档中生成知识点后再试"],
        }
    errors: list[str] = []
    if target_truncated:
        errors.append(
            f"知识点共 {len(all_targets)} 个，超过上限 300 个，仅前 300 个参与本次自动匹配（其余可手动关联）"
        )
    targets_text = "\n".join(
        f"- id={t['id']} | 课程：{t['course_title']} | 章节：{t['document_title']} | 知识点：{t['title']}"
        for t in targets
    )
    system_prompt = (
        "你是学习规划助手，负责把题库题目关联到最匹配的课程知识点。\n"
        "要求：\n"
        "1. 只能从用户给出的知识点列表中选择一个最相关的知识点 id，原样输出，不要编造或改写。\n"
        "2. 若确实没有任何相关知识点，knowledge_point_id 输出空字符串。\n"
        "3. 只输出 JSON 对象：{\"seq\": 题目序号, \"knowledge_point_id\": \"...\"}，"
        "不要输出其他文字或代码块标记。"
    )
    caller = _model_caller(workspace, config, "bank_ai_link_kp")
    linked = failed = 0
    type_label = {
        logic.QUESTION_SINGLE: "单选题",
        logic.QUESTION_MULTI: "多选题",
        logic.QUESTION_JUDGE: "判断题",
        logic.QUESTION_ESSAY: "简答/主观题",
    }
    for cand in candidates:
        title = cand["title"][:1200] + ("…" if len(cand["title"]) > 1200 else "")
        explanation = cand["explanation"].strip()
        explanation = explanation[:400] + ("…" if len(explanation) > 400 else "")
        user_content = (
            f"可选知识点列表（共 {len(targets)} 个）：\n{targets_text}\n\n"
            f"待关联题目：\n第 {cand['seq']} 题（题型：{type_label.get(cand['qtype'], cand['qtype'])}）\n"
            f"题干：{title}\n"
            f"选项：\n{logic.format_ai_fill_options(cand['qtype'], cand['options'])}\n"
            f"已有解析：{explanation or '（无）'}\n"
            "请从上面的知识点列表中选出最匹配的一个，严格输出 JSON 对象。"
        )
        try:
            result = await caller.call_json(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                AiLinkResult.model_validate,
                max_retries=2,
                temperature=0.2,
            )
            kp_id = (result.knowledge_point_id or "").strip()
            if result.seq and int(result.seq) != cand["seq"]:
                raise ValueError(
                    f"模型返回题号不匹配（期望第 {cand['seq']} 题，收到第 {result.seq} 题）"
                )
            if not kp_id:
                raise ValueError("模型未匹配到合适的知识点")
            if kp_id not in target_ids:
                raise ValueError("模型返回的知识点 ID 无效（不在可选知识点列表中）")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            errors.append(f"第 {cand['seq']} 题：{msg}")
            continue
        try:
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                if not await store.can_link_kp(db, bank_id, kp_id):
                    raise ValueError("知识点不属于当前关联的学习课程")
                res = await db.execute(
                    text(
                        "UPDATE bank_questions SET knowledge_point_id = :kp, "
                        "updated_at = :now WHERE id = :qid"
                    ),
                    {"kp": kp_id, "now": store.utcnow_iso(), "qid": cand["id"]},
                )
                if (res.rowcount or 0) == 0:
                    raise ValueError("题目已被移除")
                await db.commit()
                linked += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            errors.append(f"第 {cand['seq']} 题：保存失败（{msg}）")
    async with workspace.session() as db:
        remaining = await _count_unlinked(db, bank_id)
    return {
        "linked": linked,
        "failed": failed,
        "remaining": remaining,
        "errors": errors,
    }


def _in_clause_local(ids: list[str], prefix: str) -> tuple[str, dict[str, Any]]:
    params = {f"{prefix}{i}": str(v) for i, v in enumerate(ids)}
    return ",".join(f":{prefix}{i}" for i in range(len(ids))), params


async def _count_unlinked(db: Any, bank_id: str) -> int:
    row = (
        await db.execute(
            text(
                "SELECT COUNT(*) FROM bank_questions WHERE bank_id = :bid "
                "AND (knowledge_point_id = '' OR knowledge_point_id IS NULL)"
            ),
            {"bid": bank_id},
        )
    ).first()
    return int(row[0] or 0) if row else 0


@router.get("/api/banks/{bank_id}/export")
async def export_bank(bank_id: str, format: str = "json"):
    fmt = (format or "json").strip().lower()
    if fmt not in ("json", "html"):
        raise HTTPException(status_code=400, detail="仅支持 json 或 html 导出格式")
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        try:
            bank = await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        questions = (
            await db.execute(
                text(
                    "SELECT * FROM bank_questions WHERE bank_id = :bid "
                    "ORDER BY seq ASC, id ASC"
                ),
                {"bid": bank_id},
            )
        ).mappings().all()
    base_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", str(bank.get("name") or "bank")).strip()[:80] or "bank"
    quoted = quote(f"{base_name}.{fmt}")
    now = store.utcnow_iso()
    if fmt == "json":
        payload = logic.build_bank_export_payload(bank, list(questions), now)
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        headers = {
            "Content-Disposition": (
                f"attachment; filename=\"bank.json\"; filename*=UTF-8''{quoted}"
            )
        }
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers=headers,
        )
    html = logic.render_bank_export_html(bank, list(questions), now)
    headers = {
        "Content-Disposition": (
            f"inline; filename=\"bank.html\"; filename*=UTF-8''{quoted}"
        )
    }
    return Response(content=html, media_type="text/html; charset=utf-8", headers=headers)


@router.patch("/api/banks/{bank_id}")
async def update_bank(bank_id: str, body: BankUpdateIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    fields = body.model_dump(exclude_unset=True)
    digest = canonical_digest({"bank_id": bank_id, "fields": fields})

    async def action(db):
        bank = await store.update_bank(db, bank_id, fields)
        return await store.bank_out_one(db, bank), 200

    return await _run_write(
        workspace,
        operation="banks.update",
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.delete("/api/banks/{bank_id}")
async def delete_bank(bank_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"bank_id": bank_id})

    async def action(db):
        try:
            await store.require_bank(db, bank_id)
        except BankNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await store.delete_bank(db, workspace, bank_id)
        return {"ok": True}, 200

    return await _run_write(
        workspace,
        operation="banks.delete",
        request_id=request_id,
        digest=digest,
        action=action,
    )


__all__ = ["router"]
