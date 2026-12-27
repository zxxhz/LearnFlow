"""逐章生成流水线（PRD §10.3）：任务注册表 + 进度事件总线 + 断点续生成。"""
import asyncio
import json
import logging
import os
import re
import shutil

from sqlalchemy import delete, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import async_session_factory
from app.models import (
    Annotation,
    CodeExecution,
    Conversation,
    Course,
    Document,
    KnowledgePoint,
    Message,
    QuestionBank,
    Section,
)
from app.models.base import utcnow_iso
from app.services.generation.indexing import rebuild_sections
from app.services.generation.knowledge import parse_chapter_output
from app.services.generation.highlight import create_auto_highlights
from app.services.document_guard import ImportedDocumentError, ensure_document_mutable
from app.services.exercise import delete_kp_exercises, purge_document_exercises
from app.services.llm import create_adapter_from_settings
from app.services.llm.errors import LLMError
from app.services.profile import discipline_for_course, format_profile_for_prompt
from app.services.prompt import render_prompt
from app.services.prefs import get_preferences

logger = logging.getLogger(__name__)

# 课程级任务注册表：course_id -> Task（含单章重生成任务，同用课程 id 键）
_tasks: dict[str, asyncio.Task] = {}
# 课程级生成选项缓存：course_id -> dict(auto_highlight=...)
_course_options: dict[str, dict] = {}
# 进度事件总线：course_id -> 订阅队列集合（SSE 推送）
_subscribers: dict[str, set[asyncio.Queue]] = {}


def publish(course_id: str, evt: dict) -> None:
    for q in _subscribers.get(course_id, set()):
        q.put_nowait(evt)


def subscribe(course_id: str) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue()
    _subscribers.setdefault(course_id, set()).add(q)
    return q


def unsubscribe(course_id: str, q: asyncio.Queue) -> None:
    _subscribers.get(course_id, set()).discard(q)


def is_running(course_id: str) -> bool:
    t = _tasks.get(course_id)
    return t is not None and not t.done()


def any_running() -> bool:
    """是否存在任何进行中的生成任务（备份一致性检查等用途）。"""
    return any(t is not None and not t.done() for t in _tasks.values())


def cancel(course_id: str) -> list[asyncio.Task]:
    """取消课程生成任务；返回仍需等待的任务（调用方 gather 后再清理数据，避免 purge 与在途写入竞态）。"""
    t = _tasks.pop(course_id, None)
    _course_options.pop(course_id, None)
    if t and not t.done():
        t.cancel()
        return [t]
    return []


async def run_chapter(
    db: AsyncSession,
    course: Course,
    doc: Document,
    instruction: str | None = None,
    auto_highlight: bool | None = None,
) -> None:
    """生成单章：LLM → 落盘 → 重建索引 → 知识点/出卡 → 状态推进。异常向上抛。"""
    ensure_document_mutable(doc, action="regenerate")
    doc.status = "generating"
    doc.error = None
    doc.updated_at = utcnow_iso()
    await db.commit()
    publish(course.id, {"type": "chapter_start", "index": doc.chapter_index, "title": doc.title})

    outline = json.loads(course.outline) if course.outline else []
    item = next((o for o in outline if o.get("index") == doc.chapter_index), None)
    points_text = (
        "\n".join(f"- {p}" for p in item.get("points", [])) if item else "（围绕章标题展开）"
    )
    prev_docs = (
        await db.scalars(
            select(Document)
            .where(
                Document.course_id == course.id,
                Document.chapter_index < doc.chapter_index,
                Document.status == "done",
            )
            .order_by(Document.chapter_index)
        )
    ).all()
    prev_summaries = (
        "\n".join(f"第{d.chapter_index}章 {d.title}：{d.summary or '（无摘要）'}" for d in prev_docs)
        or "（这是第一章）"
    )
    prefs = await get_preferences(db)
    profile_text = await format_profile_for_prompt(db, scope=discipline_for_course(course))
    prompt = render_prompt(
        "chapter_doc",
        INDEX=str(doc.chapter_index),
        COURSE_TITLE=course.title,
        COURSE_TOPIC=course.topic,
        CHAPTER_TITLE=doc.title,
        CHAPTER_POINTS=points_text,
        PREV_SUMMARIES=prev_summaries,
        LEARNER_PROFILE=profile_text,
        LENGTH=str(int(prefs.get("chapter_length", 3000))),
    )
    if instruction:
        prompt += f"\n\n## 本次重新生成的额外要求\n{instruction}\n请在保持上述输出格式的前提下满足该要求。"

    adapter = await create_adapter_from_settings(db, scene="generation")
    raw = await adapter.chat([{"role": "user", "content": prompt}])
    body, meta = parse_chapter_output(raw)
    if not body.strip():
        raise LLMError("模型未返回正文内容")

    # 落盘顺序：先把新正文写到临时文件 → 提交数据库 → 快照旧版本 → 原子替换 current.md。
    # 若先写 current.md 再重建索引，rebuild/commit 失败被 _mark_failed 回滚后会出现
    # "磁盘是新正文、库里 Section 还是旧版"的锚点失配
    doc_dir = settings.courses_dir / course.id / doc.id
    (doc_dir / "versions").mkdir(parents=True, exist_ok=True)
    current = doc_dir / "current.md"
    tmp_current = doc_dir / "current.md.tmp"
    tmp_current.write_text(body, encoding="utf-8")

    new_version = doc.version + 1
    sections = await rebuild_sections(db, doc, body, new_version)
    doc.file_path = current.relative_to(settings.data_dir).as_posix()
    doc.version = new_version
    doc.summary = meta.summary if meta else None
    doc.status = "done"
    doc.updated_at = utcnow_iso()

    # 知识点替换（连带其自动卡）+ heading → section 映射
    old_kps = (
        await db.scalars(select(KnowledgePoint).where(KnowledgePoint.document_id == doc.id))
    ).all()
    old_kp_ids = [k.id for k in old_kps]
    if old_kp_ids:
        # 练习挂在知识点上，随知识点重建一并全量重置（含小测题，属明确重建整个知识点）
        affected_quiz_ids = await delete_kp_exercises(
            db, old_kp_ids, include_quizzes=True
        )
        await db.execute(delete(KnowledgePoint).where(KnowledgePoint.document_id == doc.id))
        # 被连带删空的小测壳行一并清理，避免章节重建后留下无题空壳
        from app.services.quiz import cleanup_empty_quizzes

        await cleanup_empty_quizzes(db, affected_quiz_ids)

    section_by_heading: dict[str, str] = {}
    for s in sections:
        hp = json.loads(s.heading_path)
        if hp:
            section_by_heading.setdefault(hp[-1], s.id)

    def _resolve_heading(heading: str) -> str | None:
        """LLM 填的 heading 与正文小节标题做容错对齐：精确 → 归一化 → 互相包含。"""
        if not heading:
            return None
        if heading in section_by_heading:
            return section_by_heading[heading]

        def norm(t: str) -> str:
            # 去编号前缀（"3.1 " / "一、"），压掉空白与大小写噪声
            t = re.sub(r"^[\d一二三四五六七八九十]+(?:\.\d+)*[.、\s]+", "", t.strip())
            return re.sub(r"\s+", "", t).lower()

        target = norm(heading)
        for title, sid in section_by_heading.items():
            if norm(title) == target:
                return sid
        # 模型常丢编号或丢冒号后的说明后缀：互相包含即命中；取最短命中防误配
        candidates = [
            (len(title), sid)
            for title, sid in section_by_heading.items()
            if target and (target in norm(title) or norm(title) in target)
        ]
        return min(candidates)[1] if candidates else None

    if meta:
        for item in meta.knowledge_points:
            resolved = _resolve_heading(item.heading)
            sec_ids = [resolved] if resolved else []
            kp = KnowledgePoint(
                document_id=doc.id,
                title=item.title,
                summary=item.summary,
                section_ids=json.dumps(sec_ids, ensure_ascii=False),
            )
            db.add(kp)
            await db.flush()

    if auto_highlight is None:
        should_highlight = bool(prefs.get("auto_highlight", False))
    else:
        should_highlight = bool(auto_highlight)

    # 自动划重点：模型元数据优先 + 核心语句提炼兜底，锚定至对应 Section（可由入参或设置关闭）
    await create_auto_highlights(
        db,
        doc=doc,
        sections=sections,
        raw_markdown=body,
        meta_highlights=meta.highlights if meta else None,
        knowledge_points=meta.knowledge_points if meta else None,
        enabled=should_highlight,
    )
    await db.commit()

    # 提交成功后才动 current.md：快照旧版本 → 原子替换，失败窗口只在毫秒级。
    # 此时数据库已提交，文件操作失败绝不能走 _mark_failed 把已成功的章节打成 failed——
    # 降级为错误日志（current.md 未替换，下次 regenerate 会自愈）
    try:
        if current.exists() and new_version >= 2:
            shutil.copy2(current, doc_dir / "versions" / f"v{new_version - 1}.md")
        # Windows 杀软/索引器可能短暂锁住目标文件，os.replace 重试（退避 0.2/0.5/1s）
        last_exc: Exception | None = None
        for delay in (0.0, 0.2, 0.5, 1.0):
            if delay:
                await asyncio.sleep(delay)
            try:
                os.replace(tmp_current, current)
                last_exc = None
                break
            except OSError as e:
                last_exc = e
        if last_exc is not None:
            raise last_exc
    except Exception as e:  # noqa: BLE001
        logger.error(
            "chapter %s: current.md 替换失败（数据库已提交，章节保持 done）：%r", doc.id, e
        )

    publish(
        course.id,
        {"type": "chapter_done", "index": doc.chapter_index, "title": doc.title, "document_id": doc.id},
    )


async def _mark_failed(db: AsyncSession, document_id: str, exc: Exception) -> str:
    """回滚主会话半套写入，用独立短会话按 ID 记录章节失败，返回原始错误信息。

    回滚后主会话中的 ORM 对象全部过期，访问 doc.id / doc.chapter_index 可能触发
    隐式异步查询而抛 MissingGreenlet；因此调用方须在回滚前保存标量 ID 并传入。
    """
    try:
        await db.rollback()
    except Exception:  # noqa: BLE001
        logger.exception("chapter %s: 回滚失败会话异常", document_id)
    error = getattr(exc, "message", None) or str(exc)
    try:
        async with async_session_factory() as failed_db:
            fresh = await failed_db.get(Document, document_id)
            if fresh is None:
                return error
            fresh.status = "failed"
            fresh.error = error
            fresh.updated_at = utcnow_iso()
            await failed_db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("chapter %s: 标记失败状态失败", document_id)
    return error


async def run_course(course_id: str) -> None:
    """顺序生成课程所有未完成章节（断点续生成：跳过 done）。"""
    options = _course_options.get(course_id, {})
    auto_highlight = options.get("auto_highlight")
    try:
        async with async_session_factory() as db:
            course = await db.get(Course, course_id)
            if course is None:
                return
            docs = (
                await db.scalars(
                    select(Document)
                    .where(Document.course_id == course_id)
                    .order_by(Document.chapter_index)
                )
            ).all()
            doc_ids = [d.id for d in docs]
            for doc_id in doc_ids:
                # 上一章失败会回滚并过期会话对象，下章严格按 ID 重新加载
                doc = await db.get(Document, doc_id, populate_existing=True)
                course = await db.get(Course, course_id, populate_existing=True)
                if doc is None or course is None:
                    continue
                if doc.status == "done":
                    continue
                chapter_index = doc.chapter_index
                try:
                    await run_chapter(db, course, doc, auto_highlight=auto_highlight)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.exception("chapter %s failed", doc_id)
                    error = await _mark_failed(db, doc_id, e)
                    publish(
                        course_id,
                        {"type": "chapter_failed", "index": chapter_index, "error": error},
                    )
            course = await db.get(Course, course_id, populate_existing=True)
            if course is not None:
                course.status = "ready"
                course.updated_at = utcnow_iso()
                await db.commit()
                publish(course_id, {"type": "course_done", "status": course.status})
    except asyncio.CancelledError:
        logger.info("course generation cancelled: %s", course_id)
    except Exception:
        # 外层异常不能静默：否则课程永远卡在 generating（重启恢复也会立刻再崩）
        logger.exception("course generation crashed: %s", course_id)
        try:
            async with async_session_factory() as db2:
                await db2.execute(
                    update(Course)
                    .where(Course.id == course_id)
                    .values(status="error", updated_at=utcnow_iso())
                )
                await db2.commit()
        except Exception:  # noqa: BLE001
            logger.exception("course %s: 标记 error 状态失败", course_id)
    finally:
        # C5（v0.5.10 体检）：守卫式 pop（对齐 queue_single_document 口径）——
        # cancel 先 pop 的窗口内并发的 generate 注册的新任务不再被垂死任务抹掉
        _task = _tasks.get(course_id)
        if _task is not None and _task.done():
            _tasks.pop(course_id, None)
        _course_options.pop(course_id, None)


def start_course_generation(course_id: str, auto_highlight: bool | None = None) -> None:
    t = _tasks.get(course_id)
    if t is not None and not t.done():
        return
    if auto_highlight is not None:
        _course_options[course_id] = {"auto_highlight": auto_highlight}
    _tasks[course_id] = asyncio.create_task(run_course(course_id))


async def queue_single_document(
    document_id: str, instruction: str | None, auto_highlight: bool | None = None
) -> str:
    """单章重新生成：返回 course_id；课程任务在跑时抛 RuntimeError。"""
    async with async_session_factory() as db:
        doc = await db.get(Document, document_id)
        if doc is None:
            raise LookupError("文档不存在")
        ensure_document_mutable(doc, action="regenerate")
        course_id = doc.course_id
        if is_running(course_id):
            raise RuntimeError("该课程的生成任务正在进行中，请稍后再试")
        prev_status, prev_error = doc.status, doc.error
        doc.status = "pending"
        doc.error = None
        await db.commit()

    def _spawn() -> asyncio.Task:
        # 检查与注册之间隔着 await（上面 commit），并发请求可能同时越过检查——
        # 赋值前同步复查并占位，保证同课程只有一个任务（与 start_course_generation 同规）
        existing = _tasks.get(course_id)
        if existing is not None and not existing.done():
            raise RuntimeError("该课程的生成任务正在进行中，请稍后再试")

        async def _run() -> None:
            try:
                async with async_session_factory() as db:
                    course = await db.get(Course, course_id)
                    doc = await db.get(Document, document_id)
                    if course is None or doc is None:
                        return
                    chapter_index = doc.chapter_index
                    try:
                        await run_chapter(
                            db, course, doc, instruction, auto_highlight=auto_highlight
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.exception("regenerate chapter %s failed", document_id)
                        error = await _mark_failed(db, document_id, e)
                        publish(
                            course_id,
                            {"type": "chapter_failed", "index": chapter_index, "error": error},
                        )
                    fresh_course = await db.get(Course, course_id, populate_existing=True)
                    publish(
                        course_id,
                        {"type": "course_done", "status": fresh_course.status if fresh_course else "ready"},
                    )
            finally:
                if _tasks.get(course_id) is task:
                    _tasks.pop(course_id, None)

        task = asyncio.create_task(_run())
        _tasks[course_id] = task
        return task

    try:
        _spawn()
    except RuntimeError:
        # 并发败者：把刚标记的 pending 还原为进入前状态，下次重试仍可发起
        async with async_session_factory() as db2:
            doc2 = await db2.get(Document, document_id)
            if doc2 is not None and doc2.status == "pending":
                doc2.status = prev_status
                doc2.error = prev_error
                await db2.commit()
        raise
    return course_id


async def resume_pending_generations() -> None:
    """应用启动时恢复中断的生成任务（main.py lifespan 延迟导入调用）。"""
    async with async_session_factory() as db:
        courses = (await db.scalars(select(Course).where(Course.status == "generating"))).all()
        course_ids = [c.id for c in courses]
        if course_ids:
            await db.execute(
                update(Document)
                .where(Document.course_id.in_(course_ids), Document.status == "generating")
                .values(status="pending")
            )
            await db.commit()
        # 单章重生成的课程状态仍是 ready：崩溃时文档会卡在 generating/pending
        # 且没有任何任务在跑，UI 永远转圈——一并复位为 pending 之外的可恢复态
        stuck = (
            await db.scalars(
                select(Document).where(
                    Document.status.in_(("generating", "pending")),
                    Document.course_id.notin_(course_ids) if course_ids else true(),
                )
            )
        ).all()
        if stuck:
            for d in stuck:
                d.status = "failed"
                d.error = "生成被中断（应用重启），请重试本章"
                d.updated_at = utcnow_iso()
            await db.commit()
            logger.info("reset %d interrupted document(s) to failed", len(stuck))
    for cid in course_ids:
        logger.info("resuming course generation: %s", cid)
        start_course_generation(cid)


async def purge_course_data(db: AsyncSession, course: Course) -> None:
    """删除课程的全部派生数据（文档/索引/标注/对话/文件），保留课程行。"""
    docs = (
        await db.scalars(select(Document).where(Document.course_id == course.id))
    ).all()
    doc_ids = [d.id for d in docs]
    if doc_ids:
        kps = (
            await db.scalars(select(KnowledgePoint).where(KnowledgePoint.document_id.in_(doc_ids)))
        ).all()
        kp_ids = [k.id for k in kps]
        anns = (
            await db.scalars(select(Annotation).where(Annotation.document_id.in_(doc_ids)))
        ).all()
        ann_ids = [a.id for a in anns]
        # 练习/作答须先于知识点删除（FK 约束）
        await purge_document_exercises(db, doc_ids)
        ann_conv_ids = [
            c.id
            for c in (
                await db.scalars(
                    select(Conversation).where(Conversation.annotation_id.in_(ann_ids))
                )
            ).all()
        ]
        # 分批 in_（v0.5.3 体检 P3）：SQLite 绑定变量上限 32766，超长 id 列表一次绑定会 500
        def _chunked(ids: list[str], size: int = 500):
            for i in range(0, len(ids), size):
                yield ids[i : i + size]

        if ann_conv_ids:
            for chunk in _chunked(ann_conv_ids):
                await db.execute(delete(Message).where(Message.conversation_id.in_(chunk)))
            for chunk in _chunked(ann_conv_ids):
                await db.execute(delete(Conversation).where(Conversation.id.in_(chunk)))
        for chunk in _chunked(ann_ids):
            await db.execute(delete(Annotation).where(Annotation.id.in_(chunk)))
        for chunk in _chunked(kp_ids):
            await db.execute(delete(KnowledgePoint).where(KnowledgePoint.id.in_(chunk)))
        for chunk in _chunked(doc_ids):
            await db.execute(delete(Section).where(Section.document_id.in_(chunk)))
        for chunk in _chunked(doc_ids):
            await db.execute(delete(CodeExecution).where(CodeExecution.document_id.in_(chunk)))
        # 章节删除前解除题库挂靠（普通字符串列无外键，不解除会成为指向已删章节的悬空引用）。
        # 刷新 updated_at 让「云端旧快照」在同步新者胜比较中不会把挂靠回退回来。
        await db.execute(
            update(QuestionBank)
            .where(QuestionBank.document_id.in_(doc_ids))
            .values(document_id="", updated_at=utcnow_iso())
        )
        for chunk in _chunked(doc_ids):
            await db.execute(delete(Document).where(Document.id.in_(chunk)))
        # FTS 全文索引行不随外键级联：不清理则旧章节正文永久残留 app.db（库无限膨胀）
        from sqlalchemy import text as sa_text

        from app.services.search import ensure_fts

        await ensure_fts(db)
        for did in doc_ids:
            await db.execute(
                sa_text("DELETE FROM fts_sections WHERE document_id = :d"), {"d": did}
            )
    shutil.rmtree(settings.courses_dir / course.id, ignore_errors=True)
