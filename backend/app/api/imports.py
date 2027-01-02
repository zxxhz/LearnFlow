"""自有 Markdown 导入 API（PRD 实现备注 12）。

POST /api/courses/import/analyze  上传 md → 共享切章预览，返回 import_id（租户/本地临时区）
POST /api/courses/import          确认 JSON {import_id, spec}，无二次上传；重复确认幂等
POST /api/courses/import/photo-transcribe  拍照/上传图片 → 视觉 LLM 转写为 Markdown 学习材料
POST /api/courses/import/pdf-transcribe    轻量 PDF → Markdown（文本层直取；扫描版走视觉转写）

Markdown 导入预览/确认不再依赖模型，切章与切片复用 learnflow_core.imports。
"""
import asyncio
import json
import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models import CourseImportRecord
from app.models.base import utcnow_iso
from app.schemas.course import CourseOut
from app.services.course_writes import (
    canonical_digest,
    cleanup_course_dir,
    create_course_with_chapters,
    execute_idempotent_write,
    request_id_from,
)
from app.services.images import build_vision_messages, compress_to_data_urls
from app.services.import_preview import (
    ImportPreviewExpired,
    ImportPreviewInvalid,
    ImportPreviewNotFound,
    cleanup_expired_imports,
    cleanup_preview,
    load_import_preview,
    store_import_preview,
)
from app.services.imports import (
    MAX_FILES,
    MAX_FILE_BYTES,
    MD_EXTENSIONS,
    decode_text,
    parse_import_spec,
    safe_filename,
    slice_import_chapters,
)
from app.services.llm import (
    OpenAICompatAdapter,
    create_adapter_from_settings,
)
from app.services.pdf_extract import (
    MAX_OCR_PAGES,
    extract_pdf_text,
    pdf_needs_ocr,
    rasterize_pdf_to_data_urls,
)
from app.services.prompt import render_prompt

logger = logging.getLogger(__name__)
router = APIRouter(tags=["imports"])

# 拍照转写的图片数量上限：书籍页面级转写 8 张足够覆盖一个完整章节
MAX_PHOTO_IMAGES = 8


async def _read_upload_bytes(
    f: UploadFile, name: str, max_bytes: int = MAX_FILE_BYTES, label: str = "文件"
) -> bytes:
    """读前先查 multipart size 快速拒绝；未知 size 时分块读取并在越限瞬间中止。"""
    if f.size is not None and f.size > max_bytes:
        raise HTTPException(status_code=400, detail=f"{label}过大（上限 5MB）：{name}")
    chunks: list[bytes] = []
    total = 0
    while chunk := await f.read(256 * 1024):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=400, detail=f"{label}过大（上限 5MB）：{name}")
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_uploads(files: list[UploadFile]) -> tuple[list[str], list[str]]:
    """返回 (texts, safe_names)。校验数量/大小/扩展名。"""
    if not files:
        raise HTTPException(status_code=400, detail="请选择至少一个 Markdown 文件")
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"一次最多导入 {MAX_FILES} 个文件")
    texts: list[str] = []
    names: list[str] = []
    for f in files:
        name = safe_filename(f.filename or "document.md")
        if not name.lower().endswith(MD_EXTENSIONS):
            raise HTTPException(
                status_code=400, detail=f"仅支持 Markdown 文件（.md 等），收到：{name}"
            )
        data = await _read_upload_bytes(f, name, MAX_FILE_BYTES, label="文件")
        texts.append(decode_text(data))
        names.append(name)
    return texts, names


# 拍照解码全局并发闸（v0.5.2 体检 P3）：单请求 8 张×60MP 的解码瞬态内存可观，
# LAN 多端同时导入再叠多层就是 GB 级；限 2 路并发放大上限
_PHOTO_DECODE_SEM = asyncio.Semaphore(2)


async def _run_photo_decode(fn, *args):
    async with _PHOTO_DECODE_SEM:
        return await asyncio.to_thread(fn, *args)


async def _vision_transcribe_markdown(
    db: AsyncSession, data_urls: list[str], hint: str, source_label: str
) -> str:
    """把一组页面图片经视觉 LLM 转写为 Markdown 学习材料（拍照导入与 PDF 扫描版共用）。"""
    try:
        adapter = await create_adapter_from_settings(db, scene="vision", fallback_scene="generation")
    except Exception as e:  # noqa: BLE001
        logger.info("vision transcribe adapter unavailable: %r", e)
        raise HTTPException(
            status_code=400,
            detail="尚未配置 LLM 服务，请先到「设置」页填写 base_url、API Key 和模型名",
        ) from e

    system_prompt = render_prompt("import_transcribe", HINT=(hint or "").strip()[:2_000] or "（未填写）")
    instruction = (
        f"请将以下 {len(data_urls)} 张{source_label}转写为 Markdown 学习材料，"
        "按系统规则处理（忠实转写 + 概念通俗解释扩充 + 例题补全解题过程）。"
    )
    messages = build_vision_messages(system_prompt, instruction, data_urls)
    try:
        # 流式聚合：防止长转写在静默生成期触发 httpx 180s read-timeout 挂断
        chunks: list[str] = []
        deltas = await adapter.chat(messages, stream=True)
        try:
            async for chunk in deltas:
                if chunk:
                    chunks.append(chunk)
        finally:
            try:
                await deltas.aclose()
            except Exception:
                pass
        content = "".join(chunks)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("vision transcribe failed")
        # 常见根因：当前模型不支持 image content part（纯文本模型）
        raise HTTPException(
            status_code=502,
            detail=f"图片转写失败：{e}。若反复出现，请确认「设置」页配置的模型支持视觉（多模态）",
        ) from e

    content = (content or "").strip()
    if not content:
        raise HTTPException(status_code=502, detail="AI 未能从图片中转写出内容，请尝试更清晰的页面图片")
    return content


@router.post("/courses/import/photo-transcribe")
async def import_photo_transcribe(
    images: list[UploadFile] = File(...),
    hint: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    """拍照/上传书籍页面图片 → 视觉 LLM 转写为 Markdown 学习材料。

    返回 {content}；前端将其合成 File 复用现有 analyze/confirm 建课链路。
    """
    # Pillow 解码/缩放是秒级 CPU 活：放线程池跑，避免冻结事件循环（SSE/心跳全停）
    data_urls = await _run_photo_decode(compress_to_data_urls, images, MAX_PHOTO_IMAGES)
    content = await _vision_transcribe_markdown(db, data_urls, (hint or "").strip()[:2_000], "书籍页面照片")
    return {"content": content}


@router.post("/courses/import/pdf-transcribe")
async def import_pdf_transcribe(
    files: list[UploadFile] = File(...),
    hint: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    """轻量 PDF → Markdown 学习材料：有文本层直接抽取（零 LLM 零消耗），扫描版走视觉转写。

    返回 {content}；前端将其合成虚拟 .md 文件复用现有 analyze/confirm 建课链路。
    """
    if not files:
        raise HTTPException(status_code=400, detail="请选择至少一个 PDF 文件")
    if len(files) > 3:
        raise HTTPException(status_code=400, detail="一次最多导入 3 个 PDF 文件")
    hint = (hint or "").strip()[:2_000]

    md_parts: list[str] = []
    for idx, f in enumerate(files):
        name = safe_filename(f.filename or f"document_{idx + 1}.pdf")
        if not name.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"仅支持 PDF 文件，收到：{name}")
        data = await _read_upload_bytes(f, name, MAX_FILE_BYTES, label="PDF")
        if not data:
            raise HTTPException(status_code=400, detail=f"PDF 文件为空：{name}")

        # pdfium 解析是 CPU 活：放线程池，避免大文档冻结事件循环
        try:
            text, page_count = await asyncio.to_thread(extract_pdf_text, data)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("pdf text extract failed: %s (%r)", name, e)
            raise HTTPException(
                status_code=400, detail=f"PDF 无法解析（{name}）：文件可能已损坏或加密"
            ) from e

        if not pdf_needs_ocr(text, page_count):
            # 文本层 route：直接可用，零 LLM 零消耗
            md_parts.append(text.strip())
            continue

        # 扫描版/图片型：栅格化成页图走视觉转写（需要已配置 LLM）
        try:
            data_urls = await asyncio.to_thread(rasterize_pdf_to_data_urls, data, MAX_OCR_PAGES)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("pdf rasterize failed: %s (%r)", name, e)
            raise HTTPException(status_code=400, detail=f"扫描版 PDF 页面渲染失败（{name}）") from e
        md_parts.append(await _vision_transcribe_markdown(db, data_urls, hint, f"扫描版 PDF（{name}）页面"))

    content = "\n\n".join(p for p in md_parts if p).strip()
    if not content:
        raise HTTPException(status_code=400, detail="未能从 PDF 中提取到任何内容")
    return {"content": content}


@router.post("/courses/import/analyze")
async def import_analyze(files: list[UploadFile] = File(...)):
    """上传 Markdown 生成短期预览（只写 data/imports/<import_id>/，不写学习库）。"""
    texts, names = await _read_uploads(files)
    cleanup_expired_imports()
    try:
        return store_import_preview(names, texts)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


class ImportConfirmIn(BaseModel):
    import_id: str = Field(min_length=1, max_length=128)
    spec: dict | str


@router.post("/courses/import", response_model=CourseOut)
async def import_confirm(
    body: ImportConfirmIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """确认导入：JSON {import_id, spec}，无需再次上传文件；同一 import_id 幂等。"""
    request_id = request_id_from(request)
    import_id = body.import_id
    try:
        spec = parse_import_spec(body.spec)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    spec_dict = spec.as_dict()
    spec_digest = canonical_digest(spec_dict)

    input_digest = canonical_digest({"import_id": import_id, "spec": spec_dict})

    async def action(session: AsyncSession):
        existing = await session.get(CourseImportRecord, import_id)
        if existing is not None:
            if existing.spec_digest != spec_digest:
                raise HTTPException(status_code=409, detail="该导入已确认且参数不同")
            if not existing.response_json:
                raise HTTPException(status_code=409, detail="该导入正在确认中，请稍后重试")
            return json.loads(existing.response_json), 200, None, None

        try:
            meta, texts = load_import_preview(import_id)
        except ImportPreviewNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ImportPreviewExpired as e:
            raise HTTPException(status_code=410, detail=str(e)) from e
        except ImportPreviewInvalid as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        try:
            chapters = slice_import_chapters(texts, spec)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        record = CourseImportRecord(
            import_id=import_id,
            spec_digest=spec_digest,
            course_id="",
            response_json="",
            created_at=utcnow_iso(),
        )
        session.add(record)
        await session.flush()
        file_entries = meta.get("files") or []
        names = [str(f.get("name") or "document.md") for f in file_entries]
        topic = f"导入自：{'、'.join(names)}"
        course, _docs = await create_course_with_chapters(
            session,
            title=spec.title,
            topic=topic,
            chapters=chapters,
            source="imported",
            originals=list(zip(names, texts)),
        )
        payload = CourseOut.model_validate(course).model_dump(mode="json")
        record.course_id = course.id
        record.response_json = json.dumps(payload, ensure_ascii=False)
        await session.flush()
        return payload, 200, lambda: cleanup_course_dir(course.id), None

    response = await execute_idempotent_write(
        db,
        operation="courses.import.confirm",
        request_id=request_id,
        input_digest=input_digest,
        action=action,
    )
    cleanup_preview(import_id)
    return response
