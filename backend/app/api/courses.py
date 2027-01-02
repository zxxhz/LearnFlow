import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from app.core.sse import SSE_HEADERS
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models import (
    Annotation,
    BankCourse,
    Course,
    Document,
    Exercise,
    ExerciseAttempt,
    KnowledgePoint,
    MindMap,
    Quiz,
    RevisitEvent,
    RevisitPlan,
)
from app.models.base import utcnow_iso
from app.schemas.document import DocumentOut
from app.services.bank import _record_tombstones
from app.services.course_writes import (
    add_document_to_course,
    canonical_digest,
    cleanup_course_dir,
    cleanup_doc_dir,
    create_course_with_chapters,
    execute_idempotent_write,
    request_id_from,
)
from app.schemas.common import OutlineItem
from app.schemas.course import (
    ChapterProgress,
    CourseCreate,
    CourseDetailOut,
    CourseGenerateRequest,
    CourseListItem,
    CourseOut,
    CourseSettingsUpdate,
    OutlineUpdate,
)
from app.services.exports import course_html, course_markdown, course_notes_markdown
from app.services.generation import pipeline
from app.services.generation.outline import generate_outline
from app.services.llm import create_adapter_from_settings
from app.services.prompt import render_prompt

router = APIRouter(prefix="/courses", tags=["courses"])


class ManualChapterIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    markdown: str = ""

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("章节标题不能为空")
        return v


class ManualCourseIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    topic: str | None = Field(default=None, max_length=200)
    level: str | None = Field(default=None, max_length=100)
    scope: str | None = None
    chapters: list[ManualChapterIn] = Field(min_length=1, max_length=200)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("课程标题不能为空")
        return v


class AddDocumentIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    markdown: str = ""

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("章节标题不能为空")
        return v


async def _get_course(db: AsyncSession, course_id: str) -> Course:
    course = await db.get(Course, course_id)
    if course is None or course.status == "archived":
        raise HTTPException(status_code=404, detail="课程不存在")
    return course


def _progress_list(docs: list[Document]) -> list[ChapterProgress]:
    return [
        ChapterProgress(
            document_id=d.id,
            chapter_index=d.chapter_index,
            title=d.title,
            status=d.status,
            version=d.version,
            error=d.error,
            source=d.source,
        )
        for d in sorted(docs, key=lambda x: x.chapter_index)
    ]


@router.post("/manual")
async def create_manual_course(
    body: ManualCourseIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """无模型手工建课：提交 title + 有序 chapters，与云端 /courses/manual 契约一致。"""
    request_id = request_id_from(request)
    digest = canonical_digest(
        {
            "title": body.title,
            "topic": body.topic,
            "level": body.level,
            "scope": body.scope,
            "chapters": [
                {"title": c.title, "markdown": c.markdown} for c in body.chapters
            ],
        }
    )

    async def action(session: AsyncSession):
        title = body.title.strip()
        topic = (body.topic or "").strip() or title
        chapters = [(c.title, c.markdown) for c in body.chapters]
        course, docs = await create_course_with_chapters(
            session,
            title=title,
            topic=topic,
            level=body.level,
            scope=body.scope,
            chapters=chapters,
            source="generated",
        )
        detail = CourseDetailOut.model_validate(course)
        detail.documents = [
            ChapterProgress(
                document_id=d.id,
                chapter_index=d.chapter_index,
                title=d.title,
                status=d.status,
                version=d.version,
                error=d.error,
                source=d.source,
            )
            for d in sorted(docs, key=lambda x: x.chapter_index)
        ]
        return (
            detail.model_dump(mode="json"),
            200,
            lambda: cleanup_course_dir(course.id),
        )

    return await execute_idempotent_write(
        db,
        operation="courses.manual.create",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.post("/{course_id}/documents", response_model=DocumentOut)
async def add_course_document(
    course_id: str,
    body: AddDocumentIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """有序增章：追加到末尾章节并重建索引（与云端 /courses/{id}/documents 一致）。"""
    request_id = request_id_from(request)
    digest = canonical_digest(
        {"course_id": course_id, "title": body.title, "markdown": body.markdown}
    )

    async def action(session: AsyncSession):
        course = await _get_course(session, course_id)
        doc = await add_document_to_course(
            session,
            course,
            title=body.title.strip(),
            markdown=body.markdown,
            source="generated",
        )
        payload = DocumentOut.model_validate(doc).model_dump(mode="json")
        return payload, 200, lambda: cleanup_doc_dir(course.id, doc.id)

    return await execute_idempotent_write(
        db,
        operation="documents.add",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.post("")
async def create_course(body: CourseCreate, db: AsyncSession = Depends(get_db)):
    if not body.topic.strip():
        raise HTTPException(status_code=400, detail="请填写学习主题")
    adapter = await create_adapter_from_settings(db)  # 未配置 → LLMError → 400
    title, outline = await generate_outline(db, adapter, body)
    course = Course(
        title=title,
        topic=body.topic,
        level=body.level,
        scope=body.scope,
        chapter_count=body.chapter_count,
        outline=json.dumps([o.model_dump() for o in outline], ensure_ascii=False),
        status="draft",
    )
    db.add(course)
    await db.commit()
    return {
        "course": CourseOut.model_validate(course),
        "outline": [o.model_dump() for o in outline],
    }


@router.put("/{course_id}/outline", response_model=CourseOut)
async def save_outline(
    course_id: str, body: OutlineUpdate, db: AsyncSession = Depends(get_db)
):
    course = await _get_course(db, course_id)
    if not body.outline:
        raise HTTPException(status_code=400, detail="大纲不能为空")
    items = [
        OutlineItem(index=i + 1, title=o.title.strip(), points=[p for p in o.points if p.strip()])
        for i, o in enumerate(body.outline)
    ]
    course.outline = json.dumps([o.model_dump() for o in items], ensure_ascii=False)
    course.updated_at = utcnow_iso()
    await db.commit()
    return CourseOut.model_validate(course)


def _outline_matches(docs: list[Document], outline: list[dict]) -> bool:
    if len(docs) != len(outline):
        return False
    by_idx = {d.chapter_index: d for d in docs}
    for o in outline:
        d = by_idx.get(o.get("index"))
        if d is None or d.title != o.get("title"):
            return False
    return True


def _create_documents(db: AsyncSession, course: Course, outline: list[dict]) -> None:
    for o in outline:
        db.add(
            Document(
                course_id=course.id,
                chapter_index=int(o.get("index", 0)),
                title=o.get("title", ""),
                status="pending",
            )
        )


@router.post("/{course_id}/generate", response_model=CourseOut)
async def generate(
    course_id: str,
    body: CourseGenerateRequest | None = None,
    db: AsyncSession = Depends(get_db),
):
    course = await _get_course(db, course_id)
    if pipeline.is_running(course_id):
        raise HTTPException(status_code=409, detail="该课程的生成任务正在进行中")
    if not course.outline:
        raise HTTPException(status_code=400, detail="请先保存大纲")
    outline = json.loads(course.outline)
    docs = (
        await db.scalars(select(Document).where(Document.course_id == course_id))
    ).all()

    if not docs:
        _create_documents(db, course, outline)
    elif not _outline_matches(docs, outline):
        # 大纲已变更 → 重建模式：清空派生数据（PRD FR-1.2/FR-1.5），同步记墓碑防云端 pull 复活旧章节/批注
        old_doc_ids = [d.id for d in docs]
        old_ann_ids = (
            list(
                (
                    await db.scalars(
                        select(Annotation.id).where(Annotation.document_id.in_(old_doc_ids))
                    )
                ).all()
            )
            if old_doc_ids
            else []
        )
        await _record_tombstones(db, "document", old_doc_ids)
        await _record_tombstones(db, "annotation", old_ann_ids)
        await pipeline.purge_course_data(db, course)
        _create_documents(db, course, outline)
    else:
        # 续传模式：仅重置未完成章
        for d in docs:
            if d.status in ("failed", "generating"):
                d.status = "pending"
                d.error = None

    course.status = "generating"
    course.updated_at = utcnow_iso()
    await db.commit()
    pipeline.start_course_generation(
        course_id, auto_highlight=body.auto_highlight if body else None
    )
    return CourseOut.model_validate(course)


@router.get("", response_model=list[CourseListItem])
async def list_courses(db: AsyncSession = Depends(get_db)):
    courses = (
        await db.scalars(
            select(Course).where(Course.status != "archived").order_by(Course.updated_at.desc())
        )
    ).all()
    # 章节统计与首章定位：SQL 聚合替代全表拉入内存逐课程过滤
    total_rows = (
        await db.execute(
            select(Document.course_id, func.count().label("n")).group_by(Document.course_id)
        )
    ).all()
    totals = {r.course_id: int(r.n) for r in total_rows}
    done_rows = (
        await db.execute(
            select(Document.course_id, Document.id)
            .where(Document.status == "done")
            .order_by(Document.course_id, Document.chapter_index, Document.created_at)
        )
    ).all()
    done_first: dict[str, str] = {}
    done_count: dict[str, int] = {}
    for course_id, doc_id in done_rows:
        done_count[course_id] = done_count.get(course_id, 0) + 1
        done_first.setdefault(course_id, doc_id)
    items = []
    for c in courses:
        item = CourseListItem.model_validate(c)
        item.done_chapters = done_count.get(c.id, 0)
        item.total_chapters = totals.get(c.id, 0)
        item.first_document_id = done_first.get(c.id)
        items.append(item)
    return items


@router.patch("/{course_id}", response_model=CourseOut)
async def update_course(course_id: str, body: CourseSettingsUpdate, db: AsyncSession = Depends(get_db)):
    """课程级覆盖项（PRD FR-5.1：可在课程设置中关闭自动出卡）。"""
    course = await _get_course(db, course_id)
    if body.title is not None:
        course.title = body.title
    merged = json.loads(course.course_settings or "{}")
    if body.auto_create_cards is not None:
        merged["auto_create_cards"] = body.auto_create_cards
    course.course_settings = json.dumps(merged, ensure_ascii=False)
    course.updated_at = utcnow_iso()
    await db.commit()
    return CourseOut.model_validate(course)


@router.get("/{course_id}", response_model=CourseDetailOut)
async def get_course(course_id: str, db: AsyncSession = Depends(get_db)):
    course = await _get_course(db, course_id)
    docs = (
        await db.scalars(
            select(Document).where(Document.course_id == course_id).order_by(Document.chapter_index)
        )
    ).all()
    out = CourseDetailOut.model_validate(course)
    out.documents = _progress_list(list(docs))
    return out


@router.delete("/{course_id}")
async def delete_course(course_id: str, db: AsyncSession = Depends(get_db)):
    course = await _get_course(db, course_id)
    # 防御式兼容 pipeline.cancel 的返回（list / 单 Task / None）：取消后等待任务真正退出，
    # 再清理数据，避免删除后生成任务仍写库/写文件的竞态
    raw = pipeline.cancel(course_id)
    if raw is None:
        tasks = []
    elif isinstance(raw, (list, tuple)):
        tasks = list(raw)
    else:
        tasks = [raw]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    # 删除墓碑（v0.5.8 全量体检 P1-3）：课程/文档/划线三类一并记录，云端据其
    # 真删除——否则 upsert-only 快照在下次 pull 把整门课程原样复活（单机+云端也必现）
    c_doc_ids = [
        d.id
        for d in (
            await db.scalars(select(Document).where(Document.course_id == course_id))
        ).all()
    ]
    c_ann_ids = (
        list(
            (
                await db.scalars(
                    select(Annotation.id).where(Annotation.document_id.in_(c_doc_ids))
                )
            ).all()
        )
        if c_doc_ids
        else []
    )
    c_kp_ids = (
        list(
            (
                await db.scalars(
                    select(KnowledgePoint.id).where(
                        KnowledgePoint.document_id.in_(c_doc_ids)
                    )
                )
            ).all()
        )
        if c_doc_ids
        else []
    )
    c_ex_ids = (
        list(
            (
                await db.scalars(
                    select(Exercise.id).where(
                        (Exercise.document_id.in_(c_doc_ids))
                        | (Exercise.knowledge_point_id.in_(c_kp_ids) if c_kp_ids else False)
                    )
                )
            ).all()
        )
        if c_doc_ids
        else []
    )
    c_att_ids = (
        list(
            (
                await db.scalars(
                    select(ExerciseAttempt.id).where(
                        ExerciseAttempt.exercise_id.in_(c_ex_ids)
                    )
                )
            ).all()
        )
        if c_ex_ids
        else []
    )
    c_plan_ids = (
        list(
            (
                await db.scalars(
                    select(RevisitPlan.id).where(RevisitPlan.exercise_id.in_(c_ex_ids))
                )
            ).all()
        )
        if c_ex_ids
        else []
    )
    c_event_ids = (
        list(
            (
                await db.scalars(
                    select(RevisitEvent.id).where(RevisitEvent.exercise_id.in_(c_ex_ids))
                )
            ).all()
        )
        if c_ex_ids
        else []
    )
    c_quiz_ids = (
        list(
            (
                await db.scalars(
                    select(Quiz.id).where(Quiz.document_id.in_(c_doc_ids))
                )
            ).all()
        )
        if c_doc_ids
        else []
    )
    await _record_tombstones(db, "course", [course_id])
    await _record_tombstones(db, "document", c_doc_ids)
    await _record_tombstones(db, "annotation", c_ann_ids)
    await _record_tombstones(db, "knowledge_point", c_kp_ids)
    await _record_tombstones(db, "exercise", c_ex_ids)
    await _record_tombstones(db, "exercise_attempt", c_att_ids)
    await _record_tombstones(db, "revisit_plan", c_plan_ids)
    await _record_tombstones(db, "revisit_event", c_event_ids)
    await _record_tombstones(db, "quiz", c_quiz_ids)
    await pipeline.purge_course_data(db, course)
    # 课程删除后解除导图的课程关联（避免列表页残留「🎓 来自课程」的悬空标记）
    await db.execute(
        update(MindMap)
        .where(MindMap.course_id == course_id)
        .values(source="manual", course_id=None)
    )
    # 课程删除后解除题库课程的学习课程关联（刷新 updated_at 供同步新者胜传播）
    await db.execute(
        update(BankCourse)
        .where(BankCourse.linked_course_id == course_id)
        .values(linked_course_id="", updated_at=utcnow_iso())
    )
    await db.delete(course)
    await db.commit()
    return {"ok": True}


def _cd(name: str) -> str:
    """Content-Disposition：中文文件名走 RFC 5987 filename*，ASCII 回退名兜底。"""
    from urllib.parse import quote

    return f"attachment; filename=\"course-export\"; filename*=UTF-8''{quote(name)}"


@router.get("/{course_id}/export.md", response_class=Response)
async def export_md(course_id: str, db: AsyncSession = Depends(get_db)):
    course = await _get_course(db, course_id)
    md = await course_markdown(db, course)
    safe = "".join(ch for ch in course.title if ch.isalnum() or ch in "-_ ") or "course"
    return Response(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": _cd(f"{safe}.md")},
    )


@router.get("/{course_id}/export.html", response_class=Response)
async def export_html(course_id: str, db: AsyncSession = Depends(get_db)):
    course = await _get_course(db, course_id)
    page = await course_html(db, course)
    safe = "".join(ch for ch in course.title if ch.isalnum() or ch in "-_ ") or "course"
    return Response(
        content=page,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": _cd(f"{safe}.html")},
    )


@router.get("/{course_id}/export-notes.md", response_class=Response)
async def export_notes_md(course_id: str, db: AsyncSession = Depends(get_db)):
    """整课学习笔记与批注汇编导出（Markdown）。"""
    course = await _get_course(db, course_id)
    notes_md = await course_notes_markdown(db, course)
    safe = "".join(ch for ch in course.title if ch.isalnum() or ch in "-_ ") or "course"
    return Response(
        content=notes_md.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": _cd(f"{safe}_学习笔记.md")},
    )


class AskCourseIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)


@router.post("/{course_id}/ask")
async def ask_course(course_id: str, body: AskCourseIn, db: AsyncSession = Depends(get_db)):
    """全课程问答：章节摘要 + FTS 命中原文拼接上下文，SSE 流式回答（不落对话记录）。"""
    course = await _get_course(db, course_id)
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")

    from app.services.search import search as fts_search

    hits = await fts_search(db, question, limit=12, course_id=course_id)
    docs = (
        await db.scalars(
            select(Document)
            .where(Document.course_id == course_id, Document.status == "done")
            .order_by(Document.chapter_index)
        )
    ).all()
    context_parts = [f"第 {d.chapter_index} 章 {d.title}：{(d.summary or '').strip()}" for d in docs]
    if hits:
        context_parts.append("\n\n与问题最相关的原文片段：\n" + "\n\n".join(
            f"【{h['document_title']}｜{h['heading']}】{h['snippet']}" for h in hits[:6]
        ))
    context_str = "\n".join(context_parts)
    system = render_prompt(
        "course_ask",
        COURSE_TITLE=course.title,
        COURSE_TOPIC=course.topic,
        CONTEXT=context_str,
    )
    adapter = await create_adapter_from_settings(db, scene="chat")
    deltas = await adapter.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": question}],
        stream=True,
    )

    async def gen():
        try:
            async for delta in deltas:
                yield f"data: {json.dumps({'type': 'delta', 'text': delta}, ensure_ascii=False)}\n\n"
        except Exception as e:  # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("全课问答流式输出异常: %s", e)
            from app.services.llm.errors import LLMError

            detail = e.message if isinstance(e, LLMError) else "服务异常，请重试。"
            yield f"data: {json.dumps({'type': 'error', 'detail': detail}, ensure_ascii=False)}\n\n"
            return
        finally:
            try:
                await deltas.aclose()
            except Exception:
                pass
        yield "data: {\"type\": \"done\"}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.get("/{course_id}/progress")
async def progress(course_id: str, db: AsyncSession = Depends(get_db)):
    await _get_course(db, course_id)

    import asyncio
    import json as _json

    from fastapi.responses import StreamingResponse

    from app.core.db import async_session_factory

    queue = pipeline.subscribe(course_id)

    async def gen():
        try:
            async with async_session_factory() as s:
                docs = (
                    await s.scalars(
                        select(Document)
                        .where(Document.course_id == course_id)
                        .order_by(Document.chapter_index)
                    )
                ).all()
            snapshot = {
                "type": "snapshot",
                "documents": [p.model_dump() for p in _progress_list(list(docs))],
            }
            yield f"data: {_json.dumps(snapshot, ensure_ascii=False)}\n\n"
            # 订阅时生成已结束：快照即终态，直接结束流，避免客户端永远挂在 ping 循环上
            if not pipeline.is_running(course_id):
                yield f"data: {_json.dumps({'type': 'course_done'}, ensure_ascii=False)}\n\n"
                return
            while True:
                try:
                    evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {_json.dumps(evt, ensure_ascii=False)}\n\n"
                    if evt.get("type") in ("course_done", "error"):
                        break
                except asyncio.TimeoutError:
                    # 等待期间任务可能已结束（结束事件发布在订阅前），超时后复查一次
                    if not pipeline.is_running(course_id):
                        yield f"data: {_json.dumps({'type': 'course_done'}, ensure_ascii=False)}\n\n"
                        return
                    yield ": ping\n\n"
        finally:
            pipeline.unsubscribe(course_id, queue)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)
