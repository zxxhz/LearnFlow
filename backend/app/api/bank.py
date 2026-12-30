"""题库刷题 API：导入（analyze/confirm）、抽轮作答、错题分组、标记、统计、AI 补全、导出、删除。

独立于课程体系；答案只在提交后由后端下发，抽轮列表非 recite 模式永不含 answer/explanation；
ai_explanation 仅在该题最近一次作答已通过时随轮下发（未答/答错不预告解析）。
"""
import asyncio
import json
import logging
import re
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import async_session_factory, get_db
from app.core.sse import SSE_HEADERS
from app.models.bank import BankAttempt, BankCourse, BankQuestion, QuestionBank
from app.models.base import utcnow_iso
from app.schemas.bank import (
    BankAiExplainIn,
    BankAiFillIn,
    BankAiFillOut,
    BankAiLinkKnowledgePointsIn,
    BankAiLinkKnowledgePointsOut,
    BankAnalysisOut,
    BankAttemptRequest,
    BankAttemptResult,
    BankAddQuestionsOut,
    BankAddQuestionsRequest,
    BankBundleAnalysisOut,
    BankBundlesImportOut,
    BankChapterOptionOut,
    BankCourseCreateIn,
    BankCourseOut,
    BankCourseReorderIn,
    BankCourseRoundRequest,
    BankCourseUpdateIn,
    BankCreateIn,
    BankKnowledgeReportOut,
    BankLinkedCourseOptionOut,
    BankListReorderIn,
    BankOut,
    BankPromptPolishIn,
    BankPromptPolishOut,
    BankQuestionKnowledgePointIn,
    BankQuestionKnowledgePointOut,
    BankQuestionMarkIn,
    BankQuestionMarkOut,
    BankQuestionOut,
    BankQuestionUpdateIn,
    BankQuestionUpdateOut,
    BankReplaceAnalyzeOut,
    BankRoundOut,
    BankRoundRequest,
    BankSkippedRow,
    BankStatsOut,
    BankUpdateIn,
    BankWrongQuestionOut,
    KnowledgePointTargetOut,
    ParsedTextQuestionItem,
    PasteImportRequest,
    PasteParseRequest,
    PasteParseResponse,
)
from app.services import bank as bank_service
from app.services import bank_course as bank_course_service
from app.services import bank_kp as bank_kp_service
from app.services import exports as exports_service
from app.services.bank import BankParseError, QUESTION_ESSAY, validate_question_images
from app.services.bank_vision import (
    parse_bank_bundles_with_vision_async,
    parse_bank_with_vision_async,
)
from app.services.images import compress_to_data_urls
from app.services.llm import create_adapter_from_settings
from app.services.prompt import render_prompt
from app.services.profile import (
    MISCONCEPTION_SOURCE_BANK_QUESTION,
    discipline_for_text,
    format_profile_for_prompt,
    trigger_misconception_auto_resolve,
    trigger_profile_evolution,
)
from app.services.llm.errors import LLMError, LLMNotConfiguredError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/banks", tags=["bank"])


def _question_out(
    q: BankQuestion,
    include_explanation: bool = False,
    include_answer: bool = False,
    mastered: bool = False,
    last_answer: str = "",
    bank_name: str = "",
) -> BankQuestionOut:
    """题目出参脱敏：ai_explanation 仅在明确允许时下发（抽轮只给已答对的题）。

    answer/answer_raw/explanation 仅在 include_answer=True（mode=recite）时填充，
    其余模式一律空串，绝不提前泄露答案。
    """
    return BankQuestionOut(
        id=q.id,
        seq=q.seq,
        qtype=q.qtype,
        title=q.title,
        options=json.loads(q.options) if q.options else [],
        difficulty=q.difficulty,
        images=bank_service.parse_question_images(q.images),
        ai_explanation=(q.ai_explanation or "") if include_explanation else "",
        is_favorite=bool(q.is_favorite),
        is_key=bool(q.is_key),
        is_slain=bool(q.is_slain),
        mastered=bool(mastered),
        knowledge_point_id=q.knowledge_point_id or "",
        answer=(q.answer or "") if include_answer else "",
        answer_raw=(q.answer_raw or "") if include_answer else "",
        explanation=(q.explanation or "") if include_answer else "",
        last_answer=last_answer or "",
        bank_id=q.bank_id or "",
        bank_name=bank_name or "",
    )


def _wrong_out(
    q: BankQuestion,
    mastered: bool = False,
    last_answer: str = "",
    bank_name: str = "",
    is_doubtful: bool = False,
) -> BankWrongQuestionOut:
    """错题/分组/更新响应形态：必须填满答案、解析、标记与掌握度。"""
    base = _question_out(
        q,
        include_explanation=True,
        mastered=mastered,
        last_answer=last_answer,
        bank_name=bank_name,
    )
    data = base.model_dump(exclude={"answer", "answer_raw", "explanation"})
    data.update(
        answer=q.answer or "",
        answer_raw=q.answer_raw or "",
        explanation=q.explanation or "",
        is_doubtful=bool(is_doubtful),
    )
    return BankWrongQuestionOut(**data)


def _bank_out(
    bank,
    stats: dict,
    chapter_map: dict[str, dict] | None = None,
    course_name_map: dict[str, str] | None = None,
) -> BankOut:
    info = (chapter_map or {}).get(bank.document_id or "", {})
    bc_id = getattr(bank, "bank_course_id", "") or ""
    bc_order = int(getattr(bank, "chapter_order", 0) or 0)
    b_sort = int(getattr(bank, "sort_order", 0) or 0)
    return BankOut(
        id=bank.id,
        name=bank.name,
        source_file=bank.source_file,
        question_count=bank.question_count,
        ai_prompt=bank.ai_prompt or "",
        created_at=bank.created_at,
        stats=BankStatsOut(**stats),
        bank_course_id=bc_id,
        bank_course_name=(course_name_map or {}).get(bc_id, ""),
        chapter_order=bc_order,
        sort_order=b_sort,
        document_id=bank.document_id or "",
        document_title=info.get("document_title", ""),
        course_title=info.get("course_title", ""),
        chapter_label=info.get("chapter_label", ""),
    )


async def _bank_out_one(db: AsyncSession, bank) -> BankOut:
    stats = await bank_service.bank_stats(db, bank)
    chapter_map = await bank_kp_service.resolve_chapter_info(db, [bank.document_id or ""])
    bc_id = getattr(bank, "bank_course_id", "") or ""
    course_name_map = await bank_course_service.resolve_bank_course_names(
        db, [bc_id]
    )
    return _bank_out(bank, stats, chapter_map, course_name_map)


async def _bank_course_or_404(db: AsyncSession, course_id: str) -> BankCourse:
    course = await db.get(BankCourse, course_id)
    if course is None:
        raise HTTPException(status_code=404, detail="题库课程不存在")
    return course


async def _bank_course_out_one(db: AsyncSession, course: BankCourse) -> BankCourseOut:
    chapters = list(
        (
            await db.scalars(
                select(QuestionBank)
                .where(QuestionBank.bank_course_id == course.id)
                .order_by(QuestionBank.chapter_order.asc(), QuestionBank.created_at.asc())
            )
        ).all()
    )
    chapter_ids = [b.id for b in chapters]
    stats_map = await bank_service.bulk_bank_stats(db, chapter_ids)
    agg_stats = await bank_course_service.course_stats(db, chapter_ids)
    chapter_map = await bank_kp_service.resolve_chapter_info(
        db, [b.document_id or "" for b in chapters]
    )
    linked_map = await bank_course_service.resolve_linked_course_titles(
        db, [course.linked_course_id or ""]
    )
    course_name_map = {course.id: course.name}
    return BankCourseOut(
        id=course.id,
        name=course.name,
        description=course.description or "",
        linked_course_id=course.linked_course_id or "",
        linked_course_title=linked_map.get(course.linked_course_id or "", ""),
        sort_order=int(getattr(course, "sort_order", 0) or 0),
        chapter_count=len(chapters),
        created_at=course.created_at,
        updated_at=course.updated_at or "",
        stats=BankStatsOut(**agg_stats),
        chapters=[
            _bank_out(b, stats_map.get(b.id, {}), chapter_map, course_name_map)
            for b in chapters
        ],
    )


async def _bank_or_404(db: AsyncSession, bank_id: str) -> QuestionBank:
    bank = await db.get(QuestionBank, bank_id)
    if bank is None:
        raise HTTPException(status_code=404, detail="题库不存在")
    return bank


async def _read_upload(file: UploadFile) -> tuple[bytes, str]:
    name = file.filename or "bank.xlsx"
    if not name.lower().endswith(bank_service.BANK_EXTENSIONS):
        raise HTTPException(
            status_code=400,
            detail=(
                "仅支持 .xls / .xlsx / .csv / .json / .md / .markdown / .txt / .pdf "
                f"题库文件，收到：{name}"
            ),
        )
    # C4（v0.5.10 体检）：补 5MB 大小帽（对齐 imports 的 MAX_FILE_BYTES），读前
    # 先查 size 快速拒绝——此前题库上传完全无上限，数 GB 上传会整读入内存 OOM
    if file.size is not None and file.size > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"文件过大（上限 5MB）：{name}")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail=f"文件过大（上限 5MB）：{name}")
    return data, name


@router.post("/import/analyze", response_model=BankAnalysisOut)
async def import_analyze(file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    """上传题库 → 解析预览（题数/分布/样题），不下发答案。扫描版 PDF 走视觉转写。

    多题库备份 JSON（{schemaVersion, banks:[...]}）会把每个非空题库拆成一个 bundle 返回，
    确认导入时逐个建库。
    """
    data, name = await _read_upload(file)
    try:
        bundles = await parse_bank_bundles_with_vision_async(db, data, name)
    except BankParseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    if len(bundles) > 1 or (bundles and bundles[0].get("is_backup")):
        bank_bundles = [
            BankBundleAnalysisOut(
                key=b["name"],
                name=b["name"],
                question_count=len(b["questions"]),
                skipped_total=len(b["skipped"]),
                by_type=bank_service._count_by(b["questions"], "qtype"),
                samples=[_question_out_from_dict(q) for q in b["questions"][:3]],
            )
            for b in bundles
        ]
        first = bundles[0]
        report = bank_service.build_bank_report(
            first["questions"], first["skipped"], name, first["name"]
        )
        return BankAnalysisOut(
            name=first["name"],
            source_file=report["source_file"],
            question_count=report["question_count"],
            skipped_total=report["skipped_total"],
            skipped=[BankSkippedRow(**s) for s in report["skipped"]],
            by_type=report["by_type"],
            by_difficulty=report["by_difficulty"],
            samples=[_question_out_from_dict(q) for q in first["questions"][:5]],
            bundles=bank_bundles,
        )

    bundle = bundles[0]
    report = bank_service.build_bank_report(
        bundle["questions"], bundle["skipped"], name, bundle["name"]
    )
    return BankAnalysisOut(
        name=report["name"],
        source_file=report["source_file"],
        question_count=report["question_count"],
        skipped_total=report["skipped_total"],
        skipped=[BankSkippedRow(**s) for s in report["skipped"]],
        by_type=report["by_type"],
        by_difficulty=report["by_difficulty"],
        samples=[_question_out_from_dict(q) for q in bundle["questions"][:5]],
    )


def _question_out_from_dict(q: dict) -> BankQuestionOut:
    # 预览样题不下发配图体积（字段保留为空数组）
    return BankQuestionOut(
        id="",
        seq=q["seq"],
        qtype=q["qtype"],
        title=q["title"],
        options=q["options"],
        difficulty=q["difficulty"],
        images=[],
    )


MAX_BANK_IMAGE_UPLOAD_BYTES = 5 * 1024 * 1024


@router.post("/images/compress")
async def compress_bank_images(files: list[UploadFile] = File(...)):
    """题干配图上传压缩：最多 5 张、单张 ≤ 5MB、仅图片类型 → 1600px 内 JPEG data URL 数组。"""
    if not files:
        raise HTTPException(status_code=400, detail="请选择至少一张配图")
    if len(files) > bank_service.MAX_BANK_IMAGES:
        raise HTTPException(
            status_code=400, detail=f"题目配图最多 {bank_service.MAX_BANK_IMAGES} 张"
        )
    for i, f in enumerate(files):
        name = f.filename or f"image_{i + 1}"
        ctype = (f.content_type or "").lower()
        if not ctype.startswith("image/") or ctype in (
            "image/svg+xml",
            "image/svg",
            "image/x-ms-bmp",
        ) or ctype.endswith("/svg"):
            raise HTTPException(
                status_code=400, detail=f"第 {i + 1} 个文件不是支持的图片类型（{name}），请上传 JPG/PNG/WebP/GIF"
            )
        # 读前先探测真实大小（SpooledTemporaryFile seek 不占内存），上限 5MB
        f.file.seek(0, 2)
        size = f.file.tell()
        f.file.seek(0)
        if size == 0:
            raise HTTPException(status_code=400, detail=f"第 {i + 1} 个文件为空（{name}）")
        if size > MAX_BANK_IMAGE_UPLOAD_BYTES:
            raise HTTPException(
                status_code=400, detail=f"第 {i + 1} 张图片超过 5MB 上限（{name}），请裁剪或压缩后再上传"
            )
    # Pillow 解码/缩放是 CPU 活：放线程池避免冻结事件循环
    data_urls = await asyncio.to_thread(compress_to_data_urls, files, bank_service.MAX_BANK_IMAGES)
    return {"images": data_urls}


@router.get("/knowledge-point-targets", response_model=list[KnowledgePointTargetOut])
async def knowledge_point_targets(
    bank_course_id: str = "", question_id: str = "", db: AsyncSession = Depends(get_db)
):
    if question_id:
        bank_id = await db.scalar(select(BankQuestion.bank_id).where(BankQuestion.id == question_id))
        course_id = await bank_kp_service.linked_course_id(db, bank_id) if bank_id else ""
    elif bank_course_id:
        course = await db.get(BankCourse, bank_course_id)
        course_id = course.linked_course_id if course else ""
    else:
        return []
    targets = await bank_kp_service.list_knowledge_point_targets(db, course_id)
    return [KnowledgePointTargetOut(**t) for t in targets]


@router.post("/import", response_model=BankOut)
async def import_confirm(
    file: UploadFile = File(...),
    name: str = Form(""),
    document_id: str = Form(""),
    bank_course_id: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    """确认导入：重新解析上传文件并落库（analyze/confirm 无状态，文件传两次）。

    多题库备份 JSON：未指定 name 时批量建库并返回首个题库（其余题库随列表刷新可见）；
    指定 name 时仅取首个非空题库并以此命名。
    """
    data, file_name = await _read_upload(file)
    try:
        doc_id = await bank_kp_service.normalize_document_id(db, document_id)
        bc_id = await bank_course_service.normalize_bank_course_id(db, bank_course_id)
        bundles = await parse_bank_bundles_with_vision_async(db, data, file_name)
    except BankParseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    if len(bundles) > 1 and not name.strip():
        created = []
        base_order = await bank_course_service.next_chapter_order(db, bc_id) if bc_id else 0
        for idx, b in enumerate(bundles):
            report = bank_service.build_bank_report(
                b["questions"], b["skipped"], file_name, b["name"]
            )
            created.append(
                await bank_service.create_bank(
                    db,
                    b["questions"],
                    report,
                    data,
                    document_id=doc_id,
                    bank_course_id=bc_id,
                    chapter_order=(base_order + idx) if bc_id else 0,
                )
            )
        return await _bank_out_one(db, created[0])

    bundle = bundles[0]
    report = bank_service.build_bank_report(
        bundle["questions"], bundle["skipped"], file_name, bundle["name"]
    )
    if name.strip():
        report["name"] = name.strip()
    bank = await bank_service.create_bank(
        db,
        bundle["questions"],
        report,
        data,
        document_id=doc_id,
        bank_course_id=bc_id,
    )
    return await _bank_out_one(db, bank)


@router.post("/import-bundles", response_model=BankBundlesImportOut)
async def import_bundles(
    file: UploadFile = File(...),
    document_id: str = Form(""),
    bank_course_id: str = Form(""),
    new_course_name: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    """确认导入多题库备份 JSON：每个非空题库各建一个章节库（可归入已有课程或新建课程）。"""
    data, file_name = await _read_upload(file)
    try:
        doc_id = await bank_kp_service.normalize_document_id(db, document_id)
        bc_id = await bank_course_service.normalize_bank_course_id(db, bank_course_id)
        bundles = await parse_bank_bundles_with_vision_async(db, data, file_name)
    except BankParseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    clean_new_course = (new_course_name or "").strip()[:200]
    if not bc_id and clean_new_course:
        course = BankCourse(name=clean_new_course, description="", linked_course_id="")
        db.add(course)
        await db.commit()
        await db.refresh(course)
        bc_id = course.id

    base_order = await bank_course_service.next_chapter_order(db, bc_id) if bc_id else 0
    created: list[QuestionBank] = []
    skipped_total = 0
    for idx, b in enumerate(bundles):
        report = bank_service.build_bank_report(
            b["questions"], b["skipped"], file_name, b["name"]
        )
        skipped_total += len(b["skipped"])
        created.append(
            await bank_service.create_bank(
                db,
                b["questions"],
                report,
                data,
                document_id=doc_id,
                bank_course_id=bc_id,
                chapter_order=(base_order + idx) if bc_id else 0,
            )
        )
    chapter_map = await bank_kp_service.resolve_chapter_info(db, [doc_id])
    course_name_map = await bank_course_service.resolve_bank_course_names(db, [bc_id])
    stats_map = await bank_service.bulk_bank_stats(db, [b.id for b in created])
    return BankBundlesImportOut(
        ok=True,
        banks=[
            _bank_out(b, stats_map.get(b.id, {}), chapter_map, course_name_map)
            for b in created
        ],
        skipped_total=skipped_total,
        bank_course_id=bc_id,
    )


@router.get("/chapter-options", response_model=list[BankChapterOptionOut])
async def bank_chapter_options(db: AsyncSession = Depends(get_db)):
    """历史兼容：章节题库挂靠下拉选项（Document → Course 联表）。"""
    items = await bank_kp_service.list_chapter_options(db)
    return [BankChapterOptionOut(**it) for it in items]


# ============== 题库课程（BankCourse）静态前缀路由（须先于 /{bank_id}） ==============


@router.get("/course-options", response_model=list[BankLinkedCourseOptionOut])
async def bank_course_options(db: AsyncSession = Depends(get_db)):
    """题库课程可选关联的学习课程（跳过 archived）。"""
    items = await bank_course_service.list_linked_course_options(db)
    return [BankLinkedCourseOptionOut(**it) for it in items]


@router.get("/courses", response_model=list[BankCourseOut])
async def list_bank_courses(
    linked_course_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """题库课程列表（含各章列表与精准聚合统计）；支持 ?linked_course_id= 过滤。"""
    stmt = select(BankCourse).order_by(BankCourse.sort_order.asc(), BankCourse.created_at.desc())
    if linked_course_id is not None:
        stmt = stmt.where(BankCourse.linked_course_id == linked_course_id.strip())
    courses = list((await db.scalars(stmt)).all())
    if not courses:
        return []
    course_ids = [c.id for c in courses]
    all_banks = list(
        (
            await db.scalars(
                select(QuestionBank)
                .where(QuestionBank.bank_course_id.in_(course_ids))
                .order_by(QuestionBank.chapter_order.asc(), QuestionBank.created_at.asc())
            )
        ).all()
    )
    banks_by_course: dict[str, list[QuestionBank]] = {cid: [] for cid in course_ids}
    for b in all_banks:
        banks_by_course.setdefault(b.bank_course_id, []).append(b)
    all_bank_ids = [b.id for b in all_banks]
    bank_stats_map = await bank_service.bulk_bank_stats(db, all_bank_ids)
    course_stats_map = await bank_course_service.bulk_course_stats(
        db, {cid: [b.id for b in bs] for cid, bs in banks_by_course.items()}
    )
    chapter_map = await bank_kp_service.resolve_chapter_info(
        db, [b.document_id or "" for b in all_banks]
    )
    linked_map = await bank_course_service.resolve_linked_course_titles(
        db, [c.linked_course_id or "" for c in courses]
    )
    course_name_map = {c.id: c.name for c in courses}
    return [
        BankCourseOut(
            id=c.id,
            name=c.name,
            description=c.description or "",
            linked_course_id=c.linked_course_id or "",
            linked_course_title=linked_map.get(c.linked_course_id or "", ""),
            sort_order=int(getattr(c, "sort_order", 0) or 0),
            chapter_count=len(banks_by_course.get(c.id, [])),
            created_at=c.created_at,
            updated_at=c.updated_at or "",
            stats=BankStatsOut(**course_stats_map.get(c.id, {})),
            chapters=[
                _bank_out(b, bank_stats_map.get(b.id, {}), chapter_map, course_name_map)
                for b in banks_by_course.get(c.id, [])
            ],
        )
        for c in courses
    ]


@router.post("/courses", response_model=BankCourseOut)
async def create_bank_course(
    body: BankCourseCreateIn, db: AsyncSession = Depends(get_db)
):
    """新建题库课程。"""
    try:
        linked_id = await bank_course_service.normalize_linked_course_id(
            db, body.linked_course_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    course = BankCourse(
        name=body.name,
        description=body.description,
        linked_course_id=linked_id,
    )
    db.add(course)
    await db.commit()
    await db.refresh(course)
    return await _bank_course_out_one(db, course)


@router.get("/courses/{course_id}", response_model=BankCourseOut)
async def get_bank_course(course_id: str, db: AsyncSession = Depends(get_db)):
    course = await _bank_course_or_404(db, course_id)
    return await _bank_course_out_one(db, course)


@router.patch("/courses/{course_id}", response_model=BankCourseOut)
async def update_bank_course(
    course_id: str, body: BankCourseUpdateIn, db: AsyncSession = Depends(get_db)
):
    course = await _bank_course_or_404(db, course_id)
    changed = False
    if body.name is not None:
        course.name = body.name
        changed = True
    if body.description is not None:
        course.description = body.description
        changed = True
    if body.linked_course_id is not None:
        try:
            course.linked_course_id = await bank_course_service.normalize_linked_course_id(
                db, body.linked_course_id
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        changed = True
    if changed:
        course.updated_at = utcnow_iso()
    await db.commit()
    await db.refresh(course)
    return await _bank_course_out_one(db, course)


@router.delete("/courses/{course_id}")
async def delete_bank_course(
    course_id: str,
    delete_banks: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    course = await _bank_course_or_404(db, course_id)
    await bank_course_service.delete_bank_course(db, course, delete_banks=delete_banks)
    return {"ok": True}


@router.put("/courses/{course_id}/reorder", response_model=BankCourseOut)
async def reorder_bank_course(
    course_id: str, body: BankCourseReorderIn, db: AsyncSession = Depends(get_db)
):
    course = await _bank_course_or_404(db, course_id)
    await bank_course_service.reorder_course_chapters(db, course_id, body.bank_ids)
    await db.refresh(course)
    return await _bank_course_out_one(db, course)


@router.put("/reorder")
async def reorder_bank_list(
    body: BankListReorderIn, db: AsyncSession = Depends(get_db)
):
    await bank_course_service.reorder_bank_list(
        db,
        items=[it.model_dump() for it in body.items],
        course_chapters=body.course_chapters,
    )
    return {"ok": True}


@router.get("/courses/{course_id}/stats", response_model=BankStatsOut)
async def bank_course_stats(course_id: str, db: AsyncSession = Depends(get_db)):
    await _bank_course_or_404(db, course_id)
    bank_ids = list(
        (
            await db.scalars(
                select(QuestionBank.id).where(QuestionBank.bank_course_id == course_id)
            )
        ).all()
    )
    stats = await bank_course_service.course_stats(db, bank_ids)
    return BankStatsOut(**stats)


@router.post("/courses/{course_id}/question-images")
async def bank_course_question_images(
    course_id: str,
    question_ids: list[str] = Body(embed=True, min_length=1, max_length=50),
    db: AsyncSession = Depends(get_db),
):
    """跨章节模考续答补图：仅限本课程下属题库的题目。"""
    await _bank_course_or_404(db, course_id)
    bank_ids = list(
        (
            await db.scalars(
                select(QuestionBank.id).where(QuestionBank.bank_course_id == course_id)
            )
        ).all()
    )
    if not bank_ids:
        return {"images": {}}
    rows = await db.execute(
        select(BankQuestion.id, BankQuestion.images).where(
            BankQuestion.bank_id.in_(bank_ids),
            BankQuestion.id.in_(question_ids),
        )
    )
    return {
        "images": {qid: bank_service.parse_question_images(raw) for qid, raw in rows}
    }


@router.post("/courses/{course_id}/round", response_model=BankRoundOut)
async def draw_bank_course_round(
    course_id: str, body: BankCourseRoundRequest, db: AsyncSession = Depends(get_db)
):
    """跨章节全课抽轮：支持勾选部分章节子集，非 recite 模式绝不泄答案/解析。"""
    await _bank_course_or_404(db, course_id)
    chapters = list(
        (
            await db.scalars(
                select(QuestionBank)
                .where(QuestionBank.bank_course_id == course_id)
                .order_by(QuestionBank.chapter_order.asc(), QuestionBank.created_at.asc())
            )
        ).all()
    )
    if not chapters:
        raise HTTPException(status_code=400, detail="该题库课程暂无章节")
    chapter_name_map = {b.id: b.name for b in chapters}
    if body.bank_ids:
        allowed = {b.id for b in chapters}
        selected_ids = [b.id for b in chapters if b.id in set(body.bank_ids) and b.id in allowed]
        if not selected_ids:
            raise HTTPException(status_code=400, detail="请至少选择一个属于本课程的章节")
    else:
        selected_ids = [b.id for b in chapters]

    questions, pool_size = await bank_course_service.draw_round_multi(
        db, selected_ids, body.mode, body.size
    )
    if not questions:
        if body.mode == "wrong":
            detail = "所选章节错题池为空"
        elif body.mode == "today_wrong":
            detail = "今日错题为空，去刷题或重刷历史错题吧"
        elif body.mode == "new":
            detail = "所选章节新题已全部刷完（可切换【做题模式】综合复习）"
        elif body.mode == "essay":
            detail = "所选章节暂无简答/主观题"
        else:
            has_any = await db.scalar(
                select(BankQuestion.id)
                .where(BankQuestion.bank_id.in_(selected_ids))
                .limit(1)
            )
            detail = (
                "所选章节的客观题均缺少标准答案，请先使用「AI 补答案」或手动纠错补充后再刷题"
                if has_any
                else "所选章节暂无题目"
            )
        raise HTTPException(status_code=400, detail=detail)

    latest = await bank_course_service.latest_attempts_multi(db, selected_ids)
    mastered_ids = await bank_course_service.mastered_question_ids_multi(
        db, selected_ids
    )
    is_recite = body.mode == "recite"
    outs = [
        _question_out(
            q,
            include_explanation=bool(latest.get(q.id) and latest[q.id].passed),
            include_answer=is_recite,
            mastered=q.id in mastered_ids,
            bank_name=chapter_name_map.get(q.bank_id, ""),
        )
        for q in questions
    ]
    return BankRoundOut(
        bank_id=f"course:{course_id}",
        mode=body.mode,
        questions=outs,
        wrong_pool_size=pool_size,
    )


@router.get("/courses/{course_id}/wrong", response_model=list[BankWrongQuestionOut])
async def bank_course_wrong_book(
    course_id: str,
    group: str = Query("unmastered"),
    db: AsyncSession = Depends(get_db),
):
    """跨章节错题/标记五分组浏览（含答案、解析与所属章节名称）。"""
    allowed_groups = ("unmastered", "mastered", "key", "favorite", "slain", "all")
    if group not in allowed_groups:
        raise HTTPException(
            status_code=400,
            detail=f"未知分组：{group}（可选：{' / '.join(allowed_groups)}）",
        )
    await _bank_course_or_404(db, course_id)
    chapters = list(
        (
            await db.scalars(
                select(QuestionBank)
                .where(QuestionBank.bank_course_id == course_id)
                .order_by(QuestionBank.chapter_order.asc(), QuestionBank.created_at.asc())
            )
        ).all()
    )
    if not chapters:
        return []
    chapter_order = {b.id: i for i, b in enumerate(chapters)}
    chapter_name_map = {b.id: b.name for b in chapters}
    bank_ids = [b.id for b in chapters]
    raw_questions = list(
        (
            await db.scalars(
                select(BankQuestion)
                .where(BankQuestion.bank_id.in_(bank_ids))
                .order_by(BankQuestion.seq)
            )
        ).all()
    )
    questions = sorted(
        raw_questions, key=lambda q: (chapter_order.get(q.bank_id, 999999), q.seq)
    )
    mastered_ids = await bank_course_service.mastered_question_ids_multi(db, bank_ids)
    latest_atts = await bank_course_service.latest_attempts_multi(db, bank_ids)

    if group == "unmastered":
        wrong_ids = set(await bank_course_service.wrong_question_ids_multi(db, bank_ids))
        picked = [q for q in questions if q.id in wrong_ids]
        picked = bank_service._dedup_question_list(picked)  # noqa: SLF001
    elif group == "mastered":
        picked = [q for q in questions if q.id in mastered_ids]
        picked = bank_service._dedup_question_list(picked)  # noqa: SLF001
    elif group == "key":
        picked = [q for q in questions if q.is_key]
    elif group == "favorite":
        picked = [q for q in questions if q.is_favorite]
    elif group == "slain":
        picked = [q for q in questions if q.is_slain]
    else:
        picked = questions

    return [
        _wrong_out(
            q,
            mastered=q.id in mastered_ids,
            last_answer=(latest_atts[q.id].content if q.id in latest_atts else ""),
            bank_name=chapter_name_map.get(q.bank_id, ""),
            is_doubtful=bool(latest_atts[q.id].is_doubtful) if q.id in latest_atts else False,
        )
        for q in picked
    ]


@router.post("/paste-parse", response_model=PasteParseResponse)
async def paste_parse(body: PasteParseRequest, db: AsyncSession = Depends(get_db)):
    """剪贴板杂乱文本一键智能切题解析（§6）。"""
    raw_text = body.text.strip()
    if not raw_text:
        raise HTTPException(status_code=400, detail="待解析的试题文本不能为空")

    prompt = render_prompt("bank_text_parse")
    adapter = await create_adapter_from_settings(db, scene="generation")
    try:
        parsed = await adapter.chat_json(
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": f"请解析以下试题文本并结构化输出：\n\n{raw_text}"},
            ],
            schema=PasteParseResponse,
        )
    except LLMError as e:
        logger.error("paste parse failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail=f"试题切分解析失败：{e.message}") from e
    except Exception as e:  # noqa: BLE001
        logger.exception("paste parse failed")
        raise HTTPException(status_code=500, detail="试题切分解析失败，请稍后重试") from e

    return parsed


def _format_parsed_questions(questions: list[ParsedTextQuestionItem]) -> list[dict]:
    formatted = []
    for i, q in enumerate(questions, 1):
        title = q.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail=f"第 {i} 题题干不能为空")

        raw_qtype = (q.qtype or "").strip().lower()
        qtype = raw_qtype if raw_qtype in ("single", "multi", "judge", "essay") else "single"

        if qtype == "judge":
            opts: list[str] = []
            ans = "A" if q.answer.strip().upper() in ("A", "TRUE", "T", "对", "正确", "1", "YES", "√", "是") else "B"
            ans_raw = "正确" if ans == "A" else "错误"
        elif qtype == "essay":
            opts = []
            ans = q.answer.strip()
            ans_raw = ans
        else:
            raw_opts = [opt.strip() for opt in q.options if opt.strip()]
            if len(raw_opts) < 2:
                raise HTTPException(status_code=400, detail=f"第 {i} 题「{title[:20]}」至少需要提供 2 个非空选项")
            opts = (raw_opts + [""] * 8)[:8]
            # 与文件导入同口径归一化：LLM 切题可能输出 "AC"、"A."、"B，C" 等非规范答案，
            # 不归一会导致 judge_answer 永远判错
            try:
                ans = bank_service.normalize_answer(qtype, q.answer.strip(), i, allow_empty=True)
            except BankParseError as e:
                raise HTTPException(status_code=400, detail=f"第 {i} 题：{e}") from e
            ans_raw = ans.replace(",", "、") if ans else ""

        formatted.append({
            "seq": i,
            "qtype": qtype,
            "title": title,
            "options": opts,
            "answer": ans,
            "answer_raw": ans_raw,
            "difficulty": q.difficulty or "普通",
            "explanation": q.explanation or "",
            "images": [],
        })
    return formatted


@router.post("/paste-import", response_model=BankOut)
async def paste_import(body: PasteImportRequest, db: AsyncSession = Depends(get_db)):
    """将剪贴板解析/编辑后的试题列表确认落库为新题库（§6）。"""
    if not body.questions:
        raise HTTPException(status_code=400, detail="导入题目列表不能为空")

    formatted_questions = _format_parsed_questions(body.questions)
    report = {
        "name": body.name.strip() or "剪贴板切题题库",
        "source_file": "clipboard_paste.txt",
    }
    file_bytes = json.dumps([q.model_dump() for q in body.questions], ensure_ascii=False, indent=2).encode("utf-8")
    try:
        doc_id = await bank_kp_service.normalize_document_id(db, body.document_id or "")
        bc_id = await bank_course_service.normalize_bank_course_id(
            db, body.bank_course_id or ""
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    bank = await bank_service.create_bank(
        db,
        formatted_questions,
        report,
        file_bytes,
        document_id=doc_id,
        bank_course_id=bc_id,
    )
    return await _bank_out_one(db, bank)


@router.post("/{bank_id}/questions", response_model=BankAddQuestionsOut)
async def add_questions(
    bank_id: str,
    body: BankAddQuestionsRequest,
    db: AsyncSession = Depends(get_db),
):
    """向指定已有题库追加一道或多道题目。"""
    bank = await _bank_or_404(db, bank_id)
    if not body.questions:
        raise HTTPException(status_code=400, detail="添加题目列表不能为空")

    formatted = _format_parsed_questions(body.questions)
    added = await bank_service.append_questions(db, bank, formatted)
    return BankAddQuestionsOut(
        ok=True,
        added=added,
        question_count=bank.question_count,
    )


@router.post("/{bank_id}/import-file", response_model=BankAddQuestionsOut)
async def import_file_to_bank(
    bank_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """上传题库文件（表格/CSV/JSON/Markdown/TXT/PDF）向已有题库追加题目。"""
    bank = await _bank_or_404(db, bank_id)
    data, file_name = await _read_upload(file)
    try:
        questions, report = await parse_bank_with_vision_async(db, data, file_name)
    except BankParseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not questions:
        raise HTTPException(status_code=400, detail="文件中未解析出有效试题")

    added = await bank_service.append_questions(db, bank, questions)
    return BankAddQuestionsOut(
        ok=True,
        added=added,
        question_count=bank.question_count,
    )


@router.post("/{bank_id}/replace-analyze", response_model=BankReplaceAnalyzeOut)
async def replace_bank_analyze(
    bank_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """上传新题库文件对比分析：分析保留已答题目、移出题目与答案校准题，纯分析不写库。"""
    bank = await _bank_or_404(db, bank_id)
    data, file_name = await _read_upload(file)
    try:
        questions, report = await parse_bank_with_vision_async(db, data, file_name)
    except BankParseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not questions:
        raise HTTPException(status_code=400, detail="新表格中未解析出有效试题")

    analysis = await bank_service.analyze_bank_replacement(
        db, bank, questions, file_name, skipped_total=report.get("skipped_total", 0)
    )
    return BankReplaceAnalyzeOut(**analysis)


@router.post("/{bank_id}/replace", response_model=BankOut)
async def replace_bank_confirm(
    bank_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """确认使用新题库文件全量替换当前题库：继承历史作答记录、重排seq、清理冗余题与作答。"""
    bank = await _bank_or_404(db, bank_id)
    data, file_name = await _read_upload(file)
    try:
        questions, report = await parse_bank_with_vision_async(db, data, file_name)
    except BankParseError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not questions:
        raise HTTPException(status_code=400, detail="新表格中未解析出有效试题")

    updated_bank = await bank_service.replace_bank_with_questions(
        db, bank, questions, file_name, data
    )
    stats = await bank_service.bank_stats(db, updated_bank)
    return await _bank_out_one(db, updated_bank)


@router.post("", response_model=BankOut)
async def create_empty_bank(
    body: BankCreateIn, db: AsyncSession = Depends(get_db)
):
    """手动新建空白章节题库（无需传文件或调用 AI），可随后手动添加单题。"""
    course_id = (body.bank_course_id or "").strip()
    chapter_order = 0
    if course_id:
        course = await db.get(BankCourse, course_id)
        if course is None:
            raise HTTPException(status_code=404, detail="指定的题库课程不存在")
        chapter_order = await bank_course_service.next_chapter_order(db, course_id)
    bank = QuestionBank(
        name=body.name,
        source_file="",
        bank_course_id=course_id,
        chapter_order=chapter_order,
        question_count=0,
        updated_at=utcnow_iso(),
    )
    db.add(bank)
    await db.commit()
    await db.refresh(bank)
    return await _bank_out_one(db, bank)


@router.get("", response_model=list[BankOut])
async def list_banks(
    document_id: str | None = Query(None),
    bank_course_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """题库列表；支持 ?bank_course_id=（传空串过滤独立题库）与兼容 ?document_id=。"""
    stmt = select(QuestionBank)
    if document_id is not None:
        stmt = stmt.where(QuestionBank.document_id == document_id.strip())
    if bank_course_id is not None:
        stmt = stmt.where(QuestionBank.bank_course_id == bank_course_id.strip())
    stmt = stmt.order_by(
        QuestionBank.chapter_order.asc(),
        QuestionBank.sort_order.asc(),
        QuestionBank.created_at.desc(),
    )
    banks = (await db.scalars(stmt)).all()
    # 批量统计（聚合查询 + 内存组装），消除逐库 bank_stats 的 N+1
    stats_map = await bank_service.bulk_bank_stats(db, [b.id for b in banks])
    chapter_map = await bank_kp_service.resolve_chapter_info(
        db, [b.document_id or "" for b in banks]
    )
    course_name_map = await bank_course_service.resolve_bank_course_names(
        db, [b.bank_course_id or "" for b in banks]
    )
    return [
        _bank_out(b, stats_map.get(b.id, {}), chapter_map, course_name_map)
        for b in banks
    ]


@router.get("/{bank_id}/stats", response_model=BankStatsOut)
async def bank_stats(bank_id: str, db: AsyncSession = Depends(get_db)):
    bank = await _bank_or_404(db, bank_id)
    return BankStatsOut(**(await bank_service.bank_stats(db, bank)))


@router.post("/{bank_id}/question-images")
async def question_images(
    bank_id: str,
    question_ids: list[str] = Body(embed=True, min_length=1, max_length=50),
    db: AsyncSession = Depends(get_db),
):
    """模考续答只补取本题库指定题目的配图。"""
    rows = await db.execute(
        select(BankQuestion.id, BankQuestion.images).where(
            BankQuestion.bank_id == bank_id, BankQuestion.id.in_(question_ids)
        )
    )
    return {"images": {qid: bank_service.parse_question_images(raw) for qid, raw in rows}}


@router.post("/{bank_id}/round", response_model=BankRoundOut)
async def draw_round(
    bank_id: str, body: BankRoundRequest, db: AsyncSession = Depends(get_db)
):
    bank = await _bank_or_404(db, bank_id)
    questions, pool_size = await bank_service.draw_round(db, bank, body.mode, body.size)
    if not questions:
        if body.mode == "wrong":
            detail = f"错题池为空（共 {bank.question_count} 题）"
        elif body.mode == "today_wrong":
            detail = "今日错题为空，去刷题或重刷历史错题吧"
        elif body.mode == "new":
            detail = f"新题已全部刷完（题库共 {bank.question_count} 题均已作答过，可选择【做题模式】综合复习）"
        elif body.mode == "essay":
            detail = "该题库暂无简答/主观题"
        else:
            detail = (
                "当前题库的客观题均缺少标准答案，请先使用「AI 补答案」或手动纠错补充后再刷题"
                if bank.question_count > 0
                else "题库为空"
            )
        raise HTTPException(status_code=400, detail=detail)
    # 已有 AI 解析仅对"答对过"的题回带（复习时可直接看），未答/答错的不预告
    latest = await bank_service.latest_attempts(db, bank.id)
    mastered_ids = await bank_service.mastered_question_ids(db, bank.id)
    is_recite = body.mode == "recite"
    outs = [
        _question_out(
            q,
            include_explanation=bool(latest.get(q.id) and latest[q.id].passed),
            include_answer=is_recite,
            mastered=q.id in mastered_ids,
        )
        for q in questions
    ]
    return BankRoundOut(
        bank_id=bank.id,
        mode=body.mode,
        questions=outs,
        wrong_pool_size=pool_size,
    )


@router.post("/attempts", response_model=BankAttemptResult)
async def submit_attempt(
    body: BankAttemptRequest, db: AsyncSession = Depends(get_db)
):
    def _attempt_result(att: BankAttempt, q: BankQuestion) -> BankAttemptResult:
        return BankAttemptResult(
            attempt_id=att.id,
            passed=bool(att.passed),
            is_doubtful=bool(att.is_doubtful),
            user_answer=att.content,
            answer=q.answer,
            correct_answer=bank_service.format_correct_answer(q),
            answer_raw=q.answer_raw,
            explanation=q.explanation,
            ai_explanation=q.ai_explanation or "",
        )

    def _conflict_response(att: BankAttempt, q: BankQuestion) -> JSONResponse:
        """409 携带判冲突端（本地）原记录，客户端无需再查云端/本地即可确认。"""
        return JSONResponse(
            status_code=409,
            content={
                "detail": "该作答已按原自评结果落库，如需改评请重新提交",
                "conflict_source": "local",
                "conflict": _attempt_result(att, q).model_dump(),
            },
        )

    # issue 07：请求可携带 attempt_id（网页端/重试/云端备份贯穿同一 ID）；限安全字符集
    requested_id = (body.attempt_id or "").strip()
    if requested_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", requested_id):
        raise HTTPException(status_code=400, detail="attempt_id 格式无效")
    q = await db.get(BankQuestion, body.question_id)
    if q is None:
        raise HTTPException(status_code=404, detail="题目不存在")
    async with bank_service._bank_lock(q.bank_id):
        # 锁内重读题目，防止并发替换或修改删除题目导致外键报错。
        # populate_existing 必须加（v0.5.8 体检 P2）：裸 get 命中 identity map 不发 SQL，
        # 锁外读到的旧答案会被用来判分——与 update_question 同一 bug 类，此处补齐口径
        fresh_q = await db.get(BankQuestion, body.question_id, populate_existing=True)
        if fresh_q is None:
            raise HTTPException(status_code=404, detail="题目不存在或已被移除")
        q = fresh_q
        # 幂等重试：同一 attempt_id 已存在则直接返回原结果，不重复落库
        if requested_id:
            existing_att = await db.get(BankAttempt, requested_id, populate_existing=True)
            if existing_att is not None:
                if existing_att.question_id != q.id:
                    raise HTTPException(status_code=409, detail="attempt_id 已用于其他题目")
                # 主观题：同 ID 已按某个自评结果落库后，不能用同 ID 改选相反自评（否则返回旧评分误导）；
                # 需要改变自评结果时应以新的 attempt_id 重新提交。
                if (
                    q.qtype == QUESTION_ESSAY
                    and body.self_passed is not None
                    and bool(existing_att.passed) != bool(body.self_passed)
                ):
                    return _conflict_response(existing_att, q)
                return _attempt_result(existing_att, q)
        if q.qtype == QUESTION_ESSAY:
            # 主观题：先返回参考答案自查；self_passed 为 None 时尚未落库（grade_pending），
            # 学员核对参考答案后自评 True/False 再带自评结果提交落库。
            user_ans = "\n".join(x for x in body.content if x is not None).strip()
            if not user_ans:
                raise HTTPException(status_code=400, detail="请填写你的作答后再提交")
            if body.self_passed is None:
                return BankAttemptResult(
                    attempt_id=requested_id or "",
                    passed=False,
                    is_doubtful=body.is_doubtful,
                    user_answer=user_ans,
                    answer=q.answer,
                    correct_answer=bank_service.format_correct_answer(q),
                    answer_raw=q.answer_raw,
                    explanation=q.explanation,
                    ai_explanation=q.ai_explanation or "",
                    grade_pending=True,
                )
            passed = bool(body.self_passed)
            attempt = BankAttempt(
                **({"id": requested_id} if requested_id else {}),
                bank_id=q.bank_id,
                question_id=q.id,
                content=user_ans,
                passed=passed,
                is_doubtful=body.is_doubtful,
            )
            db.add(attempt)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                raise HTTPException(status_code=404, detail="题目已被更新或删除")
            if passed and not body.is_doubtful:
                trigger_misconception_auto_resolve(MISCONCEPTION_SOURCE_BANK_QUESTION, q.id)
            return BankAttemptResult(
                attempt_id=attempt.id,
                passed=passed,
                is_doubtful=body.is_doubtful,
                user_answer=user_ans,
                answer=q.answer,
                correct_answer=bank_service.format_correct_answer(q),
                answer_raw=q.answer_raw,
                explanation=q.explanation,
                ai_explanation=q.ai_explanation or "",
            )
        if q.qtype != QUESTION_ESSAY and not (q.answer or "").strip():
            raise HTTPException(
                status_code=400,
                detail="该题尚未设置标准答案，无法自动判分。请先使用「AI 补答案」或点击「纠错」补充答案。",
            )
        passed = bank_service.judge_answer(q.qtype, q.answer, body.content)
        user_ans = ",".join(x.strip().upper() for x in body.content if x and x.strip())
        attempt = BankAttempt(
            **({"id": requested_id} if requested_id else {}),
            bank_id=q.bank_id,
            question_id=q.id,
            content=user_ans,
            passed=passed,
            is_doubtful=body.is_doubtful,
        )
        db.add(attempt)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(status_code=404, detail="题目已被更新或删除")

    # 盲区证据闭环：独立做对（未存疑）时自动关闭挂在该题上的盲区
    if passed and not body.is_doubtful:
        trigger_misconception_auto_resolve(MISCONCEPTION_SOURCE_BANK_QUESTION, q.id)

    return BankAttemptResult(
        attempt_id=attempt.id,
        passed=passed,
        is_doubtful=body.is_doubtful,
        user_answer=user_ans,
        answer=q.answer,
        correct_answer=bank_service.format_correct_answer(q),
        answer_raw=q.answer_raw,
        explanation=q.explanation,
        ai_explanation=q.ai_explanation or "",
    )


@router.get("/attempts/{attempt_id}", response_model=BankAttemptResult)
async def get_attempt(
    attempt_id: str,
    question_id: str = Query("", description="所属题目 id，传入时校验归属"),
    db: AsyncSession = Depends(get_db),
):
    """按 attempt_id 查询已落库的作答结果；不存在返回 404（供客户端在改评前确认原结果）。"""
    att = await db.get(BankAttempt, attempt_id, populate_existing=True)
    if att is None:
        raise HTTPException(status_code=404, detail="作答记录不存在")
    if question_id and att.question_id != question_id:
        raise HTTPException(status_code=409, detail="attempt_id 已用于其他题目")
    q = await db.get(BankQuestion, att.question_id)
    if q is None:
        raise HTTPException(status_code=404, detail="题目不存在或已被移除")
    return BankAttemptResult(
        attempt_id=att.id,
        passed=bool(att.passed),
        is_doubtful=bool(att.is_doubtful),
        user_answer=att.content,
        answer=q.answer,
        correct_answer=bank_service.format_correct_answer(q),
        answer_raw=q.answer_raw,
        explanation=q.explanation,
        ai_explanation=q.ai_explanation or "",
    )


@router.post("/attempts/{attempt_id}/revoke")
async def revoke_attempt(attempt_id: str, db: AsyncSession = Depends(get_db)):
    """误触撤回：撤销本题最近一次作答（软删 is_revoked=True，统计口径整体排除）。

    仅放行本题当前最近一次作答：撤回后上一条自动回到「最近」位置，可连续撤回
    逐条清掉误触历史；历史中间记录不允许跳着撤，避免「最近一次」口径被绕过。
    """
    att = await db.get(BankAttempt, attempt_id)
    if att is None or att.is_revoked:
        raise HTTPException(status_code=404, detail="作答记录不存在或已撤回")
    async with bank_service._bank_lock(att.bank_id):
        # 锁内重读，防并发撤回/题目替换交错（populate_existing 口径对齐 update_question）
        fresh = await db.get(BankAttempt, attempt_id, populate_existing=True)
        if fresh is None or fresh.is_revoked:
            raise HTTPException(status_code=404, detail="作答记录不存在或已撤回")
        latest_id = await db.scalar(
            select(BankAttempt.id)
            .where(
                BankAttempt.question_id == fresh.question_id,
                BankAttempt.is_revoked.is_(False),
            )
            .order_by(BankAttempt.created_at.desc())
            .limit(1)
        )
        if latest_id != fresh.id:
            raise HTTPException(status_code=409, detail="只能撤回本题最近一次作答")
        fresh.is_revoked = True
        # 新者胜时间戳（v0.5.8 体检 P1）：撤回状态经同步传播时不被云端旧快照回退
        fresh.updated_at = utcnow_iso()
        await db.commit()
    return {"ok": True, "question_id": fresh.question_id}


@router.get("/{bank_id}/wrong", response_model=list[BankWrongQuestionOut])
async def wrong_book(
    bank_id: str,
    group: str = Query("unmastered"),
    db: AsyncSession = Depends(get_db),
):
    """错题/分组浏览（含答案与解析）：默认 unmastered 等价原错题池（向后再兼容）。

    - unmastered：最近一次作答未通过或存疑（错题池，去重口径不变）
    - mastered：连续答对达阈值的已掌握题
    - key / favorite / slain：按人工标记筛选
    - all：题库全部题目
    """
    allowed_groups = ("unmastered", "mastered", "key", "favorite", "slain", "all")
    if group not in allowed_groups:
        raise HTTPException(
            status_code=400,
            detail=f"未知分组：{group}（可选：{' / '.join(allowed_groups)}）",
        )
    bank = await _bank_or_404(db, bank_id)
    questions = (
        await db.scalars(
            select(BankQuestion)
            .where(BankQuestion.bank_id == bank.id)
            .order_by(BankQuestion.seq)
        )
    ).all()
    mastered_ids = await bank_service.mastered_question_ids(db, bank.id)
    latest_atts = await bank_service.latest_attempts(db, bank.id)

    if group == "unmastered":
        wrong_ids = set(await bank_service.wrong_question_ids(db, bank.id))
        picked = [q for q in questions if q.id in wrong_ids]
        # 与 services.bank.draw_round("wrong") 同款指纹去重（题库可能含完全相同的重复题）
        picked = bank_service._dedup_question_list(picked)  # noqa: SLF001
    elif group == "mastered":
        picked = [q for q in questions if q.id in mastered_ids]
        picked = bank_service._dedup_question_list(picked)  # noqa: SLF001
    elif group == "key":
        picked = [q for q in questions if q.is_key]
    elif group == "favorite":
        picked = [q for q in questions if q.is_favorite]
    elif group == "slain":
        picked = [q for q in questions if q.is_slain]
    else:
        picked = list(questions)

    return [
        _wrong_out(
            q,
            q.id in mastered_ids,
            last_answer=(latest_atts[q.id].content if q.id in latest_atts else ""),
            is_doubtful=bool(latest_atts[q.id].is_doubtful) if q.id in latest_atts else False,
        )
        for q in picked
    ]


@router.patch("/questions/{question_id}/mark", response_model=BankQuestionMarkOut)
async def mark_bank_question(
    question_id: str,
    body: BankQuestionMarkIn,
    db: AsyncSession = Depends(get_db),
):
    """切换题目标记（收藏 / 重点 / 已斩）：至少提供一项，刷新 updated_at 供同步传播。"""
    q = await db.get(BankQuestion, question_id)
    if q is None:
        raise HTTPException(status_code=404, detail="题目不存在")
    bank_id = q.bank_id
    async with bank_service._bank_lock(bank_id):
        fresh = await db.get(BankQuestion, question_id, populate_existing=True)
        if fresh is None:
            raise HTTPException(status_code=404, detail="题目不存在或已被移除")
        if body.is_favorite is not None:
            fresh.is_favorite = bool(body.is_favorite)
        if body.is_key is not None:
            fresh.is_key = bool(body.is_key)
        if body.is_slain is not None:
            fresh.is_slain = bool(body.is_slain)
        fresh.updated_at = utcnow_iso()
        await db.commit()
        q = fresh
    mastered_ids = await bank_service.mastered_question_ids(db, bank_id)
    return BankQuestionMarkOut(
        ok=True, question=_wrong_out(q, q.id in mastered_ids)
    )


@router.patch(
    "/questions/{question_id}/knowledge-point",
    response_model=BankQuestionKnowledgePointOut,
)
async def set_bank_question_knowledge_point(
    question_id: str,
    body: BankQuestionKnowledgePointIn,
    db: AsyncSession = Depends(get_db),
):
    """关联/解除关联知识点：空串解除；非空 id 必须属于当前关联的学习课程；刷新 updated_at 供同步传播。"""
    q = await db.get(BankQuestion, question_id)
    if q is None:
        raise HTTPException(status_code=404, detail="题目不存在")
    kp_id = (body.knowledge_point_id or "").strip()
    bank_id = q.bank_id
    async with bank_service._bank_lock(bank_id):
        fresh = await db.get(BankQuestion, question_id, populate_existing=True)
        if fresh is None:
            raise HTTPException(status_code=404, detail="题目不存在或已被移除")
        if kp_id and not await bank_kp_service.can_link(db, bank_id, kp_id):
            raise HTTPException(status_code=400, detail="请选择当前关联学习课程中的知识点")
        fresh.knowledge_point_id = kp_id
        fresh.updated_at = utcnow_iso()
        await db.commit()
        q = fresh
    mastered_ids = await bank_service.mastered_question_ids(db, bank_id)
    return BankQuestionKnowledgePointOut(
        ok=True, question=_wrong_out(q, q.id in mastered_ids)
    )


@router.get("/{bank_id}/knowledge-report", response_model=BankKnowledgeReportOut)
async def bank_knowledge_report(bank_id: str, db: AsyncSession = Depends(get_db)):
    """本题库按已关联知识点聚合的薄弱报告。"""
    await _bank_or_404(db, bank_id)
    items = await bank_kp_service.knowledge_report(db, bank_id)
    return BankKnowledgeReportOut(items=items)


@router.post(
    "/{bank_id}/ai-link-knowledge-points",
    response_model=BankAiLinkKnowledgePointsOut,
)
async def ai_link_knowledge_points(
    bank_id: str,
    body: BankAiLinkKnowledgePointsIn,
    db: AsyncSession = Depends(get_db),
):
    """AI 自动关联知识点（逐题串行，单题失败不中断）。"""
    bank = await _bank_or_404(db, bank_id)
    try:
        result = await bank_kp_service.ai_link_knowledge_points(
            db,
            bank,
            scope=body.scope,
            limit=body.limit,
        )
    except LLMNotConfiguredError as e:
        raise HTTPException(
            status_code=400, detail="尚未配置 LLM 服务，无法自动关联知识点"
        ) from e
    except LLMError as e:
        logger.exception("Bank ai-link-knowledge-points failed")
        raise HTTPException(status_code=500, detail=f"AI 关联知识点失败：{e.message}") from e
    except Exception as e:  # noqa: BLE001
        logger.exception("Bank ai-link-knowledge-points failed")
        raise HTTPException(status_code=500, detail="AI 关联知识点失败，请稍后重试") from e
    return BankAiLinkKnowledgePointsOut(**result)


@router.post("/{bank_id}/ai-fill", response_model=BankAiFillOut)
async def ai_fill_bank(
    bank_id: str,
    body: BankAiFillIn,
    db: AsyncSession = Depends(get_db),
):
    """AI 补答案 / 解析（逐题串行，单题失败不中断）。"""
    bank = await _bank_or_404(db, bank_id)
    try:
        result = await bank_service.ai_fill_bank(
            db,
            bank,
            scope=body.scope,
            style=body.style,
            limit=body.limit,
        )
    except LLMNotConfiguredError as e:
        raise HTTPException(status_code=400, detail=e.message) from e
    except LLMError as e:
        logger.exception("Bank ai-fill failed")
        raise HTTPException(status_code=500, detail=f"AI 补全失败：{e.message}") from e
    except Exception as e:  # noqa: BLE001
        logger.exception("Bank ai-fill failed")
        raise HTTPException(status_code=500, detail="AI 补全失败，请稍后重试") from e
    return BankAiFillOut(**result)


@router.get("/{bank_id}/export")
async def export_bank(
    bank_id: str,
    format: str = "json",
    db: AsyncSession = Depends(get_db),
):
    """导出题库：JSON 下载或独立可打印 A4 HTML（含答案与解析）。"""
    fmt = (format or "json").strip().lower()
    if fmt not in ("json", "html"):
        raise HTTPException(status_code=400, detail="仅支持 json 或 html 导出格式")
    bank = await _bank_or_404(db, bank_id)
    questions = (
        await db.scalars(
            select(BankQuestion)
            .where(BankQuestion.bank_id == bank.id)
            .order_by(BankQuestion.seq)
        )
    ).all()
    base_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", bank.name or "bank").strip()[:80] or "bank"
    quoted = quote(f"{base_name}.{fmt}")
    if fmt == "json":
        payload = exports_service.build_bank_export_payload(bank, questions)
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
    html = exports_service.render_bank_export_html(bank, questions)
    headers = {
        "Content-Disposition": (
            f"inline; filename=\"bank.html\"; filename*=UTF-8''{quoted}"
        )
    }
    return Response(
        content=html,
        media_type="text/html; charset=utf-8",
        headers=headers,
    )


@router.get("/default-prompt")
async def get_default_prompt():
    """获取系统默认的错题答疑 AI 提示词。"""
    return {"default_prompt": bank_service.DEFAULT_BANK_AI_PROMPT}


@router.post("/polish-prompt", response_model=BankPromptPolishOut)
async def polish_bank_prompt(
    body: BankPromptPolishIn, db: AsyncSession = Depends(get_db)
):
    """利用大模型对题库自定义提示词进行深度润色优化。"""
    try:
        polished = await bank_service.polish_prompt_with_llm(
            db, body.prompt, body.bank_name
        )
        return BankPromptPolishOut(polished_prompt=polished)
    except LLMNotConfiguredError as e:
        raise HTTPException(status_code=400, detail=e.message) from e
    except LLMError as e:
        logger.exception("Bank prompt polish failed")
        raise HTTPException(status_code=500, detail=f"AI 润色失败：{e.message}") from e
    except Exception as e:  # noqa: BLE001
        logger.exception("Bank prompt polish failed")
        raise HTTPException(status_code=500, detail="AI 润色失败，请稍后重试") from e


@router.post("/questions/{question_id}/ai-explain")
async def ai_explain_question(
    question_id: str,
    body: BankAiExplainIn,
    db: AsyncSession = Depends(get_db),
):
    """刷题错题 AI 流式深度解答（结合题库提示词、考点剖析与避坑指引）。"""
    q = await db.get(BankQuestion, question_id)
    if q is None:
        raise HTTPException(status_code=404, detail="题目不存在")
    bank = await _bank_or_404(db, q.bank_id)
    # 按题库名称判定学科域：盲区注入按学科过滤 + 证据溯源盖章
    bank_scope = discipline_for_text(bank.name)
    profile_text = await format_profile_for_prompt(db, scope=bank_scope)
    messages = bank_service.build_explain_messages(
        bank, q, body.picked, profile_text=profile_text
    )
    adapter = await create_adapter_from_settings(db, scene="chat")
    deltas = await adapter.chat(messages, stream=True)

    accumulated: list[str] = []

    async def gen():
        try:
            async for delta in deltas:
                accumulated.append(delta)
                yield f"data: {json.dumps({'type': 'delta', 'text': delta}, ensure_ascii=False)}\n\n"
        except LLMError as e:
            logger.warning(f"Bank explain LLM error: {e}")
            yield f"data: {json.dumps({'type': 'error', 'detail': e.message}, ensure_ascii=False)}\n\n"
            return
        except Exception:  # noqa: BLE001
            logger.exception("Bank explain stream error")
            yield f"data: {json.dumps({'type': 'error', 'detail': '服务异常，请稍后重试'}, ensure_ascii=False)}\n\n"
            return
        finally:
            # 与全链路其余 9 处 SSE 释放统一防御写法（v0.5.1 体检 P3）：
            # 底层 close 异常若冒出会跳过 ai_explanation 落库与 done 事件
            try:
                await deltas.aclose()
            except Exception:
                logger.debug("bank explain deltas aclose 异常（忽略）", exc_info=True)

        # 流式顺利结束，持久化到 bank_questions.ai_explanation
        full_text = "".join(accumulated).strip()
        if full_text:
            try:
                async with bank_service._bank_lock(q.bank_id):
                    async with async_session_factory() as save_db:
                        saved_q = await save_db.get(BankQuestion, question_id)
                        # 仅当题目内容与选项未发生变更时才回写，防止陈旧解析覆盖更新后的题目
                        if saved_q and saved_q.answer == q.answer and saved_q.options == q.options:
                            saved_q.ai_explanation = full_text
                            saved_q.updated_at = utcnow_iso()
                            await save_db.commit()
            except Exception as se:
                logger.warning(f"Failed to persist question ai_explanation: {se}")

            # 异步提炼错题特征到学习者画像（盖章学科域与证据来源）
            question_context = f"题库：{bank.name}；题目：{q.title}；错误作答：{'、'.join(body.picked)}"
            trigger_profile_evolution(
                context=question_context,
                interaction=f"AI 解析重点：{full_text[:300]}",
                scope=bank_scope,
                source_type=MISCONCEPTION_SOURCE_BANK_QUESTION,
                source_id=question_id,
            )

        yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.patch("/questions/{question_id}", response_model=BankQuestionUpdateOut)
async def update_bank_question(
    question_id: str,
    body: BankQuestionUpdateIn,
    db: AsyncSession = Depends(get_db),
):
    """修改/纠错指定题目（答案、选项、题干、解析），并自动对最新作答记录执行重新判定。"""
    q = await db.get(BankQuestion, question_id)
    if q is None:
        raise HTTPException(status_code=404, detail="题目不存在")

    try:
        updated_q, recalibrated_att = await bank_service.update_question(
            db,
            q,
            title=body.title,
            options=body.options,
            answer=body.answer,
            explanation=body.explanation,
            difficulty=body.difficulty,
            images=validate_question_images(body.images) if body.images is not None else None,
            recalibrate_attempts=body.recalibrate_attempts,
        )
    except (ValueError, BankParseError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    mastered_ids = await bank_service.mastered_question_ids(db, updated_q.bank_id)
    question_out = _wrong_out(updated_q, updated_q.id in mastered_ids)

    recalibrated_result = None
    if recalibrated_att:
        recalibrated_result = BankAttemptResult(
            attempt_id=recalibrated_att.id,
            passed=recalibrated_att.passed,
            is_doubtful=recalibrated_att.is_doubtful,
            user_answer=recalibrated_att.content,
            answer=updated_q.answer,
            correct_answer=bank_service.format_correct_answer(updated_q),
            answer_raw=updated_q.answer_raw,
            explanation=updated_q.explanation,
            ai_explanation=updated_q.ai_explanation or "",
        )

    return BankQuestionUpdateOut(
        ok=True,
        question=question_out,
        recalibrated_result=recalibrated_result,
    )


@router.patch("/{bank_id}")
async def update_bank(
    bank_id: str, body: BankUpdateIn, db: AsyncSession = Depends(get_db)
):
    """更新题库（名称、AI 自定义答疑提示词、所属题库课程、章节顺序、兼容挂靠章节）。

    v0.5.8 体检 P1：补持 _bank_lock——此前全程无锁，与 pull 合并读 bank→写回的
    窗口交错构成真实的丢失更新。
    """
    async with bank_service._bank_lock(bank_id):
        bank = await _bank_or_404(db, bank_id)
        if body.name is not None:
            bank.name = body.name
        if body.ai_prompt is not None:
            bank.ai_prompt = body.ai_prompt
        if body.bank_course_id is not None:
            try:
                new_bc_id = await bank_course_service.normalize_bank_course_id(
                    db, body.bank_course_id
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            old_bc_id = bank.bank_course_id or ""
            bank.bank_course_id = new_bc_id
            if not new_bc_id:
                bank.chapter_order = 0
                if body.sort_order is None and new_bc_id != old_bc_id:
                    bank.sort_order = 0
            elif new_bc_id != old_bc_id:
                if body.chapter_order is None:
                    bank.chapter_order = await bank_course_service.next_chapter_order(
                        db, new_bc_id
                    )
                if body.sort_order is None:
                    bank.sort_order = 0
        if body.chapter_order is not None:
            bank.chapter_order = (
                int(body.chapter_order) if (bank.bank_course_id or "") else 0
            )
        if body.sort_order is not None:
            bank.sort_order = max(0, int(body.sort_order))
        if body.document_id is not None:
            try:
                bank.document_id = await bank_kp_service.normalize_document_id(
                    db, body.document_id
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
        if body.question_count is not None:
            bank.question_count = max(0, int(body.question_count))
        if (
            body.name is not None
            or body.ai_prompt is not None
            or body.bank_course_id is not None
            or body.chapter_order is not None
            or body.sort_order is not None
            or body.document_id is not None
            or body.question_count is not None
        ):
            # issue 20：元数据变更刷新版本号，同步新者胜与云端回传同版本
            bank.updated_at = utcnow_iso()
        await db.commit()
        await db.refresh(bank)
    return await _bank_out_one(db, bank)


@router.delete("/{bank_id}")
async def delete_bank(bank_id: str, db: AsyncSession = Depends(get_db)):
    bank = await _bank_or_404(db, bank_id)
    await bank_service.delete_bank(db, bank)
    return {"ok": True}

