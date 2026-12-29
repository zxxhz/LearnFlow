"""本地与云端数据同步管理模块。

读取本地的课程、文档正文、题库、练习作答、错题、学习画像、思维导图与划线标注等，
打包后通过 HTTP POST 请求云端的 /api/relay/sync/push，并在同步成功后更新 last_sync_at。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from typing import Any

import httpx
from sqlalchemy import delete, select, text as sa_text, update

from app.core.config import APP_VERSION, settings
from app.core.db import async_session_factory
from app.models import (
    Annotation,
    BankAttempt,
    BankCourse,
    BankQuestion,
    CodeExecution,
    Conversation,
    Course,
    Document,
    Exercise,
    ExerciseAttempt,
    KnowledgePoint,
    LearnerMisconception,
    LearnerProfile,
    Message,
    MindMap,
    QuestionBank,
    Section,
    StudyDay,
    SyncTombstone,
)
from app.services.bank import (
    _record_tombstones,
    bank_lock,
    get_mastery_threshold,
    judge_answer,
)
from app.services.mindmap import _mm_lock, normalize_node, sanitize_settings
from app.models.base import utcnow_iso
from app.services.relay.config import (
    get_relay_config,
    normalize_http_url,
    update_relay_config,
)
from app.services.sections_text import load_document_markdown

logger = logging.getLogger(__name__)

# 云端 payload 中 id 类字段的合法字符集（防路径穿越/注入，v0.5.2 体检 P0）
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9_-]+")


def _model_to_dict(obj: Any) -> dict[str, Any]:
    """将 SQLAlchemy ORM 实例安全序列化为普通字典。"""
    if obj is None:
        return {}
    res: dict[str, Any] = {}
    for col in obj.__table__.columns:
        val = getattr(obj, col.name)
        res[col.name] = val
    return res


def _images_payload_to_json(raw: Any) -> str | None:
    """云端题目快照的 images 字段 → 本地 TEXT 列 JSON 字符串。

    键缺失 / None 返回 None（调用方据此保留本地已有配图，不被旧快照洗掉）；
    列表/字典转 JSON，字符串原样（空串归一为 "[]"）。
    """
    if raw is None:
        return None
    if isinstance(raw, (list, dict)):
        return json.dumps(raw, ensure_ascii=False)
    s = str(raw).strip()
    return s or "[]"


async def collect_local_sync_payload(since: str | None = None) -> dict[str, Any]:
    """收集本地所有待同步的数据集合。"""
    async with async_session_factory() as db:
        # v0.5.8 体检 P2：显式 BEGIN 让下列十余条 SELECT 共享同一 WAL 快照——
        # 并发 replace/作答否则会造成包内自不一致（attempts 引用已删题、
        # question_count 与实际行数矛盾），脏包被云端 upsert-only 长期留存
        from sqlalchemy import text as _text

        if not db.in_transaction():
            await db.execute(_text("BEGIN"))

        # 1. 课程与章节文档
        courses_res = await db.scalars(select(Course))
        courses = [_model_to_dict(c) for c in courses_res]

        docs_res = await db.scalars(select(Document))
        documents = []
        for d in docs_res:
            d_dict = _model_to_dict(d)
            # 附加读取本地生成的/导入的 markdown 原文
            d_dict["content_md"] = load_document_markdown(d)
            documents.append(d_dict)

        # 2. 题库课程、题库与刷题流水
        bank_courses_res = await db.scalars(select(BankCourse))
        bank_courses = [_model_to_dict(bc) for bc in bank_courses_res]

        banks_res = await db.scalars(select(QuestionBank))
        banks = [_model_to_dict(b) for b in banks_res]

        # 掌握阈值（1–5，默认 2）：随同步下发，云端独立刷题统计按同一阈值计算 mastered_count
        bank_mastery_threshold = await get_mastery_threshold(db)

        bank_questions_res = await db.scalars(select(BankQuestion))
        bank_questions = [_model_to_dict(q) for q in bank_questions_res]

        bank_attempts_res = await db.scalars(select(BankAttempt))
        bank_attempts = [_model_to_dict(a) for a in bank_attempts_res]

        # 删除墓碑（v0.5.8 体检 P1）：push 携带，云端据其对已删条目真删除并持久化
        tombstones_res = await db.scalars(select(SyncTombstone))
        tombstones = [_model_to_dict(t) for t in tombstones_res]

        # 3. 伴学练习与提交记录
        exercises_res = await db.scalars(select(Exercise))
        exercises = [_model_to_dict(e) for e in exercises_res]

        exercise_attempts_res = await db.scalars(select(ExerciseAttempt))
        exercise_attempts = [_model_to_dict(ea) for ea in exercise_attempts_res]

        # 4. 汇总错题清单（提取未通过或存疑的作答记录）
        mistakes = []
        for ba in bank_attempts:
            # 已撤回的误触作答不再进错题清单（与统计口径一致）
            if ba.get("is_revoked"):
                continue
            if not ba.get("passed") or ba.get("is_doubtful"):
                mistakes.append({
                    "source": "bank",
                    "question_id": ba.get("question_id"),
                    "bank_id": ba.get("bank_id"),
                    "attempt_id": ba.get("id"),
                    "content": ba.get("content"),
                    "created_at": ba.get("created_at"),
                })
        for ea in exercise_attempts:
            if not ea.get("passed") or ea.get("is_doubtful"):
                mistakes.append({
                    "source": "exercise",
                    "exercise_id": ea.get("exercise_id"),
                    "attempt_id": ea.get("id"),
                    "content": ea.get("content"),
                    "created_at": ea.get("created_at"),
                })

        # 5. 认知画像与薄弱点标签（完整采集画像与所有盲区记录，保障云端与本地一致）
        from app.services.profile import get_or_create_profile
        try:
            profile_res = await get_or_create_profile(db)
            learner_profile = _model_to_dict(profile_res)
        except Exception:
            profile_res = await db.scalar(select(LearnerProfile).where(LearnerProfile.id == "local"))
            learner_profile = _model_to_dict(profile_res) if profile_res else None

        misconceptions_res = await db.scalars(select(LearnerMisconception))
        learner_misconceptions = [_model_to_dict(m) for m in misconceptions_res]
        if learner_profile is not None:
            learner_profile["misconceptions"] = learner_misconceptions

        # 6. 划线批注
        annotations_res = await db.scalars(select(Annotation))
        annotations = [_model_to_dict(ann) for ann in annotations_res]

        # 7. 思维导图
        mindmaps_res = await db.scalars(select(MindMap))
        mindmaps = [_model_to_dict(mm) for mm in mindmaps_res]

        # 8. 学习打卡天数统计
        study_days_res = await db.scalars(select(StudyDay))
        study_days = [_model_to_dict(sd) for sd in study_days_res]

    return {
        "version": 1,
        "client_version": APP_VERSION,
        "synced_at": utcnow_iso(),
        "since": since,
        "courses": courses,
        "documents": documents,
        "bank_courses": bank_courses,
        "banks": banks,
        "bank_mastery_threshold": int(bank_mastery_threshold),
        "bank_questions": bank_questions,
        "bank_attempts": bank_attempts,
        "tombstones": tombstones,
        "exercises": exercises,
        "exercise_attempts": exercise_attempts,
        "mistakes": mistakes,
        "learner_profile": learner_profile,
        "learner_misconceptions": learner_misconceptions,
        "annotations": annotations,
        "mindmaps": mindmaps,
        "study_days": study_days,
    }


async def push_local_data_to_server(
    server_url: str | None = None,
    server_token: str | None = None,
) -> dict[str, Any]:
    """将本地数据打包后推送至云端中转服务器的 /api/relay/sync/push。"""
    cfg = get_relay_config()
    target_url = server_url or cfg.server_url
    target_token = server_token if server_token is not None else cfg.server_token

    if not target_url:
        return {"ok": False, "success": False, "message": "云端服务器地址未配置"}

    http_base = normalize_http_url(target_url)
    push_endpoint = f"{http_base}/api/relay/sync/push"

    logger.info("准备同步本地数据到: %s", push_endpoint)

    headers = {"Content-Type": "application/json"}
    if target_token:
        headers["x-server-token"] = target_token
        headers["x-access-token"] = target_token

    try:
        payload = await collect_local_sync_payload(since=cfg.last_sync_at)

        timeout = httpx.Timeout(timeout=60.0, connect=10.0)
        # trust_env=False（v0.5.8 全量体检 P2-11）：与 relay 链路其他位置（client.py
        # proxy=None、worker.py trust_env=False）同口径——否则用户开系统代理时，
        # 全量学习数据与 x-server-token 会流经本地代理进程
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.post(push_endpoint, json=payload, headers=headers)

            if resp.status_code == 200:
                synced_at = payload["synced_at"]
                update_relay_config(last_sync_at=synced_at)
                try:
                    resp_data = resp.json()
                except Exception:
                    resp_data = {}
                unsupported_sync = (
                    resp_data.get("unsupported_sync")
                    if isinstance(resp_data, dict)
                    else None
                ) or []
                summary_items = [
                    f"课程 {len(payload['courses'])} 个",
                    f"章节 {len(payload['documents'])} 篇",
                    f"题库 {len(payload['banks'])} 个",
                    f"导图 {len(payload['mindmaps'])} 幅",
                ]
                if payload.get("learner_profile"):
                    summary_items.append("认知画像已同步")
                # issue 13：明确提示未同步实体（云端暂不支持的练习/练习作答）
                unsupported_notes = []
                for item in unsupported_sync:
                    if isinstance(item, dict) and item.get("entity"):
                        unsupported_notes.append(
                            f"{item.get('entity')}×{item.get('count', '?')}（{item.get('reason', '未同步')}）"
                        )
                if unsupported_notes:
                    summary_items.append("未同步: " + "；".join(unsupported_notes))
                summary = "，".join(summary_items)
                logger.info("数据同步成功: %s", summary)
                return {
                    "ok": True,
                    "success": True,
                    "message": f"同步成功（{summary}）",
                    "synced_at": synced_at,
                    "unsupported_sync": unsupported_sync,
                }
            elif resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "success": False,
                    "message": "同步被拒绝：访问令牌无效或权限不足",
                }
            else:
                detail = resp.text[:200]
                return {
                    "ok": False,
                    "success": False,
                    "message": f"服务器返回异常 ({resp.status_code}): {detail}",
                }

    except Exception as exc:
        logger.exception("推送到云端同步接口失败: %s", exc)
        return {
            "ok": False,
            "success": False,
            "message": f"同步请求失败: {exc}",
        }


async def pull_cloud_data_to_local(
    server_url: str | None = None,
    server_token: str | None = None,
) -> dict[str, Any]:
    """从云端服务器的 /api/relay/sync/pull 拉取数据并幂等合并到本地 SQLite 数据库。"""
    cfg = get_relay_config()
    target_url = server_url or cfg.server_url
    target_token = server_token if server_token is not None else cfg.server_token

    if not target_url:
        return {"ok": False, "success": False, "message": "云端服务器地址未配置"}

    http_base = normalize_http_url(target_url)
    pull_endpoint = f"{http_base}/api/relay/sync/pull"

    logger.info("准备从云端拉取数据: %s", pull_endpoint)

    headers = {}
    if target_token:
        headers["x-server-token"] = target_token
        headers["x-access-token"] = target_token

    try:
        timeout = httpx.Timeout(timeout=60.0, connect=10.0)
        # trust_env=False（v0.5.8 全量体检 P2-11）：与 relay 链路其他位置（client.py
        # proxy=None、worker.py trust_env=False）同口径——否则用户开系统代理时，
        # 全量学习数据与 x-server-token 会流经本地代理进程
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get(pull_endpoint, headers=headers)

            if resp.status_code != 200:
                detail = resp.text[:200]
                return {
                    "ok": False,
                    "success": False,
                    "message": f"云端拉取失败 ({resp.status_code}): {detail}",
                }

            data = resp.json()

        courses = data.get("courses") or []
        documents = data.get("documents") or []
        bank_courses = data.get("bank_courses") or []
        banks = data.get("banks") or data.get("question_banks") or []
        bank_questions = data.get("bank_questions") or data.get("questions") or []
        bank_attempts = data.get("bank_attempts") or []
        annotations_in = data.get("annotations") or []
        study_days_in = data.get("study_days") or []
        mindmaps = data.get("mindmaps") or []
        learner_profile = data.get("learner_profile")
        # 删除墓碑（v0.5.8 体检 P1）：云端持久化的删除记录，用于抑制 upsert 快照复活
        tombstones = data.get("tombstones") or []
        tombstone_ids = {
            str(t.get("object_id") or t.get("id") or "")
            for t in tombstones
            if isinstance(t, dict) and (t.get("object_id") or t.get("id"))
        }
        conflict_log: list[dict] = []

        counts = {
            "courses": 0,
            "documents": 0,
            "banks": 0,
            "questions": 0,
            "attempts": 0,
            "mistakes": 0,
            "mindmaps": 0,
            "annotations": 0,
            "study_days": 0,
        }
        tomb_by_kind: dict[str, set[str]] = {}
        for t in tombstones:
            if not isinstance(t, dict):
                continue
            oid = str(t.get("object_id") or t.get("id") or "")
            if oid and _SAFE_ID_RE.fullmatch(oid):
                tomb_by_kind.setdefault(str(t.get("kind") or ""), set()).add(oid)
        tombstone_ids = set().union(*tomb_by_kind.values()) if tomb_by_kind else set()

        async with async_session_factory() as db:
            # 0. 墓碑先行（v0.5.8 体检 P1）：云端声明已删的条目，本地一并删除并跳过
            # 其后的合并分支——否则「本地 replace 修剪/整库删除 → pull 复活 → push 再
            # 送回」的死循环会永久污染双端
            if tombstone_ids:
                # 按 kind 分桶（v0.5.8 全量体检 P1-3 扩展）：墓碑现覆盖
                # bank / bank_question / course / document / mindmap / annotation
                tomb_by_kind: dict[str, set[str]] = {}
                for t in tombstones:
                    oid = str(t.get("object_id") or t.get("id") or "")
                    if oid and _SAFE_ID_RE.fullmatch(oid):
                        tomb_by_kind.setdefault(str(t.get("kind") or ""), set()).add(oid)
                tombstone_ids = set().union(*tomb_by_kind.values()) if tomb_by_kind else set()

                # P0（v0.5.8 全量体检）：题库域必须按「作答 → 题目 → 题库」级联顺序
                # 删除（对齐 delete_bank）。原实现直接 DELETE question_banks，在本地
                # 仍有子题/作答时必撞 FK IntegrityError（无 ON DELETE CASCADE +
                # PRAGMA foreign_keys=ON），且服务端墓碑只增不删——之后每次 pull 都
                # 在同一处复现，多端同步被永久阻断
                bank_tomb_ids = sorted(
                    tomb_by_kind.get("bank", set()) | tomb_by_kind.get("bank_question", set())
                )
                for i in range(0, len(bank_tomb_ids), 500):
                    chunk = bank_tomb_ids[i : i + 500]
                    await db.execute(delete(BankAttempt).where(BankAttempt.bank_id.in_(chunk)))
                    await db.execute(delete(BankQuestion).where(BankQuestion.bank_id.in_(chunk)))
                    await db.execute(
                        delete(BankAttempt).where(BankAttempt.question_id.in_(chunk))
                    )
                    await db.execute(delete(BankQuestion).where(BankQuestion.id.in_(chunk)))
                    res = await db.execute(
                        delete(QuestionBank).where(QuestionBank.id.in_(chunk))
                    )
                    counts.setdefault("tombstoned_banks", 0)
                    counts["tombstoned_banks"] += res.rowcount or 0

                # 题库课程墓碑：先解绑本地下属题库（刷新 updated_at），再删除题库课程
                bc_tombs = sorted(tomb_by_kind.get("bank_course", set()))
                for i in range(0, len(bc_tombs), 500):
                    chunk = bc_tombs[i : i + 500]
                    await db.execute(
                        update(QuestionBank)
                        .where(QuestionBank.bank_course_id.in_(chunk))
                        .values(bank_course_id="", chapter_order=0, updated_at=utcnow_iso())
                    )
                    await db.execute(
                        delete(BankCourse).where(BankCourse.id.in_(chunk))
                    )

                # 收到的全部墓碑落本地 SyncTombstone（P2-2）：即使本地没有对应行也
                # 记录——随下次 push 传播给云端，防其他未同步设备的旧快照复活
                #（服务端持久化墓碑拦截是主防线，本地落墓碑是纵深）
                for kind, ids in tomb_by_kind.items():
                    if kind in ("bank", "bank_course", "bank_question", "course", "document", "mindmap", "annotation", "misconception"):
                        await _record_tombstones(db, kind, sorted(ids))

                # 课程域墓碑（P1-3）：复用 purge_course_data 的全量级联（练习/知识点/
                # 划线/对话/文件）
                try:
                    from app.services.generation.pipeline import purge_course_data

                    for cid in sorted(tomb_by_kind.get("course", set())):
                        course = await db.get(Course, cid)
                        # 即使本地已无该学习课程，也清理残留的 linked_course_id 引用
                        await db.execute(
                            update(BankCourse)
                            .where(BankCourse.linked_course_id == cid)
                            .values(linked_course_id="", updated_at=utcnow_iso())
                        )
                        if course is None:
                            continue
                        # 课程删除后解除导图的课程关联（对齐 delete_course：避免列表页
                        # 残留「🎓 来自课程」的悬空标记）
                        await db.execute(
                            update(MindMap)
                            .where(MindMap.course_id == cid)
                            .values(source="manual", course_id=None)
                        )
                        await purge_course_data(db, course)
                        await db.delete(course)
                except Exception as purge_err:
                    logger.warning("应用课程墓碑失败: %s", purge_err)
                doc_tombs = sorted(tomb_by_kind.get("document", set()))
                existing_tomb_docs = [
                    d
                    for did in doc_tombs
                    if (d := await db.get(Document, did)) is not None
                ]
                if existing_tomb_docs:
                    from app.services.exercise import purge_document_exercises
                    from app.services.search import ensure_fts

                    doomed_doc_ids = [d.id for d in existing_tomb_docs]
                    await purge_document_exercises(db, doomed_doc_ids)

                    for i in range(0, len(doomed_doc_ids), 500):
                        chunk = doomed_doc_ids[i : i + 500]
                        ann_ids = list(
                            (
                                await db.scalars(
                                    select(Annotation.id).where(Annotation.document_id.in_(chunk))
                                )
                            ).all()
                        )
                        for j in range(0, len(ann_ids), 500):
                            achunk = ann_ids[j : j + 500]
                            conv_ids = list(
                                (
                                    await db.scalars(
                                        select(Conversation.id).where(
                                            Conversation.annotation_id.in_(achunk)
                                        )
                                    )
                                ).all()
                            )
                            for k in range(0, len(conv_ids), 500):
                                cchunk = conv_ids[k : k + 500]
                                await db.execute(
                                    delete(Message).where(Message.conversation_id.in_(cchunk))
                                )
                                await db.execute(
                                    delete(Conversation).where(Conversation.id.in_(cchunk))
                                )
                            await db.execute(delete(Annotation).where(Annotation.id.in_(achunk)))
                        await db.execute(
                            delete(KnowledgePoint).where(KnowledgePoint.document_id.in_(chunk))
                        )
                        await db.execute(delete(Section).where(Section.document_id.in_(chunk)))
                        await db.execute(
                            delete(CodeExecution).where(CodeExecution.document_id.in_(chunk))
                        )

                    await ensure_fts(db)
                    for d in existing_tomb_docs:
                        await db.execute(
                            sa_text("DELETE FROM fts_sections WHERE document_id = :d"),
                            {"d": d.id},
                        )
                        await db.delete(d)

                    courses_root = settings.courses_dir.resolve()
                    for d in existing_tomb_docs:
                        if d.file_path:
                            fp = (settings.data_dir / d.file_path).resolve()
                            if fp.is_relative_to(courses_root) and fp.is_file():
                                fp.unlink(missing_ok=True)
                        doc_dir = (settings.courses_dir / d.course_id / d.id).resolve()
                        if doc_dir.is_relative_to(courses_root) and doc_dir.is_dir():
                            shutil.rmtree(doc_dir, ignore_errors=True)
                        alt_md = (settings.courses_dir / d.course_id / f"{d.id}.md").resolve()
                        if alt_md.is_relative_to(courses_root) and alt_md.is_file():
                            alt_md.unlink(missing_ok=True)
                for mid in sorted(tomb_by_kind.get("mindmap", set())):
                    async with _mm_lock(mid):
                        mm = await db.get(MindMap, mid)
                        if mm is not None:
                            await db.delete(mm)
                for ann_id in sorted(tomb_by_kind.get("annotation", set())):
                    ann = await db.get(Annotation, ann_id)
                    if ann is None:
                        continue
                    convs = (
                        await db.scalars(
                            select(Conversation).where(Conversation.annotation_id == ann_id)
                        )
                    ).all()
                    conv_ids = [c.id for c in convs]
                    if conv_ids:
                        await db.execute(
                            delete(Message).where(Message.conversation_id.in_(conv_ids))
                        )
                        await db.execute(
                            delete(Conversation).where(Conversation.id.in_(conv_ids))
                        )
                    await db.delete(ann)
                # 认知盲区墓碑（C1，v0.5.10 体检）：画像重置是物理删除，另一设备的
                # 旧盲区靠本墓碑落地删除收敛（画像 blob 本身有新者胜护栏）
                misc_tombs = sorted(tomb_by_kind.get("misconception", set()))
                for i in range(0, len(misc_tombs), 500):
                    chunk = misc_tombs[i : i + 500]
                    await db.execute(
                        delete(LearnerMisconception).where(LearnerMisconception.id.in_(chunk))
                    )

                banks = [b for b in banks if str(b.get("id") or "") not in tombstone_ids]
                bank_questions = [
                    q for q in bank_questions if str(q.get("id") or "") not in tombstone_ids
                ]
                bank_attempts = [
                    a for a in bank_attempts if str(a.get("id") or "") not in tombstone_ids
                ]
                courses = [
                    c for c in courses if str(c.get("id") or "") not in tombstone_ids
                ]
                documents = [
                    d
                    for d in documents
                    if str(d.get("id") or "") not in tombstone_ids
                    and str(d.get("course_id") or "") not in tombstone_ids
                ]
                mindmaps = [
                    m for m in mindmaps if str(m.get("id") or "") not in tombstone_ids
                ]
                await db.commit()

            # 1. 合并课程
            for c in courses:
                cid = c.get("id")
                if not cid:
                    continue
                outline = c.get("outline")
                outline_str = outline if isinstance(outline, str) else json.dumps(outline or [])
                c_settings = c.get("course_settings")
                settings_str = c_settings if isinstance(c_settings, str) else json.dumps(c_settings or {})

                existing_c = await db.get(Course, cid)
                if existing_c:
                    # 新者胜护栏（v0.5.8 全量体检 P1-5）：此前课程域合并无条件整字段
                    # 覆盖，pull 先行时序下本地编辑被云端旧快照回退后经 push 固化。
                    # "" 一律视为最旧（P1-4 同口径）
                    cloud_c_updated = str(c.get("updated_at") or "")
                    if cloud_c_updated < (existing_c.updated_at or ""):
                        counts["courses"] += 1
                        continue
                    existing_c.title = c.get("title", existing_c.title)
                    existing_c.topic = c.get("topic", existing_c.topic)
                    existing_c.level = c.get("level", existing_c.level)
                    existing_c.outline = outline_str
                    existing_c.status = c.get("status", existing_c.status)
                    existing_c.course_settings = settings_str
                    existing_c.scope = c.get("scope", existing_c.scope)
                    existing_c.chapter_count = c.get("chapter_count", existing_c.chapter_count)
                    existing_c.updated_at = cloud_c_updated or existing_c.updated_at
                else:
                    new_c = Course(
                        id=cid,
                        title=c.get("title", "未命名课程"),
                        topic=c.get("topic", ""),
                        level=c.get("level"),
                        outline=outline_str,
                        status=c.get("status", "draft"),
                        course_settings=settings_str,
                        scope=c.get("scope"),
                        chapter_count=c.get("chapter_count", 0),
                        created_at=c.get("created_at") or utcnow_iso(),
                        updated_at=c.get("updated_at") or utcnow_iso(),
                        user_id=c.get("user_id", "local"),
                    )
                    db.add(new_c)
                counts["courses"] += 1
            # 课程父行先落（分阶段 flush，FK 立即约束；见上方 new_bank 注）——
            # 否则下方文档 loop 的 flush 一次发射 [course, document] 时顺序不保
            await db.flush()

            # 2. 合并章节文档并持久化保存 Markdown
            from app.services.generation.indexing import rebuild_sections

            courses_root = settings.courses_dir.resolve()
            for d in documents:
                did = d.get("id")
                cid = d.get("course_id")
                if not did or not cid:
                    continue

                content_md = d.get("content_md") or d.get("content") or ""
                rel_path = d.get("file_path") or f"courses/{cid}/{did}/current.md"

                # 路径穿越守卫（v0.5.2 体检 P0）：必须严格落在 courses_dir 内，
                # 防止恶意中转借 file_path 覆盖 data_dir 下的 access_token.txt / app.db 等核心文件
                if not _SAFE_ID_RE.fullmatch(str(did)) or not _SAFE_ID_RE.fullmatch(str(cid)):
                    logger.warning("丢弃非法 id 的云端文档条目 (cid=%s did=%s)", cid, did)
                    continue
                try:
                    full_path = (settings.data_dir / rel_path).resolve()
                    if not full_path.is_relative_to(courses_root):
                        raise ValueError(f"路径越界（不在 courses 目录内）：{rel_path}")
                    alt_path = (settings.courses_dir / cid / f"{did}.md").resolve()
                    if not alt_path.is_relative_to(courses_root):
                        raise ValueError(f"备选路径越界：{cid}/{did}.md")
                except (ValueError, OSError) as guard_err:
                    logger.warning("丢弃路径不安全的云端文档条目 (did=%s): %s", did, guard_err)
                    continue

                existing_doc = await db.get(Document, did)
                if existing_doc:
                    # 新者胜护栏（v0.5.8 全量体检 P1-5）：云端旧快照不得覆盖本地较新的
                    # 修订/重生成——旧文档连磁盘 Markdown 一并不写（写早了会先污染文件
                    # 再被行级跳过，双端口径分裂）。"" 一律视为最旧（P1-4 同口径）
                    cloud_d_updated = str(d.get("updated_at") or "")
                    if cloud_d_updated < (existing_doc.updated_at or ""):
                        counts["documents"] += 1
                        continue

                    # 写入本地磁盘 data/courses/{cid}/{did}/current.md 与 data/courses/{cid}/{did}.md
                    # （先落盘后 commit：commit 失败只留无害孤儿文件，反向分裂会让 DB 指向缺失文件）
                    try:
                        full_path.parent.mkdir(parents=True, exist_ok=True)
                        full_path.write_text(content_md, encoding="utf-8")
                        alt_path.parent.mkdir(parents=True, exist_ok=True)
                        alt_path.write_text(content_md, encoding="utf-8")
                    except Exception as write_err:
                        logger.warning("持久化文档 Markdown 失败 (id=%s): %s", did, write_err)

                    existing_doc.course_id = cid
                    existing_doc.chapter_index = d.get("chapter_index", existing_doc.chapter_index)
                    existing_doc.title = d.get("title", existing_doc.title)
                    existing_doc.version = d.get("version", existing_doc.version)
                    existing_doc.file_path = rel_path
                    existing_doc.summary = d.get("summary", existing_doc.summary)
                    existing_doc.status = d.get("status", existing_doc.status)
                    existing_doc.source = d.get("source", existing_doc.source)
                    existing_doc.updated_at = cloud_d_updated or existing_doc.updated_at
                    await db.flush()
                    await rebuild_sections(
                        db, existing_doc, content_md, int(existing_doc.version or 1)
                    )
                else:
                    # 新文档：写入本地磁盘 data/courses/{cid}/{did}/current.md 与
                    # data/courses/{cid}/{did}.md（先落盘后 commit：commit 失败只留
                    # 无害孤儿文件，反向分裂会让 DB 指向缺失文件）
                    try:
                        full_path.parent.mkdir(parents=True, exist_ok=True)
                        full_path.write_text(content_md, encoding="utf-8")
                        alt_path.parent.mkdir(parents=True, exist_ok=True)
                        alt_path.write_text(content_md, encoding="utf-8")
                    except Exception as write_err:
                        logger.warning("持久化文档 Markdown 失败 (id=%s): %s", did, write_err)
                    new_doc = Document(
                        id=did,
                        course_id=cid,
                        chapter_index=d.get("chapter_index", 0),
                        title=d.get("title", "未命名章节"),
                        version=d.get("version", 1),
                        file_path=rel_path,
                        summary=d.get("summary", ""),
                        status=d.get("status", "done"),
                        source=d.get("source", "generated"),
                        created_at=d.get("created_at") or utcnow_iso(),
                        updated_at=d.get("updated_at") or utcnow_iso(),
                        user_id=d.get("user_id", "local"),
                    )
                    db.add(new_doc)
                    # 课程父行与文档同事务时分阶段 flush（FK 立即约束，见上方 new_bank 注）
                    await db.flush()
                    await rebuild_sections(db, new_doc, content_md, int(new_doc.version or 1))
                counts["documents"] += 1

            # 课程/文档段独立提交（v0.5.8 体检 P1）：pull 不再是一个横跨全部域的
            # 单大事务——SQLite 全局写锁自首个 DML 持有至 commit，单事务版会在合并
            # 期间阻塞一切并发写（实测 3s 合并阻塞并发写者 2.6s）
            await db.commit()

            # 2b. 合并普通批注（issue 12）：正文与 section 索引落库后按 ID/updated_at/
            # 删除标记合并新增与修改；无法定位（文档不存在或 section 不在本地）的标 orphan
            # （待重新挂载），不丢用户笔记。
            annotations_in = data.get("annotations") or []
            if annotations_in:
                from app.models import Annotation as _Annotation

                ann_tomb_ids = set(tomb_by_kind.get("annotation", set())) if tombstone_ids else set()
                for a in annotations_in:
                    if not isinstance(a, dict):
                        continue
                    aid = str(a.get("id") or "").strip()
                    did = str(a.get("document_id") or "").strip()
                    if not aid or not did or aid in ann_tomb_ids:
                        continue
                    local_doc = await db.get(Document, did)
                    if local_doc is None:
                        # 文档尚未同步到本地：无文档外键无法落库，跳过并记录
                        counts["annotations_skipped_no_doc"] = (
                            counts.get("annotations_skipped_no_doc", 0) + 1
                        )
                        continue
                    cloud_ann_updated = str(a.get("updated_at") or "")
                    existing_ann = await db.get(_Annotation, aid, populate_existing=True)
                    if existing_ann is not None:
                        if cloud_ann_updated < (existing_ann.updated_at or ""):
                            counts["annotations"] += 1
                            continue
                    raw_section_id = str(a.get("section_id") or "").strip()
                    section_valid = False
                    if raw_section_id:
                        sec_row = await db.scalar(
                            select(Section.id).where(
                                Section.document_id == did, Section.id == raw_section_id
                            )
                        )
                        section_valid = sec_row is not None
                    # issue 12 残留修正：以本地「能否定位 section」为准——能定位即恢复挂载
                    # 为 active（即使云端快照 status=orphan）；不能定位一律标 orphan 待重新挂载。
                    target_status = "active" if section_valid else "orphan"
                    note_val = a.get("note")
                    if existing_ann is not None:
                        existing_ann.section_id = raw_section_id
                        existing_ann.version = int(
                            a.get("version") or existing_ann.version or local_doc.version or 1
                        )
                        existing_ann.exact = str(a.get("exact") or existing_ann.exact or "")
                        existing_ann.prefix = str(
                            a.get("prefix") if a.get("prefix") is not None else existing_ann.prefix
                        )
                        existing_ann.suffix = str(
                            a.get("suffix") if a.get("suffix") is not None else existing_ann.suffix
                        )
                        existing_ann.start_offset = int(
                            a.get("start_offset") if a.get("start_offset") is not None else existing_ann.start_offset
                        )
                        existing_ann.end_offset = int(
                            a.get("end_offset") if a.get("end_offset") is not None else existing_ann.end_offset
                        )
                        existing_ann.color = str(a.get("color") or existing_ann.color or "yellow")
                        existing_ann.note = note_val if note_val is not None else existing_ann.note
                        if a.get("is_auto") is not None:
                            existing_ann.is_auto = bool(a.get("is_auto"))
                        existing_ann.status = target_status
                        existing_ann.updated_at = cloud_ann_updated or existing_ann.updated_at
                    else:
                        db.add(
                            _Annotation(
                                id=aid,
                                document_id=did,
                                section_id=raw_section_id,
                                version=int(a.get("version") or local_doc.version or 1),
                                exact=str(a.get("exact") or ""),
                                prefix=str(a.get("prefix") or ""),
                                suffix=str(a.get("suffix") or ""),
                                start_offset=int(a.get("start_offset") or 0),
                                end_offset=int(a.get("end_offset") or 0),
                                color=str(a.get("color") or "yellow"),
                                note=note_val if note_val is not None else None,
                                status=target_status,
                                is_auto=bool(a.get("is_auto", False)),
                                created_at=a.get("created_at") or utcnow_iso(),
                                updated_at=cloud_ann_updated or utcnow_iso(),
                                user_id=a.get("user_id", "local"),
                            )
                        )
                    counts["annotations"] += 1
                await db.commit()

            # 2c. 合并每日学习时长（issue 13）：按 day 主键、updated_at 新者胜
            study_days_in = data.get("study_days") or []
            if study_days_in:
                for sd in study_days_in:
                    if not isinstance(sd, dict):
                        continue
                    day = str(sd.get("day") or "").strip()
                    if not day:
                        continue
                    try:
                        sec = max(0, int(sd.get("seconds") or 0))
                    except (TypeError, ValueError):
                        continue
                    sd_updated = str(sd.get("updated_at") or "")
                    existing_sd = await db.get(StudyDay, day)
                    if existing_sd is not None:
                        if sd_updated < (existing_sd.updated_at or ""):
                            counts["study_days"] += 1
                            continue
                        existing_sd.seconds = sec
                        existing_sd.updated_at = sd_updated or existing_sd.updated_at
                    else:
                        db.add(
                            StudyDay(
                                day=day,
                                seconds=sec,
                                updated_at=sd_updated or utcnow_iso(),
                            )
                        )
                    counts["study_days"] += 1
                await db.commit()

            # 3~5. 合并题库/题目/作答：按 bank 粒度持 _bank_lock 锁内合并（v0.5.2 体检 P1：
            # 此前 pull 绕过本地全部写锁，与并发改题/替换/刷题交错造成丢失更新与 FK 死锁）
            attempts_by_bank: dict[str, list[dict]] = {}
            for a in bank_attempts:
                bid_a = str(a.get("bank_id") or "")
                if bid_a:
                    attempts_by_bank.setdefault(bid_a, []).append(a)
            questions_by_bank: dict[str, list[dict]] = {}
            for q in bank_questions:
                bid_q = str(q.get("bank_id") or "")
                if bid_q:
                    questions_by_bank.setdefault(bid_q, []).append(q)

            # 先合并题库课程（新者胜），再合并题库
            for bc in bank_courses:
                bc_id = bc.get("id")
                if not bc_id or str(bc_id) in tombstone_ids:
                    continue
                existing_bc = await db.get(BankCourse, bc_id, populate_existing=True)
                cloud_bc = str(bc.get("updated_at") or "")
                linked_cid = str(bc.get("linked_course_id") or "")[:32]
                if linked_cid and linked_cid in tombstone_ids:
                    linked_cid = ""
                if existing_bc:
                    local_bc = str(existing_bc.updated_at or "")
                    if local_bc and (not cloud_bc or cloud_bc < local_bc):
                        conflict_log.append({
                            "kind": "bank_course",
                            "id": str(bc_id),
                            "local_updated_at": local_bc,
                            "cloud_updated_at": cloud_bc,
                            "resolution": "keep_local_pending_push",
                        })
                    else:
                        existing_bc.name = bc.get("name", existing_bc.name)
                        existing_bc.description = bc.get("description", existing_bc.description)
                        if "linked_course_id" in bc:
                            existing_bc.linked_course_id = linked_cid
                        if "sort_order" in bc and bc.get("sort_order") is not None:
                            try:
                                existing_bc.sort_order = max(0, int(bc.get("sort_order") or 0))
                            except (TypeError, ValueError):
                                pass
                        if cloud_bc:
                            existing_bc.updated_at = cloud_bc
                else:
                    try:
                        bc_sort = max(0, int(bc.get("sort_order") or 0))
                    except (TypeError, ValueError):
                        bc_sort = 0
                    db.add(
                        BankCourse(
                            id=bc_id,
                            name=bc.get("name", "未命名题库课程"),
                            description=bc.get("description", ""),
                            linked_course_id=linked_cid,
                            sort_order=bc_sort,
                            created_at=bc.get("created_at") or utcnow_iso(),
                            updated_at=cloud_bc or utcnow_iso(),
                            user_id=bc.get("user_id", "local"),
                        )
                    )
                    await db.flush()

            for b in banks:
                bid = b.get("id")
                if not bid:
                    continue
                async with bank_lock(str(bid)):
                    existing_bank = await db.get(QuestionBank, bid, populate_existing=True)
                    if existing_bank:
                        # issue 21：双向同步拉取与推送同一版本规则——仅当云端版本
                        # 不旧于本地时覆盖本地元数据；本地较新（待推送）时保留本地
                        # 修改并记录冲突（随后的 push 会把本地较新版本送回云端）。
                        cloud_b = str(b.get("updated_at") or "")
                        local_b = str(existing_bank.updated_at or "")
                        if local_b and (not cloud_b or cloud_b < local_b):
                            counts["bank_conflicts_local_kept"] = (
                                counts.get("bank_conflicts_local_kept", 0) + 1
                            )
                            conflict_log.append({
                                "kind": "bank",
                                "id": str(bid),
                                "local_updated_at": local_b,
                                "cloud_updated_at": cloud_b,
                                "resolution": "keep_local_pending_push",
                            })
                        else:
                            existing_bank.name = b.get("name", existing_bank.name)
                            existing_bank.source_file = b.get("source_file", existing_bank.source_file)
                            existing_bank.question_count = b.get("question_count", existing_bank.question_count)
                            existing_bank.ai_prompt = b.get("ai_prompt", existing_bank.ai_prompt)
                            # 题库课程归属与章节顺序：云端旧快照缺键时保留本地，显式给出才覆盖
                            if "bank_course_id" in b:
                                inc_bc = str(b.get("bank_course_id") or "")[:32]
                                if inc_bc and inc_bc in tombstone_ids:
                                    inc_bc = ""
                                existing_bank.bank_course_id = inc_bc
                                if not inc_bc:
                                    existing_bank.chapter_order = 0
                            if "chapter_order" in b and existing_bank.bank_course_id:
                                try:
                                    existing_bank.chapter_order = max(0, int(b.get("chapter_order") or 0))
                                except (TypeError, ValueError):
                                    pass
                            if "sort_order" in b and b.get("sort_order") is not None:
                                try:
                                    existing_bank.sort_order = max(0, int(b.get("sort_order") or 0))
                                except (TypeError, ValueError):
                                    pass
                            # 章节挂靠：云端旧快照缺键时保留本地挂靠，显式给出（含空串）才覆盖
                            if "document_id" in b:
                                existing_bank.document_id = str(b.get("document_id") or "")[:32]
                            if cloud_b:
                                existing_bank.updated_at = cloud_b
                    else:
                        inc_bc = str(b.get("bank_course_id") or "")[:32]
                        if inc_bc and inc_bc in tombstone_ids:
                            inc_bc = ""
                        try:
                            inc_order = max(0, int(b.get("chapter_order") or 0)) if inc_bc else 0
                        except (TypeError, ValueError):
                            inc_order = 0
                        try:
                            inc_sort = max(0, int(b.get("sort_order") or 0))
                        except (TypeError, ValueError):
                            inc_sort = 0
                        new_bank = QuestionBank(
                            id=bid,
                            name=b.get("name", "未命名题库"),
                            source_file=b.get("source_file", ""),
                            question_count=b.get("question_count", 0),
                            ai_prompt=b.get("ai_prompt", ""),
                            bank_course_id=inc_bc,
                            chapter_order=inc_order,
                            sort_order=inc_sort,
                            document_id=str(b.get("document_id") or "")[:32],
                            created_at=b.get("created_at") or utcnow_iso(),
                            updated_at=str(b.get("updated_at") or "") or utcnow_iso(),
                            user_id=b.get("user_id", "local"),
                        )
                        db.add(new_bank)
                        # 分阶段 flush（对齐 create_bank 惯例）：本环境 SQLAlchemy 2.1
                        # 一次性跨表 flush 的发射顺序不能保证父行先落，FK 立即约束会炸
                        await db.flush()
                    counts["banks"] += 1

                    # 4. 合并该库题目：seq 与本地现有/本批已有撞号时改派 max+1，
                    # 防 pull 直接落库重复 seq 破坏排序与错题池去重口径（v0.5.2 体检 P2 实证）
                    used_seqs = {
                        row
                        for row in (
                            await db.scalars(
                                select(BankQuestion.seq).where(BankQuestion.bank_id == bid)
                            )
                        )
                    }
                    # A2（v0.5.10 体检）：更新路径的 seq 不再直赋——立即唯一索引下与本地
                    # 现值/其他更新行互换必撞约束（多端混版本时该库 pull 永久失败的同根
                    # 隐患），记录后在循环外两阶段落位（见下方 seq_rebinds 处理）
                    seq_rebinds: list[tuple[BankQuestion, int]] = []
                    for q in questions_by_bank.get(str(bid), []):
                        qid = q.get("id")
                        if not qid:
                            continue
                        opts = q.get("options", [])
                        opts_str = json.dumps(opts, ensure_ascii=False) if isinstance(opts, (list, dict)) else str(opts or "[]")
                        existing_q = await db.get(BankQuestion, qid, populate_existing=True)
                        if existing_q:
                            # 新者胜（v0.5.8 体检 P1）：字段级 updated_at 比较，云端旧快照
                            # 不得回退本地较新的纠错/重判。空串一律视为最旧（v0.5.8 全量
                            # 体检 P1-4：原 `cloud_updated and ...` 短路让 "" 判「云端胜」，
                            # 存量行（迁移置 ''）的本地编辑在 pull 先行时被旧快照覆盖后固化）
                            cloud_updated = str(q.get("updated_at") or "")
                            if cloud_updated < (existing_q.updated_at or ""):
                                counts["questions"] += 1
                                continue
                            old_answer, old_options = existing_q.answer, existing_q.options
                            existing_q.bank_id = bid
                            cloud_seq = q.get("seq")
                            try:
                                cloud_seq_int = int(cloud_seq)
                            except (TypeError, ValueError):
                                cloud_seq_int = None
                            if cloud_seq_int is not None and cloud_seq_int > 0 and cloud_seq_int != existing_q.seq:
                                seq_rebinds.append((existing_q, cloud_seq_int))
                            existing_q.qtype = q.get("qtype", existing_q.qtype)
                            existing_q.title = q.get("title", existing_q.title)
                            existing_q.options = opts_str
                            existing_q.answer = q.get("answer", existing_q.answer)
                            existing_q.answer_raw = q.get("answer_raw", existing_q.answer_raw)
                            existing_q.difficulty = q.get("difficulty", existing_q.difficulty)
                            existing_q.explanation = q.get("explanation") or q.get("analysis", existing_q.explanation)
                            cloud_ai_exp = q.get("ai_explanation")
                            existing_q.ai_explanation = (
                                cloud_ai_exp if cloud_ai_exp is not None else existing_q.ai_explanation
                            )
                            # v0.6.0 题目标记：云端旧快照缺字段时保留本地标记，避免被洗成 False
                            if q.get("is_favorite") is not None:
                                existing_q.is_favorite = bool(q.get("is_favorite"))
                            if q.get("is_key") is not None:
                                existing_q.is_key = bool(q.get("is_key"))
                            if q.get("is_slain") is not None:
                                existing_q.is_slain = bool(q.get("is_slain"))
                            # v0.6.0 题干配图：云端旧快照缺 images 键时保留本地配图，不洗掉
                            if "images" in q:
                                cloud_images_json = _images_payload_to_json(q.get("images"))
                                if cloud_images_json is not None:
                                    existing_q.images = cloud_images_json
                            # 错题关联知识点：云端旧快照缺键保留本地；显式给出（含空串）才覆盖
                            if "knowledge_point_id" in q:
                                existing_q.knowledge_point_id = str(
                                    q.get("knowledge_point_id") or ""
                                )
                            existing_q.updated_at = cloud_updated or existing_q.updated_at
                            # 内容变化 → 与 replace/update_question 同口径全量重判该题全部
                            # 作答（v0.5.8 体检 P2）：否则统计正确率与当前答案口径脱钩，
                            # 并与 push 形成「双端互相写回陈旧 passed」的乒乓。
                            # 主观题（essay）为参考答案自查，自评结果不因改参考答案而重判。
                            if (
                                existing_q.qtype != "essay"
                                and (existing_q.answer != old_answer or existing_q.options != old_options)
                            ):
                                atts = (
                                    await db.scalars(
                                        select(BankAttempt).where(BankAttempt.question_id == str(qid))
                                    )
                                ).all()
                                for att in atts:
                                    submitted = [x.strip() for x in att.content.split(",") if x.strip()]
                                    new_passed = judge_answer(
                                        existing_q.qtype, existing_q.answer, submitted
                                    )
                                    if att.passed != new_passed:
                                        att.passed = new_passed
                                        att.updated_at = utcnow_iso()
                                # 仅在云端未随新答案携带新 AI 解析时才清空本地旧解析
                                if not (isinstance(cloud_ai_exp, str) and cloud_ai_exp.strip()):
                                    existing_q.ai_explanation = ""
                        else:
                            seq = int(q.get("seq") or 0)
                            if seq in used_seqs:
                                seq = (max(used_seqs) if used_seqs else 0) + 1
                            used_seqs.add(seq)
                            new_q = BankQuestion(
                                id=qid,
                                bank_id=bid,
                                seq=seq,
                                qtype=q.get("qtype", "single"),
                                title=q.get("title", ""),
                                options=opts_str,
                                answer=q.get("answer", ""),
                                answer_raw=q.get("answer_raw", ""),
                                difficulty=q.get("difficulty", ""),
                                explanation=q.get("explanation") or q.get("analysis", ""),
                                ai_explanation=q.get("ai_explanation", ""),
                                is_favorite=bool(q.get("is_favorite", False)),
                                is_key=bool(q.get("is_key", False)),
                                is_slain=bool(q.get("is_slain", False)),
                                images=_images_payload_to_json(q.get("images")) or "[]",
                                knowledge_point_id=str(q.get("knowledge_point_id") or ""),
                                created_at=q.get("created_at") or utcnow_iso(),
                                updated_at=str(q.get("updated_at") or "") or utcnow_iso(),
                                user_id=q.get("user_id", "local"),
                            )
                            db.add(new_q)
                        counts["questions"] += 1

                    # A2：更新路径 seq 两阶段落位——先全部挪负数暂存位 flush（释放原
                    # seq），再按云端目标落最终值；目标与现存/新插行冲突时改派 max+1
                    #（与新增路径 used_seqs 同口径）
                    if seq_rebinds:
                        for i, (row, _t) in enumerate(seq_rebinds):
                            row.seq = -(i + 1)
                        await db.flush()
                        occupied = {
                            int(s)
                            for s in (
                                await db.scalars(
                                    select(BankQuestion.seq).where(BankQuestion.bank_id == bid)
                                )
                            )
                            if int(s) > 0
                        }
                        for row, target in seq_rebinds:
                            if target not in occupied:
                                row.seq = target
                            else:
                                row.seq = (max(occupied) if occupied else 0) + 1
                            occupied.add(row.seq)
                        await db.flush()

                    # 5. 合并该库作答（FK 安全，v0.5.2 体检 P1 实证）：云端残留已被本地
                    # replace 删除的题目的作答时，直接重插会 FK 失败并整体回滚整个 pull。
                    # 先按本地现存 question_id 集合过滤；本地已有同 id 记录则按字段更新（幂等）。
                    local_qids = set(
                        await db.scalars(
                            select(BankQuestion.id).where(BankQuestion.bank_id == bid)
                        )
                    )
                    for a in attempts_by_bank.get(str(bid), []):
                        aid = a.get("id")
                        qid_a = a.get("question_id")
                        if not aid or qid_a not in local_qids:
                            continue
                        content = a.get("content") or a.get("user_answer") or ""
                        passed = bool(a.get("passed") if "passed" in a else a.get("is_correct", True))
                        is_doubtful = bool(a.get("is_doubtful", False))
                        is_revoked = bool(a.get("is_revoked", False))
                        existing_att = await db.get(BankAttempt, aid, populate_existing=True)
                        if existing_att:
                            # 新者胜（v0.5.8 体检 P1）：云端旧快照不得回退本地较新的撤回
                            # （误触撤回 → pull 先行时曾被整体撤销并固化，正是本条实证场景）。
                            # 空串一律视为最旧（P1-4 同口径）
                            att_updated = str(a.get("updated_at") or "")
                            if att_updated < (existing_att.updated_at or ""):
                                continue
                            existing_att.content = content
                            existing_att.passed = passed
                            existing_att.is_doubtful = is_doubtful
                            existing_att.is_revoked = is_revoked
                            existing_att.updated_at = att_updated or existing_att.updated_at
                        else:
                            db.add(
                                BankAttempt(
                                    id=aid,
                                    bank_id=str(a.get("bank_id") or bid),
                                    question_id=str(qid_a),
                                    content=content,
                                    passed=passed,
                                    is_doubtful=is_doubtful,
                                    is_revoked=is_revoked,
                                    created_at=a.get("created_at") or utcnow_iso(),
                                    updated_at=str(a.get("updated_at") or "") or utcnow_iso(),
                                    user_id=a.get("user_id", "local"),
                                )
                            )
                            counts["attempts"] += 1

                    # 每个 bank 独立提交（v0.5.8 体检 P1）：锁内 commit 才能让
                    # 「按 bank 粒度持锁」真正成立——原实现单大事务 + 锁外统一
                    # commit，SQLite 全局写锁横跨整个 pull，阻塞一切并发写
                    await db.commit()

            # 6. 合并思维导图：持 _mm_lock 锁内合并；云端 root 必须过 normalize_node +
            # sanitize_settings（v0.5.2 体检 P1：此前绕过本地全部写路径的不变量，畸形数据可直落库）
            for m in mindmaps:
                mid = m.get("id")
                if not mid:
                    continue
                root = m.get("root") or m.get("nodes") or {}
                if isinstance(root, list):
                    root = {"id": "root", "title": m.get("title", "根节点"), "children": root}
                settings_val = m.get("settings") or {}
                try:
                    async with _mm_lock(str(mid)):
                        existing_m = await db.get(MindMap, mid)
                        if existing_m:
                            # 新者胜护栏（v0.5.8 全量体检 P1-5）：导图是高频编辑对象，
                            # 无条件整字段覆盖会让 pull 先行时序回退本地新树后经 push 固化。
                            # "" 一律视为最旧（P1-4 同口径）
                            cloud_m_updated = str(m.get("updated_at") or "")
                            if cloud_m_updated < (existing_m.updated_at or ""):
                                counts["mindmaps"] += 1
                                continue
                            existing_m.title = m.get("title", existing_m.title)
                            existing_m.topic = m.get("topic", existing_m.topic)
                            if isinstance(root, dict) and root:
                                existing_m.root = normalize_node(root, existing_m.title)
                            if isinstance(settings_val, dict) and settings_val:
                                existing_m.settings = sanitize_settings(settings_val, existing_m.root)
                            existing_m.updated_at = cloud_m_updated or existing_m.updated_at
                        else:
                            new_m = MindMap(
                                id=mid,
                                title=m.get("title", "新建思维导图"),
                                topic=m.get("topic", ""),
                                root=normalize_node(root, m.get("title", "新建思维导图")) if isinstance(root, dict) and root else {},
                                settings=sanitize_settings(settings_val, root) if isinstance(settings_val, dict) and isinstance(root, dict) and settings_val else {},
                                source=m.get("source", "manual"),
                                course_id=m.get("course_id"),
                                created_at=m.get("created_at") or utcnow_iso(),
                                updated_at=m.get("updated_at") or utcnow_iso(),
                                user_id=m.get("user_id", "local"),
                            )
                            db.add(new_m)
                        counts["mindmaps"] += 1
                        # 锁内独立提交（v0.5.8 体检 P1，同 bank 段口径）
                        await db.commit()
                except Exception as mm_err:
                    logger.warning("丢弃无法归一化的云端思维导图 (id=%s): %s", mid, mm_err)
                    continue

            # 7. 合并学习者画像与认知盲区
            if learner_profile:
                prof = await db.scalar(select(LearnerProfile).where(LearnerProfile.id == "local"))
                data_dict = (
                    learner_profile.get("data")
                    if "data" in learner_profile and isinstance(learner_profile["data"], dict)
                    else learner_profile
                )
                # C1（v0.5.10 体检）：画像域补新者胜护栏——「画像重置」物理清空后的
                # 本地空画像此前被云端旧快照整体复活并固化（pull 先行时序）。
                # 空串一律视为最旧（同 P1-4 口径）；云端较旧时整块跳过（含盲区合并）
                cloud_prof_updated = str(data_dict.get("updated_at") or learner_profile.get("updated_at") or "")
                skip_profile_merge = bool(prof) and cloud_prof_updated < (prof.updated_at or "")
                if prof and not skip_profile_merge:
                    if "background_summary" in data_dict:
                        prof.background_summary = str(data_dict.get("background_summary", ""))
                    if "socratic_mode" in data_dict:
                        prof.socratic_mode = bool(data_dict.get("socratic_mode", True))
                    prof.updated_at = cloud_prof_updated or prof.updated_at
                elif not prof:
                    new_prof = LearnerProfile(
                        id="local",
                        background_summary=str(data_dict.get("background_summary", "")),
                        socratic_mode=bool(data_dict.get("socratic_mode", True)),
                        updated_at=cloud_prof_updated or utcnow_iso(),
                    )
                    db.add(new_prof)

                # 合并认知盲区（复活守卫：本地已 resolve 的盲区不被云端 active 快照回退，
                # v0.5.1 体检遗留；已收到墓碑的行不再按缺即建——C1 同源）。
                # 云端画像较旧（skip_profile_merge）时整块跳过：否则 reset 清空的本地
                # 盲区会被旧快照按缺即建原样重建
                if not skip_profile_merge:
                    misconceptions_list = data_dict.get("misconceptions") or data.get("learner_misconceptions") or []
                    misconceptions_list = [
                        m
                        for m in misconceptions_list
                        if str(m.get("id") or "") not in tombstone_ids
                    ]
                    for m in misconceptions_list:
                        mid = m.get("id")
                        if not mid:
                            continue
                        scope_val = str(m.get("scope") or "general")[:20]
                        topic_val = str(m.get("topic") or "")[:100]
                        tag_val = str(m.get("tag") or "")[:100]
                        existing_m = await db.get(LearnerMisconception, mid)
                        if existing_m is None and topic_val:
                            existing_m = await db.scalar(
                                select(LearnerMisconception).where(
                                    LearnerMisconception.scope == scope_val,
                                    LearnerMisconception.topic == topic_val,
                                    LearnerMisconception.tag == tag_val,
                                )
                            )
                        if existing_m:
                            if topic_val:
                                existing_m.topic = topic_val
                            if tag_val:
                                existing_m.tag = tag_val
                            incoming_ev = str(m.get("evidence") or "")
                            if incoming_ev:
                                existing_m.evidence = incoming_ev
                            incoming_status = str(m.get("status") or "active")
                            if existing_m.status != "resolved":
                                existing_m.status = incoming_status
                                if incoming_status == "resolved" and m.get("resolved_at"):
                                    existing_m.resolved_at = m.get("resolved_at")
                            existing_m.scope = scope_val
                        else:
                            new_m = LearnerMisconception(
                                id=mid,
                                topic=topic_val,
                                tag=tag_val,
                                evidence=str(m.get("evidence") or ""),
                                status=str(m.get("status") or "active"),
                                resolved_at=m.get("resolved_at"),
                                scope=scope_val,
                                source_type=str(m.get("source_type") or "")[:20],
                                source_id=str(m.get("source_id") or "")[:64],
                            )
                            db.add(new_m)

            await db.commit()

        synced_at = data.get("synced_at") or utcnow_iso()
        update_relay_config(last_sync_at=synced_at)
        summary_items = [
            f"课程 {counts['courses']} 个",
            f"文档 {counts['documents']} 篇",
            f"题库 {counts['banks']} 个",
            f"题目 {counts['questions']} 道",
            f"导图 {counts['mindmaps']} 幅",
        ]
        if learner_profile:
            summary_items.append("认知画像已同步")
        summary = "，".join(summary_items)
        logger.info("云端数据拉取并合并成功: %s", summary)
        # issue 13：明确列出未同步项（云端不支持的实体）+ 同步冲突记录
        truncated_note = "课程练习（exercises/exercise_attempts）仅本地保存，云端未同步"
        if conflict_log:
            logger.warning("同步冲突（保留本地待推送修改 %d 条）: %s", len(conflict_log), conflict_log[:20])
        return {
            "ok": True,
            "success": True,
            "message": f"拉取合并成功（{summary}）",
            "synced_at": synced_at,
            "counts": counts,
            "conflicts": conflict_log,
            "unsupported": [
                {"entity": "exercises", "reason": truncated_note},
                {"entity": "exercise_attempts", "reason": truncated_note},
            ],
        }

    except Exception as exc:
        logger.exception("拉取云端数据失败: %s", exc)
        return {
            "ok": False,
            "success": False,
            "message": f"拉取合并失败: {exc}",
        }


async def execute_bi_directional_sync(
    server_url: str | None = None,
    server_token: str | None = None,
) -> dict[str, Any]:
    """执行双向数据同步：先从云端拉取更新合并到本地，再将本地最新数据推向云端。"""
    logger.info("开始执行双向数据同步流程...")
    pull_res = await pull_cloud_data_to_local(server_url=server_url, server_token=server_token)
    if not pull_res.get("success"):
        return pull_res

    push_res = await push_local_data_to_server(server_url=server_url, server_token=server_token)
    pulled_count = (
        sum(pull_res.get("counts", {}).values())
        if isinstance(pull_res.get("counts"), dict)
        else 0
    )
    if not push_res.get("success"):
        return {
            "ok": False,
            "success": False,
            "message": f"双向同步未完成（拉取成功，推送失败: {push_res.get('message', '未知错误')}）",
            "pulled": pull_res,
            "pushed": push_res,
            "pulled_count": pulled_count,
        }

    now_str = utcnow_iso()
    update_relay_config(last_sync_at=now_str)

    pulled_msg = pull_res.get("message", "拉取成功")
    pushed_msg = push_res.get("message", "推送成功")
    unsupported_all = []
    for src in (pull_res.get("unsupported"), push_res.get("unsupported_sync")):
        if isinstance(src, list):
            unsupported_all.extend(src)
    return {
        "ok": True,
        "success": True,
        "message": f"双向同步完成（拉取: {pulled_msg}; 推送: {pushed_msg}）",
        "synced_at": now_str,
        "pulled": pull_res,
        "pushed": push_res,
        "pulled_count": pulled_count,
        "conflicts": pull_res.get("conflicts") or [],
        "unsupported": unsupported_all,
    }

