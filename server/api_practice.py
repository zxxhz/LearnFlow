"""云端课程练习、小测、复做与 study/today 路由（批次 3 第一轮）。

全部数据写入认证租户的 ``learnflow.db``；模型调用经 ``ModelCaller`` 写入
``model_attempts``；不导入桌面后端、不调用代码执行器、不触碰旧隧道或 ``relay.db``。
代码关在云端不执行，提交时明确判为未通过并提示限制，绝不自动算通过。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from learnflow_core.practice import (
    ATTEMPT_GRADED,
    BridgeExercisesOutput,
    ConceptGrade,
    EXERCISE_CHOICE,
    EXERCISE_CODE,
    EXERCISE_FILL,
    EXERCISE_MATH,
    ExerciseDraftSet,
    ExerciseGenerateRequest,
    ExerciseSubmitRequest,
    MAX_TEACHING_TOTAL_BYTES,
    QuizGenerateRequest,
    REVISIT_CONSOLIDATED,
    WEB_CODE_UNSUPPORTED_FEEDBACK,
    WEB_CODE_UNSUPPORTED_STATUS,
    check_math_equality,
    grade_choice,
    grade_fill,
)
from learnflow_core.prompt import render_prompt

from server.admin_db import now_iso
from server.api_courses import _request_id
from server.api_generation import (
    _clear_idempotency,
    _error_json,
    _model_error_response,
    _peek_cached_idempotent,
)
from server.course_store import (
    canonical_digest,
    detect_course_discipline,
    fetch_course,
    fetch_document,
    get_idempotency,
    insert_idempotency_placeholder,
    update_idempotency,
)
from server.model_client import ModelCaller, ModelError
from server import practice_store
from server.practice_store import (
    add_manual_plan,
    attach_meta,
    attempt_out,
    check_unlocked,
    delete_exercise_tree,
    delete_quiz_rows,
    fetch_attempt,
    fetch_exercise,
    fetch_knowledge_point,
    get_preferences,
    kp_context,
    list_exercises_for_document,
    list_quizzes,
    list_wrongbook,
    new_id,
    record_assist,
    replace_bridges,
    replace_document_quizzes,
    replace_kp_exercises,
    revisit_history,
    revisit_summary,
    revisit_today,
    schedule_after_attempt,
    skip_today_plan,
    study_ping,
    study_today,
)
from server.tenant_config import (
    ModelConfigError,
    load_llm_runtime_config,
)
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_practice")

router = APIRouter(tags=["practice"])


def local_today():
    """本地自然日；经 practice_store 间接调用，便于测试统一替换日期。"""
    return practice_store.local_today()


# ----------------------------------------------------
# 幂等持久化辅助
# ----------------------------------------------------
async def _reserve_idempotent(
    workspace: Any, operation: str, request_id: Optional[str], digest: str
) -> Optional[JSONResponse]:
    """模型调用前先占位，避免并发同键请求重复调用上游模型。"""
    if not request_id:
        return None
    async with workspace.session() as db:
        await db.execute(text("BEGIN IMMEDIATE"))
        existing = await get_idempotency(db, operation, request_id)
        if existing is not None:
            await db.rollback()
            if existing["input_digest"] != digest:
                raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
            if not existing["response_json"]:
                raise HTTPException(status_code=409, detail="相同请求 ID 正在处理中，请稍后重试")
            return JSONResponse(
                json.loads(existing["response_json"]),
                status_code=int(existing["status_code"] or 200),
            )
        await insert_idempotency_placeholder(db, operation, request_id, digest)
        await db.commit()
    return None


async def _persist_idempotent(
    workspace: Any,
    *,
    operation: str,
    request_id: Optional[str],
    digest: str,
    action: Callable[[Any], Any],
) -> JSONResponse:
    """短事务内执行写操作并按 (operation, request_id) 缓存成功结果。"""
    attempts = 0
    while True:
        attempts += 1
        try:
            async with workspace.session() as db:
                await db.execute(text("BEGIN IMMEDIATE"))
                if request_id:
                    existing = await get_idempotency(db, operation, request_id)
                    if existing is not None:
                        if existing["input_digest"] != digest:
                            await db.rollback()
                            raise HTTPException(status_code=409, detail="请求 ID 已用于不同参数")
                        if existing["response_json"]:
                            await db.rollback()
                            return JSONResponse(
                                json.loads(existing["response_json"]),
                                status_code=int(existing["status_code"] or 200),
                            )
                    else:
                        await insert_idempotency_placeholder(
                            db, operation, request_id, digest
                        )
                try:
                    result = await action(db)
                    if len(result) == 3:
                        payload, status_code, rollback_cleanup = result
                    else:
                        payload, status_code = result
                        rollback_cleanup = None
                    if request_id and 200 <= int(status_code) < 300:
                        await update_idempotency(
                            db,
                            operation,
                            request_id,
                            status_code=int(status_code),
                            response_json=json.dumps(payload, ensure_ascii=False),
                        )
                    elif request_id:
                        await db.execute(
                            text(
                                "DELETE FROM idempotency_keys WHERE operation = :op "
                                "AND request_id = :rid AND response_json = ''"
                            ),
                            {"op": operation, "rid": request_id},
                        )
                    await db.commit()
                    return JSONResponse(payload, status_code=int(status_code))
                except HTTPException:
                    await db.rollback()
                    raise
                except Exception:
                    await db.rollback()
                    raise
        except HTTPException:
            raise
        except OperationalError as exc:
            msg = str(exc).lower()
            if attempts < 3 and ("locked" in msg or "busy" in msg):
                await asyncio.sleep(0.05 * attempts)
                continue
            logger.warning("云端练习写操作失败：%s", operation, exc_info=True)
            raise HTTPException(status_code=503, detail="学习库暂时繁忙，请稍后重试") from exc


def _validate_client_id(raw: Optional[str], label: str) -> Optional[str]:
    if raw is None:
        return None
    value = str(raw).strip()
    if not value:
        return None
    if len(value) > 200 or any(ord(ch) < 32 for ch in value):
        raise HTTPException(status_code=400, detail=f"{label} 无效")
    return value


def _model_caller(
    workspace: Any,
    config: Any,
    *,
    operation: str,
    chapter_index: int = 0,
) -> ModelCaller:
    return ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=new_id(),
        step_id=new_id(),
        config=config,
        chapter_index=chapter_index,
        operation=operation,
        round=1,
    )


def _discipline_guidance(discipline: str, language: str) -> str:
    if discipline == "math":
        return (
            "本课程为数理逻辑类课程。关卡设计以数学化简与计算关（kind = 'math'，"
            "支持 SymPy 代数等价判题）为主，辅以公式填空题（kind = 'fill'）或"
            "单选题（kind = 'choice'）。严禁生成需要编写运行代码的编程代码关。"
        )
    if discipline == "theory":
        return (
            "本课程为理论概念类课程。关卡设计为递进式概念自测关：包含辨析单选题"
            "（kind = 'choice'）、关键概念填空题（kind = 'fill'）与场景短答题"
            "（kind = 'concept'，要求用自己的话作答1-2句）。严禁生成编程代码关。"
        )
    return f"本课程为编程开发类课程。关卡全部设计为从零手写的代码关（kind = 'code'），编程语言固定为 {language}。"


# ----------------------------------------------------
# 课程练习
# ----------------------------------------------------
@router.post("/api/exercises/generate")
async def generate_exercises(body: ExerciseGenerateRequest, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "knowledge_point_id": body.knowledge_point_id,
            "language": body.language,
            "count": body.count,
        }
    )
    operation = "exercises.generate"
    cached = await _peek_cached_idempotent(workspace, operation, request_id, digest)
    if cached is not None:
        return cached
    # 先校验资源归属（跨账号/缺失返回 404），再检查模型配置
    async with workspace.session() as db:
        kp = await fetch_knowledge_point(db, body.knowledge_point_id)
        if kp is None:
            raise HTTPException(status_code=404, detail="知识点不存在")
        doc, course, texts = await kp_context(workspace, db, kp)
        if doc is None:
            raise HTTPException(status_code=404, detail="知识点所属章节不存在")
        prefs = await get_preferences(db)
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    reserved = await _reserve_idempotent(workspace, operation, request_id, digest)
    if reserved is not None:
        return reserved

    try:
        count = int(body.count or 0)
        if count <= 0:
            count = max(1, min(4, int(prefs.get("exercises_per_kp", 3) or 3)))
        discipline = detect_course_discipline(
            str((course or {}).get("topic") or ""),
            str((course or {}).get("title") or ""),
        )
        system = render_prompt(
            "exercise_gen",
            COURSE_TOPIC=str((course or {}).get("topic") or ""),
            COURSE_TITLE=str((course or {}).get("title") or ""),
            KP_TITLE=str(kp.get("title") or ""),
            KP_SUMMARY=str(kp.get("summary") or "（无摘要）"),
            SECTION_TEXTS="\n\n".join(texts) or "（无教材原文）",
            LANGUAGE=body.language,
            COUNT=str(count),
            DISCIPLINE_GUIDANCE=_discipline_guidance(discipline, body.language),
        )
        caller = _model_caller(workspace, config, operation="exercise_generate")
        drafts = await caller.call_json(
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": "请根据上述教材原文与知识点要求，设计并生成关卡，严格以 JSON 格式输出。",
                },
            ],
            ExerciseDraftSet.model_validate,
            max_retries=2,
            temperature=0.2,
        )
        verified = []
        for item in drafts.exercises:
            if not item.is_complete():
                logger.warning(
                    "skip incomplete exercise draft: kind=%s title=%s",
                    item.kind,
                    item.title,
                )
                continue
            if item.kind == EXERCISE_CODE:
                total_tf = sum(
                    len(tf.content.encode("utf-8")) for tf in (item.teaching_files or [])
                )
                if total_tf > MAX_TEACHING_TOTAL_BYTES:
                    logger.warning(
                        "exercise draft dropped: teaching_files exceed 1MB title=%s",
                        item.title,
                    )
                    continue
                # 云端不执行代码，不做沙箱自验；self_verified 保持未验证
            verified.append(item)
        if not verified:
            raise HTTPException(status_code=400, detail="生成的练习题均未通过落库前校验，请重试")

        async def action(db):
            kp_now = await fetch_knowledge_point(db, body.knowledge_point_id)
            if kp_now is None:
                raise HTTPException(status_code=404, detail="知识点不存在")
            rows = await replace_kp_exercises(
                db, kp_now, verified, body.language, now_iso()
            )
            out = await attach_meta(db, rows)
            return out, 200

        try:
            return await _persist_idempotent(
                workspace,
                operation=operation,
                request_id=request_id,
                digest=digest,
                action=action,
            )
        except Exception:
            await _clear_idempotency(workspace, operation, request_id)
            raise
    except HTTPException:
        await _clear_idempotency(workspace, operation, request_id)
        raise
    except ModelError as exc:
        await _clear_idempotency(workspace, operation, request_id)
        return _error_json(exc.http_status, exc.code, exc.message)
    except Exception:
        await _clear_idempotency(workspace, operation, request_id)
        raise


@router.get("/api/exercises")
async def list_exercises(document_id: str = Query(...)):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        if await fetch_document(db, document_id) is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        return await list_exercises_for_document(db, document_id)


@router.get("/api/exercises/wrongbook")
async def wrongbook():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await list_wrongbook(db)


async def _grade_submission(
    workspace: Any,
    exercise_id: str,
    body: ExerciseSubmitRequest,
) -> dict[str, Any]:
    """判定一次作答；返回尝试字段（不落库）。模型异常向上抛。"""
    async with workspace.session() as db:
        exercise = await fetch_exercise(db, exercise_id)
        if exercise is None:
            raise HTTPException(status_code=404, detail="练习题不存在")
        try:
            await check_unlocked(db, exercise)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        kp = await fetch_knowledge_point(db, str(exercise.get("knowledge_point_id") or ""))
        kp_texts: list[str] = []
        kp_doc = None
        if kp is not None:
            kp_doc, _course, kp_texts = await kp_context(workspace, db, kp)
        exercise_snapshot = dict(exercise)
        kp_snapshot = dict(kp) if kp is not None else None

    kind = str(exercise_snapshot.get("kind") or EXERCISE_CODE)
    content = body.content
    passed: Optional[bool]
    status = ATTEMPT_GRADED
    exit_code: Optional[int] = None
    stdout = ""
    stderr = ""
    duration_ms: Optional[int] = None
    feedback = ""
    if kind == EXERCISE_CODE:
        # 网页端不执行代码：不能自动算通过，也不能转发节点执行
        passed = False
        status = WEB_CODE_UNSUPPORTED_STATUS
        feedback = WEB_CODE_UNSUPPORTED_FEEDBACK
    elif kind == EXERCISE_CHOICE:
        passed, feedback = grade_choice(
            content, str(exercise_snapshot.get("answer") or ""),
            str(exercise_snapshot.get("options") or ""),
        )
    elif kind == EXERCISE_FILL:
        passed, feedback = grade_fill(content, str(exercise_snapshot.get("answer") or ""))
    elif kind == EXERCISE_MATH:
        ref = (
            str(exercise_snapshot.get("expected_output") or "")
            or str(exercise_snapshot.get("answer") or "")
            or str(exercise_snapshot.get("reference_answer") or "")
        )
        try:
            passed = await asyncio.wait_for(
                asyncio.to_thread(check_math_equality, content, ref), timeout=8.0
            )
        except asyncio.TimeoutError:
            passed = False
        feedback = "" if passed else f"结果与参考目标（{ref}）代数不等价，请检查推导。"
    else:
        # 概念题：云端模型评分（经 ModelCaller 记录 attempt）
        config = await load_llm_runtime_config(workspace, scene="chat")
        system = render_prompt(
            "exercise_grade",
            KP_TITLE=str((kp_snapshot or {}).get("title") or ""),
            KP_SUMMARY=str((kp_snapshot or {}).get("summary") or "（无摘要）"),
            SECTION_TEXTS="\n\n".join(kp_texts) or "（无教材原文）",
            TASK=str(exercise_snapshot.get("task_md") or ""),
            REFERENCE_ANSWER=str(exercise_snapshot.get("reference_answer") or ""),
            LEARNER_ANSWER=content,
        )
        caller = _model_caller(workspace, config, operation="exercise_grade")
        grade = await caller.call_json(
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": f"请对学员的作答进行评分与指导分析：\n{content}",
                },
            ],
            ConceptGrade.model_validate,
            max_retries=2,
            temperature=0.2,
        )
        score = max(0, min(100, int(grade.score)))
        passed = score >= 60
        feedback = f"（{score} 分）{grade.feedback}".strip()

    return {
        "status": status,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "duration_ms": duration_ms,
        "passed": passed,
        "feedback": feedback,
    }


@router.post("/api/exercises/{exercise_id}/submit")
async def submit_exercise(
    exercise_id: str, body: ExerciseSubmitRequest, request: Request
):
    request_id = _validate_client_id(_request_id(request), "请求 ID")
    if not request_id:
        request_id = _validate_client_id(body.request_id, "请求 ID")
    attempt_id = _validate_client_id(body.attempt_id, "attempt_id")
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "exercise_id": exercise_id,
            "content": body.content,
            "is_doubtful": body.is_doubtful,
            "used_hint": body.used_hint,
            "used_answer": body.used_answer,
            "used_history": body.used_history,
            "revisit_mode": body.revisit_mode,
            "attempt_id": attempt_id,
        }
    )
    operation = "exercises.submit"
    if attempt_id and not request_id:
        # 先占用客户端作答 ID，避免并发重试重复调用评分模型。
        operation = "exercises.submit.attempt"
        request_id = attempt_id
    cached = await _peek_cached_idempotent(workspace, operation, request_id, digest)
    if cached is not None:
        return cached
    if attempt_id:
        async with workspace.session() as db:
            existing = await fetch_attempt(db, attempt_id)
        if existing is not None:
            if str(existing["exercise_id"]) != exercise_id or existing["content"] != body.content:
                raise HTTPException(status_code=409, detail="attempt_id 已用于其他题目或答案")
            return attempt_out(existing)

    reserved = await _reserve_idempotent(workspace, operation, request_id, digest)
    if reserved is not None:
        return reserved

    try:
        try:
            graded = await _grade_submission(workspace, exercise_id, body)
        except ModelConfigError as exc:
            await _clear_idempotency(workspace, operation, request_id)
            return _model_error_response(exc)
        except ModelError as exc:
            await _clear_idempotency(workspace, operation, request_id)
            return _error_json(exc.http_status, exc.code, exc.message)

        async def action(db):
            if attempt_id:
                existing = await fetch_attempt(db, attempt_id)
                if existing is not None:
                    if str(existing["exercise_id"]) != exercise_id or existing["content"] != body.content:
                        raise HTTPException(status_code=409, detail="attempt_id 已用于其他题目或答案")
                    return attempt_out(existing), 200
            exercise = await fetch_exercise(db, exercise_id)
            if exercise is None:
                raise HTTPException(status_code=404, detail="练习题不存在")
            today = local_today()
            now = now_iso()
            att_id = attempt_id or new_id()
            passed_val = graded["passed"]
            await db.execute(
                text(
                    "INSERT INTO exercise_attempts "
                    "(id, exercise_id, content, status, exit_code, stdout, stderr, "
                    " duration_ms, passed, is_doubtful, feedback, created_at, is_revoked, "
                    " updated_at) "
                    "VALUES (:id, :exercise_id, :content, :status, :exit_code, :stdout, "
                    "        :stderr, :duration_ms, :passed, :is_doubtful, :feedback, "
                    "        :created_at, 0, :updated_at)"
                ),
                {
                    "id": att_id,
                    "exercise_id": exercise_id,
                    "content": body.content,
                    "status": graded["status"],
                    "exit_code": graded["exit_code"],
                    "stdout": graded["stdout"],
                    "stderr": graded["stderr"],
                    "duration_ms": graded["duration_ms"],
                    "passed": None if passed_val is None else (1 if passed_val else 0),
                    "is_doubtful": 1 if body.is_doubtful else 0,
                    "feedback": graded["feedback"],
                    "created_at": now,
                    "updated_at": now,
                },
            )
            row = await fetch_attempt(db, att_id)
            if graded["status"] != WEB_CODE_UNSUPPORTED_STATUS:
                await schedule_after_attempt(
                    db,
                    exercise,
                    passed=bool(passed_val),
                    used_hint=body.used_hint,
                    used_answer=body.used_answer,
                    used_history=body.used_history,
                    content=body.content,
                    stdout=graded["stdout"],
                    stderr=graded["stderr"],
                    today=today,
                    now=now,
                )
            if bool(passed_val) and not body.is_doubtful:
                from server import profile_store

                await profile_store.auto_resolve_for_source(
                    db, profile_store.MISCONCEPTION_SOURCE_EXERCISE, exercise_id
                )
            return attempt_out(row), 200

        try:
            return await _persist_idempotent(
                workspace,
                operation=operation,
                request_id=request_id,
                digest=digest,
                action=action,
            )
        except Exception:
            await _clear_idempotency(workspace, operation, request_id)
            raise
    except HTTPException:
        await _clear_idempotency(workspace, operation, request_id)
        raise
    except Exception:
        await _clear_idempotency(workspace, operation, request_id)
        raise


@router.post("/api/exercises/{exercise_id}/hard-bone")
async def toggle_hard_bone(exercise_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"exercise_id": exercise_id})
    operation = "exercises.hard_bone"

    async def action(db):
        exercise = await fetch_exercise(db, exercise_id)
        if exercise is None:
            raise HTTPException(status_code=404, detail="练习题不存在")
        new_val = 0 if int(exercise.get("is_hard_bone") or 0) else 1
        await db.execute(
            text("UPDATE exercises SET is_hard_bone = :v WHERE id = :id"),
            {"v": new_val, "id": exercise_id},
        )
        return {"ok": True, "is_hard_bone": bool(new_val)}, 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/exercises/{exercise_id}/bridge")
async def generate_bridge(exercise_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"exercise_id": exercise_id})
    operation = "exercises.bridge"
    cached = await _peek_cached_idempotent(workspace, operation, request_id, digest)
    if cached is not None:
        return cached
    async with workspace.session() as db:
        exercise = await fetch_exercise(db, exercise_id)
        if exercise is None:
            raise HTTPException(status_code=404, detail="练习题不存在")
        ex_snapshot = dict(exercise)
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    reserved = await _reserve_idempotent(workspace, operation, request_id, digest)
    if reserved is not None:
        return reserved
    try:
        prompt = render_prompt(
            "exercise_bridge",
            TITLE=str(ex_snapshot.get("title") or ""),
            LANGUAGE=str(ex_snapshot.get("language") or "python"),
            TASK=str(ex_snapshot.get("task_md") or ""),
            EXPECTED_OUTPUT=str(ex_snapshot.get("expected_output") or ""),
            REFERENCE_CODE=str(
                ex_snapshot.get("reference_code") or ex_snapshot.get("skeleton_code") or ""
            ),
        )
        caller = _model_caller(workspace, config, operation="exercise_bridge")
        result = await caller.call_json(
            [
                {"role": "system", "content": prompt},
                {
                    "role": "user",
                    "content": "请针对这道难题的核心卡点，拆解并输出 1-2 道微小支线搭桥代码关：",
                },
            ],
            BridgeExercisesOutput.model_validate,
            max_retries=2,
            temperature=0.2,
        )
        verified = [
            item
            for item in result.bridge_exercises
            if item.task.strip() and item.expected_output.strip()
        ]
        if not verified:
            raise HTTPException(status_code=400, detail="生成的搭桥小题均不完整，请重试")

        async def action(db):
            parent = await fetch_exercise(db, exercise_id)
            if parent is None:
                raise HTTPException(status_code=404, detail="练习题不存在")
            rows = await replace_bridges(db, parent, verified, now_iso())
            out = await attach_meta(db, rows)
            return out, 200

        try:
            return await _persist_idempotent(
                workspace,
                operation=operation,
                request_id=request_id,
                digest=digest,
                action=action,
            )
        except Exception:
            await _clear_idempotency(workspace, operation, request_id)
            raise
    except HTTPException:
        await _clear_idempotency(workspace, operation, request_id)
        raise
    except ModelError as exc:
        await _clear_idempotency(workspace, operation, request_id)
        return _error_json(exc.http_status, exc.code, exc.message)
    except Exception:
        await _clear_idempotency(workspace, operation, request_id)
        raise


@router.delete("/api/exercises/{exercise_id}")
async def remove_exercise(exercise_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"exercise_id": exercise_id})
    operation = "exercises.delete"

    async def action(db):
        ok = await delete_exercise_tree(db, exercise_id)
        if not ok:
            raise HTTPException(status_code=404, detail="练习题不存在")
        return {"ok": True}, 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


async def _revoke_attempt(
    exercise_id: Optional[str], attempt_id: str, request: Request
) -> JSONResponse:
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"exercise_id": exercise_id or "", "attempt_id": attempt_id})
    operation = "exercises.attempts.revoke"

    async def action(db):
        att = await fetch_attempt(db, attempt_id)
        if att is None or int(att.get("is_revoked") or 0):
            raise HTTPException(status_code=404, detail="作答记录不存在或已撤回")
        if exercise_id and str(att["exercise_id"]) != exercise_id:
            raise HTTPException(status_code=404, detail="作答记录不存在或已撤回")
        ex_id = str(att["exercise_id"])
        latest = (
            await db.execute(
                text(
                    "SELECT id FROM exercise_attempts WHERE exercise_id = :eid "
                    "AND is_revoked = 0 ORDER BY created_at DESC, id DESC LIMIT 1"
                ),
                {"eid": ex_id},
            )
        ).first()
        if latest is None or str(latest[0]) != attempt_id:
            raise HTTPException(status_code=409, detail="只能撤回本题最近一次作答")
        await db.execute(
            text(
                "UPDATE exercise_attempts SET is_revoked = 1, updated_at = :now WHERE id = :id"
            ),
            {"now": now_iso(), "id": attempt_id},
        )
        return {"ok": True, "exercise_id": ex_id, "attempt_id": attempt_id}, 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/exercises/{exercise_id}/attempts/{attempt_id}/revoke")
async def revoke_exercise_attempt(
    exercise_id: str, attempt_id: str, request: Request
):
    return await _revoke_attempt(exercise_id, attempt_id, request)


@router.post("/api/exercises/attempts/{attempt_id}/revoke")
async def revoke_exercise_attempt_by_id(attempt_id: str, request: Request):
    return await _revoke_attempt(None, attempt_id, request)


@router.delete("/api/exercises/{exercise_id}/attempts/{attempt_id}")
async def delete_exercise_attempt(exercise_id: str, attempt_id: str, request: Request):
    return await _revoke_attempt(exercise_id, attempt_id, request)


# ----------------------------------------------------
# 随堂小测
# ----------------------------------------------------
@router.post("/api/quizzes/generate")
async def generate_quiz(body: QuizGenerateRequest, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "document_id": body.document_id,
            "kp_ids": body.kp_ids,
            "language": body.language,
            "per_kp": body.per_kp,
        }
    )
    operation = "quizzes.generate"
    cached = await _peek_cached_idempotent(workspace, operation, request_id, digest)
    if cached is not None:
        return cached
    # 先校验文档与知识点归属（跨账号/缺失返回 404），再检查模型配置
    async with workspace.session() as db:
        document = await fetch_document(db, body.document_id)
        if document is None:
            raise HTTPException(status_code=404, detail="章节不存在")
        kps = []
        for kid in body.kp_ids:
            kp = await fetch_knowledge_point(db, kid)
            if kp is None or str(kp.get("document_id") or "") != body.document_id:
                raise HTTPException(status_code=404, detail="知识点不属于该章节")
            kps.append(dict(kp))
        course = await fetch_course(db, str(document.get("course_id") or ""))
        kp_blocks = []
        for i, kp in enumerate(kps):
            _doc, _course, texts = await kp_context(workspace, db, kp)
            joined = "\n\n".join(texts) or str(kp.get("summary") or "（无教材原文）")
            kp_blocks.append(
                f"### 知识点 {i + 1}：{kp.get('title') or ''}\n"
                f"摘要：{kp.get('summary') or '（无摘要）'}\n"
                f"教材原文：\n{joined[:1200]}"
            )
        course_snapshot = dict(course) if course is not None else {}
    try:
        config = await load_llm_runtime_config(workspace, scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    reserved = await _reserve_idempotent(workspace, operation, request_id, digest)
    if reserved is not None:
        return reserved
    try:
        discipline = detect_course_discipline(
            str(course_snapshot.get("topic") or ""),
            str(course_snapshot.get("title") or ""),
        )
        effective_language = body.language if discipline == "coding" else "无（非编程课）"
        total = len(kps) * body.per_kp
        system = render_prompt(
            "quiz_gen",
            COURSE_TOPIC=str(course_snapshot.get("topic") or ""),
            COURSE_TITLE=str(course_snapshot.get("title") or ""),
            KP_BLOCKS="\n\n".join(kp_blocks),
            KP_TITLES="、".join(str(k.get("title") or "") for k in kps),
            LANGUAGE=effective_language,
            TOTAL=str(total),
        )
        caller = _model_caller(workspace, config, operation="quiz_generate")
        drafts = await caller.call_json(
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": "请根据上述课程内容与要求生成随堂小测题目，严格以 JSON 格式输出。",
                },
            ],
            ExerciseDraftSet.model_validate,
            max_retries=2,
            temperature=0.2,
        )
        verified_items: list[tuple[Any, dict[str, Any]]] = []
        for item in drafts.exercises:
            if item.kind not in (EXERCISE_CHOICE, EXERCISE_FILL, EXERCISE_CODE):
                continue
            if discipline != "coding" and item.kind == EXERCISE_CODE:
                continue
            if not item.is_complete():
                continue
            if item.kp_index >= 1:
                kp_idx = min(item.kp_index, len(kps)) - 1
            else:
                kp_idx = len(verified_items) % len(kps)
            verified_items.append((item, kps[kp_idx]))
        if not verified_items:
            raise HTTPException(status_code=400, detail="生成的小测题不完整，请重试")

        async def action(db):
            doc_now = await fetch_document(db, body.document_id)
            if doc_now is None:
                raise HTTPException(status_code=404, detail="章节不存在")
            payload = await replace_document_quizzes(
                db,
                document=doc_now,
                course_id=str(doc_now.get("course_id") or ""),
                kp_ids=body.kp_ids,
                items=verified_items,
                language=body.language,
                now=now_iso(),
            )
            return payload, 200

        try:
            return await _persist_idempotent(
                workspace,
                operation=operation,
                request_id=request_id,
                digest=digest,
                action=action,
            )
        except Exception:
            await _clear_idempotency(workspace, operation, request_id)
            raise
    except HTTPException:
        await _clear_idempotency(workspace, operation, request_id)
        raise
    except ModelError as exc:
        await _clear_idempotency(workspace, operation, request_id)
        return _error_json(exc.http_status, exc.code, exc.message)
    except Exception:
        await _clear_idempotency(workspace, operation, request_id)
        raise


@router.get("/api/quizzes")
async def get_quizzes(document_id: str = Query(...)):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        if await fetch_document(db, document_id) is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        return await list_quizzes(db, document_id)


@router.delete("/api/quizzes/{quiz_id}")
async def remove_quiz(quiz_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"quiz_id": quiz_id})
    operation = "quizzes.delete"

    async def action(db):
        row = (
            await db.execute(
                text("SELECT id FROM quizzes WHERE id = :id"), {"id": quiz_id}
            )
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="小测不存在")
        await delete_quiz_rows(db, quiz_id)
        await db.execute(text("DELETE FROM quizzes WHERE id = :id"), {"id": quiz_id})
        return {"ok": True}, 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


# ----------------------------------------------------
# 复做
# ----------------------------------------------------
class AssistBody(BaseModel):
    kind: str


@router.post("/api/revisit/exercises/{exercise_id}/assist")
async def revisit_assist(exercise_id: str, body: AssistBody, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"exercise_id": exercise_id, "kind": body.kind})
    operation = "revisit.assist"

    async def action(db):
        exercise = await fetch_exercise(db, exercise_id)
        if exercise is None:
            raise HTTPException(status_code=404, detail="练习题不存在")
        if body.kind not in ("hint", "answer", "favorite"):
            raise HTTPException(status_code=400, detail="不支持的辅助类型")
        plan = await record_assist(
            db, exercise, body.kind, today=local_today(), now=now_iso()
        )
        if plan is None:
            return {"ok": True, "in_pool": False}, 200
        return {
            "ok": True,
            "in_pool": plan.get("status") != REVISIT_CONSOLIDATED,
            "status": plan.get("status") or "",
            "next_date": plan.get("next_date") or "",
        }, 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/revisit/exercises/{exercise_id}/add")
async def revisit_add(exercise_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"exercise_id": exercise_id})
    operation = "revisit.add"

    async def action(db):
        exercise = await fetch_exercise(db, exercise_id)
        if exercise is None:
            raise HTTPException(status_code=404, detail="练习题不存在")
        plan = await add_manual_plan(
            db, exercise, today=local_today(), now=now_iso()
        )
        return {
            "ok": True,
            "status": (plan or {}).get("status") or "waiting",
            "next_date": (plan or {}).get("next_date") or "",
        }, 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.post("/api/revisit/exercises/{exercise_id}/skip")
async def revisit_skip(exercise_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"exercise_id": exercise_id})
    operation = "revisit.skip"

    async def action(db):
        plan = await skip_today_plan(
            db, exercise_id, today=local_today(), now=now_iso()
        )
        if plan is None:
            raise HTTPException(status_code=404, detail="该关卡未入复做池")
        return {"ok": True, "skipped_date": plan.get("skipped_date") or ""}, 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.get("/api/revisit/exercises/{exercise_id}/history")
async def revisit_exercise_history(exercise_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        if await fetch_exercise(db, exercise_id) is None:
            raise HTTPException(status_code=404, detail="练习题不存在")
        return await revisit_history(db, exercise_id)


@router.get("/api/revisit/summary")
async def revisit_memory_summary():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await revisit_summary(db, local_today())


@router.get("/api/revisit/today")
async def revisit_today_list(limit: int = 5):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await revisit_today(db, local_today(), max(1, min(50, int(limit))))


# ----------------------------------------------------
# 学习时长与首页「今天」
# ----------------------------------------------------
class StudyPingIn(BaseModel):
    seconds: int

    @field_validator("seconds")
    @classmethod
    def _clamp(cls, v: int) -> int:
        if v <= 0 or v > 120:
            raise ValueError("seconds 须在 1~120 之间")
        return int(v)


@router.post("/api/study/ping")
async def study_heartbeat(body: StudyPingIn, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"seconds": body.seconds})
    operation = "study.ping"

    async def action(db):
        return await study_ping(db, body.seconds, local_today()), 200

    return await _persist_idempotent(
        workspace,
        operation=operation,
        request_id=request_id,
        digest=digest,
        action=action,
    )


@router.get("/api/study/today")
async def study_today_hub():
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        return await study_today(db, local_today())


__all__ = ["router"]
