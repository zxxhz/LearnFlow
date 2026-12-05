"""自有 Markdown 导入 API（PRD 实现备注 12）。

POST /api/courses/import/analyze  上传 md → 章节切分预览（+LLM 修饰课程标题）
POST /api/courses/import          按确认的切片创建课程（原文归档 + 知识点提取 + 自动出卡）
POST /api/courses/import/photo-transcribe  拍照/上传图片 → 视觉 LLM 转写为 Markdown 学习材料
POST /api/courses/import/pdf-transcribe    轻量 PDF → Markdown（文本层直取；扫描版走视觉转写）
"""
import asyncio
import json
import shutil
import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_db
from app.models import Course, Document, KnowledgePoint, Section
from app.models.base import new_id, utcnow_iso
from app.schemas.common import OutlineItem
from app.schemas.course import CourseOut
from app.services.docparser import parse_blocks
from app.services.generation.indexing import rebuild_sections
from app.services.generation.knowledge import ChapterMeta
from app.services.images import build_vision_messages, compress_to_data_urls
from app.services.imports import (
    MAX_FILES,
    MAX_FILE_BYTES,
    MD_EXTENSIONS,
    decode_text,
    detect_chapters,
    safe_filename,
    slice_text,
)
from app.services.pdf_extract import (
    MAX_OCR_PAGES,
    extract_pdf_text,
    pdf_needs_ocr,
    rasterize_pdf_to_data_urls,
)
from app.services.llm import (
    OpenAICompatAdapter,
    create_adapter_from_settings,
)
from app.services.prompt import render_prompt
from app.services.prefs import get_preferences

logger = logging.getLogger(__name__)
router = APIRouter(tags=["imports"])

# 拍照转写的图片数量上限：书籍页面级转写 8 张足够覆盖一个完整章节
MAX_PHOTO_IMAGES = 8


class ImportChapterSpec(BaseModel):
    file_index: int
    title: str
    start_line: int
    end_line: int

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("章节标题为空")
        return v

    @field_validator("file_index", "start_line", "end_line")
    @classmethod
    def _bounds(cls, v: int, info) -> int:
        # Python 切片对负数会静默取到文件尾部（负索引=倒数），必须显式拒绝
        if v < 0:
            raise ValueError(f"{info.field_name} 不能为负数")
        return v

    @field_validator("end_line")
    @classmethod
    def _order(cls, v: int, info) -> int:
        start = info.data.get("start_line")
        if start is not None and v <= start:
            raise ValueError("end_line 必须大于 start_line")
        return v


class ImportSpec(BaseModel):
    title: str
    chapters: list[ImportChapterSpec]

    @field_validator("chapters")
    @classmethod
    def _non_empty(cls, v: list[ImportChapterSpec]) -> list[ImportChapterSpec]:
        if not v:
            raise ValueError("至少需要一个章节")
        return v


class ImportTitleLLM(BaseModel):
    title: str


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


async def _llm_title(db: AsyncSession, chapter_titles: list[str]) -> str | None:
    """LLM 修饰课程标题；未配置/失败返回 None（降级为文件名）。

    导入本身不依赖 LLM，这里捕获一切异常：LLM 层任何故障都不允许让导入 500。
    """
    try:
        adapter: OpenAICompatAdapter = await create_adapter_from_settings(db, scene="generation")
        listing = "\n".join(f"- {t}" for t in chapter_titles[:40])
        result = await adapter.chat_json(
            [{"role": "user", "content": render_prompt("import_title", CHAPTERS=listing)}],
            ImportTitleLLM,
        )
        return result.title.strip() or None
    except Exception as e:
        logger.warning("import title suggestion skipped: %r", e)
        return None


async def _extract_kp(
    adapter: OpenAICompatAdapter, content: str
) -> ChapterMeta | None:
    try:
        return await adapter.chat_json(
            [
                {
                    "role": "user",
                    "content": render_prompt("import_extract", CONTENT=content[:24_000]),
                }
            ],
            ChapterMeta,
        )
    except Exception as e:
        logger.warning("import kp extraction skipped: %r", e)
        return None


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
        adapter = await create_adapter_from_settings(db, scene="generation")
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
    """拍照/上传书籍页面图片 → 视觉 LLM 转写为 Markdown 学习材料（解释扩充 + 例题补解答）。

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
async def import_analyze(
    files: list[UploadFile] = File(...), db: AsyncSession = Depends(get_db)
):
    texts, names = await _read_uploads(files)

    chapters: list[dict] = []
    for i, md in enumerate(texts):
        chapters.extend(detect_chapters(md, file_index=i, filename=names[i]))
    if not chapters:
        raise HTTPException(status_code=400, detail="未能从文件中识别出任何内容")

    llm_available = True
    llm_title = None
    try:
        await create_adapter_from_settings(db)
    except Exception:  # 未配置或读取配置失败 → 视为不可用，机械切章不受影响
        llm_available = False
    if llm_available:
        llm_title = await _llm_title(db, [c["title"] for c in chapters])

    fallback_title = (
        names[0].rsplit(".", 1)[0] if len(names) == 1 else f"导入课程（{len(names)} 个文件）"
    )
    return {
        "title": llm_title or fallback_title,
        "title_from_llm": llm_title is not None,
        "llm_available": llm_available,
        "files": [{"name": n} for n in names],
        "chapters": chapters,
    }


@router.post("/courses/import", response_model=CourseOut)
async def import_confirm(
    files: list[UploadFile] = File(...),
    spec: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    texts, names = await _read_uploads(files)
    try:
        spec_obj = ImportSpec.model_validate_json(spec)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"导入参数无效：{e}")

    adapter: OpenAICompatAdapter | None = None
    try:
        adapter = await create_adapter_from_settings(db, scene="generation")
    except Exception:  # 未配置 LLM：跳过知识点提取，导入本身仍可用
        adapter = None

    # 显式预生成 id：课程行延后到 Phase 2 才挂起/落库，目录先用 id 建好
    course = Course(
        id=new_id(),
        title=spec_obj.title.strip() or "导入课程",
        topic=f"导入自：{'、'.join(names)}",
        outline="[]",
        status="ready",
    )

    # 原件归档（用户磁盘上的源文件只读不写）
    originals_dir = settings.courses_dir / course.id / "originals"
    originals_dir.mkdir(parents=True, exist_ok=True)

    outline_items: list[OutlineItem] = []
    kp_extracted = 0
    try:
        # Phase 1：先完成全部章节的 LLM 知识点提取（纯只读，不持写锁）——
        # 写事务横跨逐章 LLM 调用（最多 20 章 × 数十秒）会占死 SQLite 单写者，
        # 期间心跳/作答等全部 database is locked
        chapter_prepared: list[tuple[int, object, str, object]] = []
        for j, ch in enumerate(spec_obj.chapters):
            if ch.file_index < 0 or ch.file_index >= len(texts):
                raise HTTPException(status_code=400, detail="章节引用的文件不存在")
            content = slice_text(texts[ch.file_index], ch.start_line, ch.end_line)
            if not content.strip():
                raise HTTPException(status_code=400, detail=f"章节「{ch.title}」内容为空")
            meta = await _extract_kp(adapter, content) if adapter is not None else None
            chapter_prepared.append((j, ch, content, meta))

        # Phase 1 结束后才挂起课程写入：避免提前持 SQLite 写锁横跨整个 LLM 循环
        db.add(course)

        # Phase 2：无 LLM 的短写事务集中落库
        for j, ch, content, meta in chapter_prepared:
            doc = Document(
                course_id=course.id,
                chapter_index=j + 1,
                title=ch.title,
                version=1,
                status="done",
                source="imported",
            )
            db.add(doc)
            await db.flush()

            doc_dir = settings.courses_dir / course.id / doc.id
            doc_dir.mkdir(parents=True, exist_ok=True)
            current = doc_dir / "current.md"
            current.write_text(content, encoding="utf-8")
            doc.file_path = current.relative_to(settings.data_dir).as_posix()

            await rebuild_sections(db, doc, content, 1)

            # 大纲要点：章内"下一级"标题（analyze 预览按切分层下一级取要点，此处保持同口径；
            # H1 切分取 H2，H2 切分（无 H1 的笔记）取 H3——硬编码 level==2 会漏掉后者）
            blocks = parse_blocks(content)
            heading_levels = [
                len(b.raw) - len(b.raw.lstrip("#"))
                for b in blocks
                if b.block_type == "heading"
            ]
            chapter_level = heading_levels[0] if heading_levels else 1
            points = [
                b.text
                for b in blocks
                if b.block_type == "heading"
                and (len(b.raw) - len(b.raw.lstrip("#"))) == chapter_level + 1
            ][:8]
            outline_items.append(OutlineItem(index=j + 1, title=ch.title, points=points))

            # 知识点落库（提取已在 Phase 1 完成）
            if meta:
                doc.summary = meta.summary
                # 内容变更刷新新者胜时间戳（v0.5.8 全量体检 P1-5 同口径）
                doc.updated_at = utcnow_iso()
                kp_extracted += len(meta.knowledge_points)
                rows = (
                    await db.scalars(
                        select(Section).where(Section.document_id == doc.id)
                    )
                ).all()
                section_by_heading: dict[str, str] = {}
                for row in rows:
                    hp = json.loads(row.heading_path)
                    if hp:
                        section_by_heading.setdefault(hp[-1], row.id)
                for item in meta.knowledge_points:
                    sec_ids = (
                        [section_by_heading[item.heading]]
                        if item.heading and item.heading in section_by_heading
                        else []
                    )
                    kp = KnowledgePoint(
                        document_id=doc.id,
                        title=item.title,
                        summary=item.summary,
                        section_ids=json.dumps(sec_ids, ensure_ascii=False),
                    )
                    db.add(kp)
                    await db.flush()

        course.outline = json.dumps([o.model_dump() for o in outline_items], ensure_ascii=False)
        course.updated_at = utcnow_iso()

        for i, name in enumerate(names):
            (originals_dir / f"{i:02d}_{name}").write_text(texts[i], encoding="utf-8")

        await db.commit()
    except Exception:
        # 中途失败：DB 回滚，但已写入的 courses/{cid}/ 目录会变成无主孤儿——一并清掉
        await db.rollback()
        shutil.rmtree(settings.courses_dir / course.id, ignore_errors=True)
        raise

    logger.info(
        "imported course %s: %d chapters, %d knowledge points",
        course.id,
        len(outline_items),
        kp_extracted,
    )
    return CourseOut.model_validate(course)
