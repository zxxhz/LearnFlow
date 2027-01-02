"""云端练习、作答、小测、复做与学习时长持久化（批次 3 第一轮）。

全部读写只通过认证租户的 ``learnflow.db`` 会话进行，不触碰 ``relay.db``，
不导入桌面 ``app.*``，不调用代码执行器或旧隧道。
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from learnflow_core.docparser import parse_blocks
from learnflow_core.practice import (
    EXERCISE_CODE,
    EXERCISE_MATH,
    REVISIT_CONSOLIDATED,
    REVISIT_NEED_FIX,
    REVISIT_RESULT_ASSISTED,
    REVISIT_RESULT_FAILED,
    REVISIT_RESULT_INDEPENDENT,
    REVISIT_WAITING,
    SELF_VERIFIED_NONE,
    apply_assist_marker,
    apply_attempt_finished,
    apply_manual_add,
    apply_skip_today,
    parse_day,
)
from server.admin_db import now_iso
from server.course_store import (
    fetch_course,
    fetch_document,
    fetch_sections,
    read_document_markdown,
)
from server.workspace import ServerLearningWorkspace


def local_today() -> date:
    """本地自然日（与桌面 prefs.local_today 同口径；测试可替换）。"""
    return datetime.now().astimezone().date()


def new_id() -> str:
    return uuid.uuid4().hex


def _loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
    except Exception:  # noqa: BLE001
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _int_bool(value: Any) -> bool:
    return bool(int(value or 0))


# ----------------------------------------------------
# DTO 装配（对齐桌面前端 lib/types.ts）
# ----------------------------------------------------
def attempt_out(row: Mapping[str, Any]) -> dict[str, Any]:
    passed = row.get("passed")
    return {
        "id": row["id"],
        "exercise_id": row["exercise_id"],
        "content": row.get("content") or "",
        "status": row.get("status") or "graded",
        "exit_code": row.get("exit_code"),
        "stdout": row.get("stdout") or "",
        "stderr": row.get("stderr") or "",
        "duration_ms": row.get("duration_ms"),
        "passed": None if passed is None else bool(int(passed)),
        "is_doubtful": _int_bool(row.get("is_doubtful")),
        "feedback": row.get("feedback") or "",
        "created_at": row.get("created_at") or "",
    }


def _exercise_base_out(row: Mapping[str, Any]) -> dict[str, Any]:
    hints = _loads(row.get("hints"), [])
    hints = [str(x) for x in hints] if isinstance(hints, list) else []
    raw_tf = _loads(row.get("teaching_files"), [])
    tf: list[dict[str, Any]] = []
    if isinstance(raw_tf, list):
        for it in raw_tf:
            if not isinstance(it, dict) or not it.get("name"):
                continue
            tf.append(
                {
                    "name": str(it.get("name") or ""),
                    "purpose": str(it.get("purpose") or ""),
                    "size": len(str(it.get("content") or "").encode("utf-8")),
                }
            )
    return {
        "id": row["id"],
        "knowledge_point_id": row.get("knowledge_point_id") or "",
        "document_id": row.get("document_id") or "",
        "kind": row.get("kind") or EXERCISE_CODE,
        "title": row.get("title") or "",
        "task_md": row.get("task_md") or "",
        "language": row.get("language") or "",
        "skeleton_code": row.get("skeleton_code") or "",
        "expected_output": row.get("expected_output") or "",
        "reference_answer": row.get("reference_answer") or "",
        "reference_code": row.get("reference_code") or "",
        "options": row.get("options") or "",
        "answer": row.get("answer") or "",
        "quiz_id": row.get("quiz_id") or "",
        "order_index": int(row.get("order_index") or 0),
        "is_hard_bone": _int_bool(row.get("is_hard_bone")),
        "parent_exercise_id": row.get("parent_exercise_id") or "",
        "self_verified": int(row.get("self_verified") or 0),
        "hints": hints,
        "created_at": row.get("created_at") or "",
        "teaching_files": tf,
        "revisit_status": "",
        "revisit_next_date": "",
        "revisit_streak": 0,
        "revisit_interval_days": 0,
        "revisit_done_count": 0,
        "revisit_in_pool": False,
    }


async def attach_meta(
    db: AsyncSession, rows: list[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """附知识点标题、最近一次有效作答、闯关解锁状态、脱敏与复做元数据。"""
    rows = list(rows)
    ex_ids = [str(r["id"]) for r in rows]
    kp_ids = {str(r.get("knowledge_point_id") or "") for r in rows if r.get("knowledge_point_id")}
    kp_titles: dict[str, str] = {}
    if kp_ids:
        placeholders = ",".join(f":kp{i}" for i in range(len(kp_ids)))
        params = {f"kp{i}": kid for i, kid in enumerate(kp_ids)}
        for k in (
            await db.execute(
                text(
                    f"SELECT id, title FROM knowledge_points WHERE id IN ({placeholders})"
                ),
                params,
            )
        ).mappings().all():
            kp_titles[str(k["id"])] = str(k["title"])

    latest: dict[str, Mapping[str, Any]] = {}
    passed_ids: set[str] = set()
    plans: dict[str, Mapping[str, Any]] = {}
    done_counts: dict[str, int] = {}
    if ex_ids:
        placeholders = ",".join(f":ex{i}" for i in range(len(ex_ids)))
        params = {f"ex{i}": eid for i, eid in enumerate(ex_ids)}
        attempt_rows = (
            await db.execute(
                text(
                    f"SELECT * FROM exercise_attempts WHERE exercise_id IN ({placeholders}) "
                    "AND is_revoked = 0 ORDER BY created_at DESC, id DESC"
                ),
                params,
            )
        ).mappings().all()
        for a in attempt_rows:
            eid = str(a["exercise_id"])
            if eid not in latest:
                latest[eid] = a
            if a.get("passed") is not None and int(a.get("passed")) == 1:
                passed_ids.add(eid)
        plan_rows = (
            await db.execute(
                text(
                    f"SELECT * FROM revisit_plans WHERE exercise_id IN ({placeholders})"
                ),
                params,
            )
        ).mappings().all()
        plans = {str(p["exercise_id"]): p for p in plan_rows}
        if plan_rows:
            ev_rows = (
                await db.execute(
                    text(
                        f"SELECT exercise_id, COUNT(*) AS n FROM revisit_events "
                        f"WHERE exercise_id IN ({placeholders}) GROUP BY exercise_id"
                    ),
                    params,
                )
            ).all()
            done_counts = {str(r[0]): int(r[1]) for r in ev_rows}

    unlocked_ids: set[str] = set()
    chains: dict[str, list[Mapping[str, Any]]] = {}
    for e in rows:
        if (
            (e.get("kind") or "") == EXERCISE_CODE
            and not (e.get("quiz_id") or "")
            and not (e.get("parent_exercise_id") or "")
        ):
            chains.setdefault(str(e.get("knowledge_point_id") or ""), []).append(e)
    for chain in chains.values():
        chain.sort(
            key=lambda e: (
                int(e.get("order_index") or 0),
                str(e.get("created_at") or ""),
                str(e["id"]),
            )
        )
        for i, e in enumerate(chain):
            if (
                i == 0
                or str(e["id"]) in passed_ids
                or str(chain[i - 1]["id"]) in passed_ids
                or _int_bool(chain[i - 1].get("is_hard_bone"))
            ):
                unlocked_ids.add(str(e["id"]))

    out: list[dict[str, Any]] = []
    for e in rows:
        o = _exercise_base_out(e)
        eid = str(e["id"])
        o["kp_title"] = kp_titles.get(str(e.get("knowledge_point_id") or ""))
        o["ever_passed"] = eid in passed_ids
        o["unlocked"] = (
            o["kind"] != EXERCISE_CODE
            or bool(o["quiz_id"])
            or bool(o["parent_exercise_id"])
            or eid in unlocked_ids
        )
        latest_row = latest.get(eid)
        o["latest_attempt"] = attempt_out(latest_row) if latest_row is not None else None
        # 防作弊脱敏（与桌面 _attach_meta 一致）
        if o["latest_attempt"] is None:
            o["answer"] = ""
            o["reference_answer"] = ""
            if o["kind"] == EXERCISE_MATH:
                o["expected_output"] = ""
        if o["kind"] == EXERCISE_CODE and not o["ever_passed"]:
            o["reference_code"] = ""
        plan = plans.get(eid)
        if plan is not None:
            o["revisit_status"] = str(plan.get("status") or "")
            o["revisit_next_date"] = str(plan.get("next_date") or "")
            o["revisit_streak"] = int(plan.get("streak") or 0)
            o["revisit_interval_days"] = int(plan.get("interval_days") or 1)
            o["revisit_done_count"] = done_counts.get(eid, 0)
            o["revisit_in_pool"] = plan.get("status") != REVISIT_CONSOLIDATED
        out.append(o)
    return out


# ----------------------------------------------------
# 练习读取
# ----------------------------------------------------
async def fetch_exercise(db: AsyncSession, exercise_id: str) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(text("SELECT * FROM exercises WHERE id = :id"), {"id": exercise_id})
    ).mappings().first()


async def fetch_attempt(db: AsyncSession, attempt_id: str) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM exercise_attempts WHERE id = :id"), {"id": attempt_id}
        )
    ).mappings().first()


async def fetch_knowledge_point(db: AsyncSession, kp_id: str) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM knowledge_points WHERE id = :id"), {"id": kp_id}
        )
    ).mappings().first()


async def list_exercises_for_document(
    db: AsyncSession, document_id: str
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                "SELECT * FROM exercises WHERE document_id = :doc_id AND quiz_id = '' "
                "ORDER BY knowledge_point_id ASC, created_at ASC, id ASC"
            ),
            {"doc_id": document_id},
        )
    ).mappings().all()
    return await attach_meta(db, list(rows))


async def list_wrongbook(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                "WITH ranked AS ("
                "  SELECT a.*, ROW_NUMBER() OVER ("
                "    PARTITION BY a.exercise_id ORDER BY a.created_at DESC, a.id DESC"
                "  ) AS rn FROM exercise_attempts a "
                "  WHERE a.is_revoked = 0 AND COALESCE(a.status, '') != 'unsupported'"
                ") "
                "SELECT e.* FROM ranked r JOIN exercises e ON e.id = r.exercise_id "
                "WHERE r.rn = 1 AND (r.passed = 0 OR r.is_doubtful = 1) "
                "ORDER BY r.created_at DESC LIMIT 200"
            )
        )
    ).mappings().all()
    return await attach_meta(db, list(rows))


async def check_unlocked(db: AsyncSession, exercise: Mapping[str, Any]) -> None:
    """闯关顺序校验：上一关未通过且未标记硬骨头时拒绝提交本关。"""
    if (exercise.get("kind") or "") != EXERCISE_CODE or (exercise.get("quiz_id") or ""):
        return
    if exercise.get("parent_exercise_id"):
        return
    chain = (
        await db.execute(
            text(
                "SELECT * FROM exercises WHERE knowledge_point_id = :kp "
                "AND kind = 'code' AND quiz_id = '' AND parent_exercise_id = '' "
                "ORDER BY order_index ASC, created_at ASC, id ASC"
            ),
            {"kp": exercise.get("knowledge_point_id") or ""},
        )
    ).mappings().all()
    idx = next((i for i, e in enumerate(chain) if str(e["id"]) == str(exercise["id"])), None)
    if idx is None or idx == 0:
        return
    chain_ids = [str(e["id"]) for e in chain[: idx + 1]]
    placeholders = ",".join(f":id{i}" for i in range(len(chain_ids)))
    params = {f"id{i}": eid for i, eid in enumerate(chain_ids)}
    passed = {
        str(r[0])
        for r in (
            await db.execute(
                text(
                    f"SELECT DISTINCT exercise_id FROM exercise_attempts "
                    f"WHERE exercise_id IN ({placeholders}) AND is_revoked = 0 AND passed = 1"
                ),
                params,
            )
        ).all()
    }
    prev = chain[idx - 1]
    if (
        str(prev["id"]) not in passed
        and not _int_bool(prev.get("is_hard_bone"))
        and str(exercise["id"]) not in passed
    ):
        raise PermissionError("先通过上一关（或标记为硬骨头暂存），才能挑战本关")


# ----------------------------------------------------
# 删除辅助
# ----------------------------------------------------
async def purge_revisit_for_exercises(db: AsyncSession, exercise_ids: list[str]) -> None:
    if not exercise_ids:
        return
    for i in range(0, len(exercise_ids), 500):
        chunk = exercise_ids[i : i + 500]
        placeholders = ",".join(f":id{j}" for j in range(len(chunk)))
        params = {f"id{j}": eid for j, eid in enumerate(chunk)}
        await db.execute(
            text(f"DELETE FROM revisit_events WHERE exercise_id IN ({placeholders})"), params
        )
        await db.execute(
            text(f"DELETE FROM revisit_plans WHERE exercise_id IN ({placeholders})"), params
        )


async def delete_exercises_by_ids(db: AsyncSession, exercise_ids: list[str]) -> None:
    if not exercise_ids:
        return
    for i in range(0, len(exercise_ids), 500):
        chunk = exercise_ids[i : i + 500]
        placeholders = ",".join(f":id{j}" for j in range(len(chunk)))
        params = {f"id{j}": eid for j, eid in enumerate(chunk)}
        await db.execute(
            text(f"DELETE FROM exercise_attempts WHERE exercise_id IN ({placeholders})"), params
        )
        await db.execute(
            text(f"DELETE FROM exercises WHERE id IN ({placeholders})"), params
        )
    await purge_revisit_for_exercises(db, exercise_ids)


async def delete_exercise_tree(db: AsyncSession, exercise_id: str) -> bool:
    ex = await fetch_exercise(db, exercise_id)
    if ex is None:
        return False
    child_ids = [
        str(r[0])
        for r in (
            await db.execute(
                text("SELECT id FROM exercises WHERE parent_exercise_id = :id"),
                {"id": exercise_id},
            )
        ).all()
    ]
    await delete_exercises_by_ids(db, [*child_ids, exercise_id])
    return True


async def delete_kp_normal_exercises(db: AsyncSession, kp_id: str) -> None:
    old_ids = [
        str(r[0])
        for r in (
            await db.execute(
                text(
                    "SELECT id FROM exercises WHERE knowledge_point_id = :kp "
                    "AND (quiz_id = '' OR quiz_id IS NULL)"
                ),
                {"kp": kp_id},
            )
        ).all()
    ]
    await delete_exercises_by_ids(db, old_ids)


async def delete_quiz_rows(db: AsyncSession, quiz_id: str) -> None:
    ex_ids = [
        str(r[0])
        for r in (
            await db.execute(
                text("SELECT id FROM exercises WHERE quiz_id = :qid"), {"qid": quiz_id}
            )
        ).all()
    ]
    await delete_exercises_by_ids(db, ex_ids)


# ----------------------------------------------------
# 复做持久化
# ----------------------------------------------------
def _plan_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "exercise_id": row["exercise_id"],
        "document_id": row.get("document_id") or "",
        "knowledge_point_id": row.get("knowledge_point_id") or "",
        "source": row.get("source") or "wrong",
        "status": row.get("status") or REVISIT_WAITING,
        "next_date": row.get("next_date") or "",
        "interval_days": int(row.get("interval_days") or 1),
        "streak": int(row.get("streak") or 0),
        "last_done_date": row.get("last_done_date") or "",
        "skipped_date": row.get("skipped_date") or "",
        "is_manual": _int_bool(row.get("is_manual")),
        "updated_at": row.get("updated_at") or "",
        "created_at": row.get("created_at") or "",
    }


def plan_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": row.get("status") or "",
        "next_date": row.get("next_date") or "",
        "streak": int(row.get("streak") or 0),
        "interval_days": int(row.get("interval_days") or 1),
        "source": row.get("source") or "",
        "last_done_date": row.get("last_done_date") or "",
    }


def event_out(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "day": row.get("day") or "",
        "result": row.get("result") or "",
        "used_hint": _int_bool(row.get("used_hint")),
        "used_answer": _int_bool(row.get("used_answer")),
        "used_history": _int_bool(row.get("used_history")),
        "gap_days": int(row.get("gap_days") or 0),
        "status_after": row.get("status_after") or "",
        "created_at": row.get("created_at") or "",
    }


async def fetch_plan(db: AsyncSession, exercise_id: str) -> Optional[Mapping[str, Any]]:
    return (
        await db.execute(
            text("SELECT * FROM revisit_plans WHERE exercise_id = :eid LIMIT 1"),
            {"eid": exercise_id},
        )
    ).mappings().first()


async def insert_plan(db: AsyncSession, plan: dict[str, Any]) -> dict[str, Any]:
    plan["id"] = plan.get("id") or new_id()
    await db.execute(
        text(
            "INSERT INTO revisit_plans "
            "(id, exercise_id, document_id, knowledge_point_id, source, status, "
            " next_date, interval_days, streak, last_done_date, skipped_date, "
            " is_manual, updated_at, created_at) "
            "VALUES (:id, :exercise_id, :document_id, :knowledge_point_id, :source, :status, "
            "        :next_date, :interval_days, :streak, :last_done_date, :skipped_date, "
            "        :is_manual, :updated_at, :created_at)"
        ),
        {
            **plan,
            "is_manual": 1 if plan.get("is_manual") else 0,
        },
    )
    return plan


async def update_plan(db: AsyncSession, plan: dict[str, Any]) -> None:
    await db.execute(
        text(
            "UPDATE revisit_plans SET document_id = :document_id, "
            "knowledge_point_id = :knowledge_point_id, source = :source, status = :status, "
            "next_date = :next_date, interval_days = :interval_days, streak = :streak, "
            "last_done_date = :last_done_date, skipped_date = :skipped_date, "
            "is_manual = :is_manual, updated_at = :updated_at WHERE id = :id"
        ),
        {**plan, "is_manual": 1 if plan.get("is_manual") else 0},
    )


async def save_plan_state(
    db: AsyncSession, plan: dict[str, Any], *, is_new: bool
) -> dict[str, Any]:
    if is_new or not plan.get("id"):
        return await insert_plan(db, plan)
    await update_plan(db, plan)
    return plan


async def insert_event(
    db: AsyncSession, plan_id: str, event: dict[str, Any], created_at: str
) -> dict[str, Any]:
    event_id = new_id()
    await db.execute(
        text(
            "INSERT INTO revisit_events "
            "(id, plan_id, exercise_id, day, result, used_hint, used_answer, used_history, "
            " content, stdout, stderr, gap_days, status_after, created_at) "
            "VALUES (:id, :plan_id, :exercise_id, :day, :result, :used_hint, :used_answer, "
            "        :used_history, :content, :stdout, :stderr, :gap_days, :status_after, "
            "        :created_at)"
        ),
        {
            "id": event_id,
            "plan_id": plan_id,
            "exercise_id": event["exercise_id"],
            "day": event.get("day") or "",
            "result": event.get("result") or REVISIT_RESULT_FAILED,
            "used_hint": 1 if event.get("used_hint") else 0,
            "used_answer": 1 if event.get("used_answer") else 0,
            "used_history": 1 if event.get("used_history") else 0,
            "content": event.get("content") or "",
            "stdout": event.get("stdout") or "",
            "stderr": event.get("stderr") or "",
            "gap_days": int(event.get("gap_days") or 0),
            "status_after": event.get("status_after") or REVISIT_WAITING,
            "created_at": created_at,
        },
    )
    return {"id": event_id, **event, "created_at": created_at}


async def schedule_after_attempt(
    db: AsyncSession,
    exercise: Mapping[str, Any],
    *,
    passed: bool,
    used_hint: bool,
    used_answer: bool,
    used_history: bool,
    content: str,
    stdout: str,
    stderr: str,
    today: date,
    now: str,
) -> Optional[dict[str, Any]]:
    if exercise.get("quiz_id"):
        return None
    existing_row = await fetch_plan(db, str(exercise["id"]))
    existing = _plan_dict(existing_row) if existing_row is not None else None
    state, event = apply_attempt_finished(
        existing,
        exercise_id=str(exercise["id"]),
        document_id=str(exercise.get("document_id") or ""),
        knowledge_point_id=str(exercise.get("knowledge_point_id") or ""),
        passed=passed,
        assisted=bool(used_hint or used_answer or used_history),
        today=today,
        now_iso=now,
        content=content,
        stdout=stdout,
        stderr=stderr,
        used_hint=used_hint,
        used_answer=used_answer,
        used_history=used_history,
    )
    if state is None:
        return None
    saved = await save_plan_state(db, state, is_new=existing_row is None)
    if event is not None:
        await insert_event(db, str(saved["id"]), event, now)
    return saved


async def record_assist(
    db: AsyncSession,
    exercise: Mapping[str, Any],
    kind: str,
    *,
    today: date,
    now: str,
) -> Optional[dict[str, Any]]:
    if exercise.get("quiz_id"):
        return None
    row = await fetch_plan(db, str(exercise["id"]))
    existing = _plan_dict(row) if row is not None else None
    state = apply_assist_marker(
        existing,
        exercise_id=str(exercise["id"]),
        document_id=str(exercise.get("document_id") or ""),
        knowledge_point_id=str(exercise.get("knowledge_point_id") or ""),
        kind=kind,
        today=today,
        now_iso=now,
    )
    if state is None:
        return None
    return await save_plan_state(db, state, is_new=row is None)


async def add_manual_plan(
    db: AsyncSession, exercise: Mapping[str, Any], *, today: date, now: str
) -> Optional[dict[str, Any]]:
    if exercise.get("quiz_id"):
        return None
    row = await fetch_plan(db, str(exercise["id"]))
    existing = _plan_dict(row) if row is not None else None
    state = apply_manual_add(
        existing,
        exercise_id=str(exercise["id"]),
        document_id=str(exercise.get("document_id") or ""),
        knowledge_point_id=str(exercise.get("knowledge_point_id") or ""),
        today=today,
        now_iso=now,
    )
    return await save_plan_state(db, state, is_new=row is None)


async def skip_today_plan(
    db: AsyncSession, exercise_id: str, *, today: date, now: str
) -> Optional[dict[str, Any]]:
    row = await fetch_plan(db, exercise_id)
    if row is None:
        return None
    plan = _plan_dict(row)
    before = (plan.get("skipped_date"), plan.get("updated_at"))
    state = apply_skip_today(plan, today, now)
    if state is None:
        return None
    if (state.get("skipped_date"), state.get("updated_at")) != before:
        await update_plan(db, state)
    return state


async def revisit_history(
    db: AsyncSession, exercise_id: str, limit: int = 30
) -> dict[str, Any]:
    ev_rows = (
        await db.execute(
            text(
                "SELECT * FROM revisit_events WHERE exercise_id = :eid "
                "ORDER BY created_at DESC, id DESC LIMIT :limit"
            ),
            {"eid": exercise_id, "limit": int(limit)},
        )
    ).mappings().all()
    plan = await fetch_plan(db, exercise_id)
    return {
        "items": [event_out(e) for e in ev_rows],
        "plan": plan_out(plan) if plan is not None else None,
    }


async def revisit_summary(db: AsyncSession, today: date) -> dict[str, int]:
    plans = (
        await db.execute(text("SELECT * FROM revisit_plans"))
    ).mappings().all()
    waiting = need_fix = consolidated = due_today = 0
    for p in plans:
        if p.get("status") == REVISIT_CONSOLIDATED:
            consolidated += 1
            continue
        if p.get("status") == REVISIT_WAITING:
            waiting += 1
        elif p.get("status") == REVISIT_NEED_FIX:
            need_fix += 1
        due_day = parse_day(p.get("next_date"))
        if due_day is not None and due_day <= today:
            due_today += 1
    ev_rows = (
        await db.execute(
            text("SELECT result, COUNT(*) AS n FROM revisit_events GROUP BY result")
        )
    ).all()
    counts = {str(r[0]): int(r[1]) for r in ev_rows}
    return {
        "waiting": waiting,
        "need_fix": need_fix,
        "consolidated": consolidated,
        "due_today": due_today,
        "total_plans": len(plans),
        "events_total": int(sum(counts.values())),
        "independent_pass": counts.get(REVISIT_RESULT_INDEPENDENT, 0),
        "assisted_pass": counts.get(REVISIT_RESULT_ASSISTED, 0),
        "failed": counts.get(REVISIT_RESULT_FAILED, 0),
    }


async def revisit_today(
    db: AsyncSession, today: date, limit: int
) -> dict[str, Any]:
    plans = (
        await db.execute(
            text(
                "SELECT * FROM revisit_plans WHERE status IN ('waiting', 'need_fix')"
            )
        )
    ).mappings().all()
    due: list[Mapping[str, Any]] = []
    today_str = today.isoformat()
    for plan in plans:
        due_day = parse_day(plan.get("next_date"))
        if due_day is None:
            due.append(plan)
        elif due_day <= today and (plan.get("skipped_date") or "") != today_str:
            due.append(plan)
    due.sort(
        key=lambda p: (
            p.get("next_date") or "",
            p.get("last_done_date") or "",
            p.get("created_at") or "",
        )
    )
    picked = due[: max(1, int(limit))]
    ex_ids = [str(p["exercise_id"]) for p in picked]
    exercises: dict[str, Mapping[str, Any]] = {}
    if ex_ids:
        placeholders = ",".join(f":id{i}" for i in range(len(ex_ids)))
        params = {f"id{i}": eid for i, eid in enumerate(ex_ids)}
        for ex in (
            await db.execute(
                text(f"SELECT * FROM exercises WHERE id IN ({placeholders})"), params
            )
        ).mappings().all():
            exercises[str(ex["id"])] = ex
    items: list[dict[str, Any]] = []
    for p in picked:
        ex = exercises.get(str(p["exercise_id"]))
        if ex is None:
            continue
        items.append(
            {
                "exercise_id": str(ex["id"]),
                "document_id": str(ex.get("document_id") or ""),
                "title": str(ex.get("title") or ""),
                "kind": str(ex.get("kind") or ""),
                "language": str(ex.get("language") or ""),
                "status": str(p.get("status") or ""),
                "next_date": str(p.get("next_date") or ""),
                "streak": int(p.get("streak") or 0),
                "interval_days": int(p.get("interval_days") or 1),
                "source": str(p.get("source") or ""),
            }
        )
    return {
        "items": items,
        "due_total": len(due),
        "daily_limit": max(1, int(limit)),
        "remaining": max(0, len(due) - len(items)),
    }


# ----------------------------------------------------
# 学习时长 / 首页「今天」
# ----------------------------------------------------
async def study_ping(db: AsyncSession, seconds: int, today: date) -> dict[str, Any]:
    day = today.isoformat()
    now = now_iso()
    await db.execute(
        text(
            "INSERT INTO study_days (day, seconds, updated_at) VALUES (:day, :seconds, :now) "
            "ON CONFLICT(day) DO UPDATE SET seconds = seconds + excluded.seconds, "
            "updated_at = excluded.updated_at"
        ),
        {"day": day, "seconds": int(seconds), "now": now},
    )
    row = (
        await db.execute(text("SELECT seconds FROM study_days WHERE day = :day"), {"day": day})
    ).first()
    return {"ok": True, "day": day, "seconds": int(row[0]) if row else int(seconds)}


async def study_today(db: AsyncSession, today: date) -> dict[str, Any]:
    day = today.isoformat()
    today_row = (
        await db.execute(text("SELECT seconds FROM study_days WHERE day = :day"), {"day": day})
    ).first()
    today_seconds = int(today_row[0]) if today_row else 0

    # 1) 最近阅读章节：优先真实学习动作（批注 / 有效作答），再回落最近完成章节
    last_read: Optional[dict[str, Any]] = None
    has_read_before = False
    target_doc_id: Optional[str] = None
    candidates: list[tuple[str, str]] = []
    last_ann = (
        await db.execute(
            text("SELECT updated_at, document_id FROM annotations ORDER BY updated_at DESC LIMIT 1")
        )
    ).mappings().first()
    if last_ann and last_ann.get("document_id"):
        candidates.append((str(last_ann.get("updated_at") or ""), str(last_ann["document_id"])))
    last_att = (
        await db.execute(
            text(
                "SELECT a.created_at, e.document_id FROM exercise_attempts a "
                "JOIN exercises e ON e.id = a.exercise_id "
                "WHERE a.is_revoked = 0 ORDER BY a.created_at DESC, a.id DESC LIMIT 1"
            )
        )
    ).mappings().first()
    if last_att and last_att.get("document_id"):
        candidates.append((str(last_att.get("created_at") or ""), str(last_att["document_id"])))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        target_doc_id = candidates[0][1]
        has_read_before = True
    if not target_doc_id:
        last_doc = (
            await db.execute(
                text(
                    "SELECT id FROM documents WHERE status = 'done' "
                    "ORDER BY updated_at DESC LIMIT 1"
                )
            )
        ).first()
        if last_doc:
            target_doc_id = str(last_doc[0])
            has_read_before = False
    if target_doc_id:
        doc = await fetch_document(db, target_doc_id)
        if doc is not None:
            course = await fetch_course(db, str(doc.get("course_id") or ""))
            if course is not None:
                last_read = {
                    "course_id": str(course["id"]),
                    "course_title": str(course.get("title") or ""),
                    "document_id": str(doc["id"]),
                    "chapter_index": int(doc.get("chapter_index") or 0),
                    "chapter_title": str(doc.get("title") or ""),
                    "has_read_before": has_read_before,
                }

    # 2) 硬骨头关卡
    hb_rows = (
        await db.execute(
            text(
                "SELECT id, title, document_id, kind FROM exercises "
                "WHERE is_hard_bone = 1 ORDER BY created_at DESC, id DESC LIMIT 5"
            )
        )
    ).mappings().all()
    hard_bones = [
        {
            "id": str(r["id"]),
            "title": str(r.get("title") or ""),
            "document_id": str(r.get("document_id") or ""),
            "kind": str(r.get("kind") or ""),
        }
        for r in hb_rows
    ]

    # 4) 独立题库待清零错题数（最近一次未撤回作答未通过或存疑）
    bank_wrong_row = (
        await db.execute(
            text(
                "WITH ranked AS ("
                "  SELECT question_id, passed, is_doubtful, ROW_NUMBER() OVER ("
                "    PARTITION BY question_id ORDER BY created_at DESC, id DESC"
                "  ) AS rn FROM bank_attempts WHERE is_revoked = 0"
                ") SELECT COUNT(*) FROM ranked WHERE rn = 1 "
                "AND (passed = 0 OR is_doubtful = 1)"
            )
        )
    ).first()
    bank_wrong_count = int(bank_wrong_row[0] or 0) if bank_wrong_row else 0

    # 3) 待攻坚活跃认知盲区（来自本账号画像）
    from server import profile_store

    active_misconceptions = await profile_store.list_active_misconceptions(db, limit=5)

    revisit_today_data = await revisit_today(db, today, 5)
    revisit_summary_data = await revisit_summary(db, today)
    return {
        "last_read": last_read,
        "hard_bones": hard_bones,
        "active_misconceptions": active_misconceptions,
        "bank_wrong_count": bank_wrong_count,
        "today_read_seconds": today_seconds,
        "revisit_items": revisit_today_data["items"],
        "revisit_summary": revisit_summary_data,
        "revisit_daily_limit": int(revisit_today_data["daily_limit"]),
        "revisit_due_total": int(revisit_today_data["due_total"]),
    }


# ----------------------------------------------------
# 生成内容落库（课程练习 / 小测 / 搭桥题）
# ----------------------------------------------------
def _exercise_insert_params(
    *,
    exercise_id: str,
    kp_id: str,
    document_id: str,
    kind: str,
    title: str,
    task_md: str,
    language: str,
    skeleton_code: str,
    expected_output: str,
    reference_answer: str,
    reference_code: str,
    options: str,
    answer: str,
    quiz_id: str,
    order_index: int,
    hints: str,
    is_hard_bone: bool,
    parent_exercise_id: str,
    self_verified: int,
    teaching_files: str,
    created_at: str,
) -> dict[str, Any]:
    return {
        "id": exercise_id,
        "knowledge_point_id": kp_id,
        "document_id": document_id,
        "kind": kind,
        "title": title[:200],
        "task_md": task_md,
        "language": language,
        "skeleton_code": skeleton_code,
        "expected_output": expected_output,
        "reference_answer": reference_answer,
        "options": options,
        "answer": answer,
        "quiz_id": quiz_id,
        "order_index": int(order_index),
        "hints": hints,
        "reference_code": reference_code,
        "is_hard_bone": 1 if is_hard_bone else 0,
        "parent_exercise_id": parent_exercise_id,
        "self_verified": int(self_verified),
        "teaching_files": teaching_files,
        "created_at": created_at,
    }


async def insert_exercise_row(db: AsyncSession, row: dict[str, Any]) -> dict[str, Any]:
    await db.execute(
        text(
            "INSERT INTO exercises "
            "(id, knowledge_point_id, document_id, kind, title, task_md, language, "
            " skeleton_code, expected_output, reference_answer, options, answer, quiz_id, "
            " order_index, hints, reference_code, is_hard_bone, parent_exercise_id, "
            " self_verified, teaching_files, created_at) "
            "VALUES (:id, :knowledge_point_id, :document_id, :kind, :title, :task_md, "
            "        :language, :skeleton_code, :expected_output, :reference_answer, "
            "        :options, :answer, :quiz_id, :order_index, :hints, :reference_code, "
            "        :is_hard_bone, :parent_exercise_id, :self_verified, :teaching_files, "
            "        :created_at)"
        ),
        row,
    )
    return row


def build_generated_exercise_row(
    item: Any,
    *,
    kp_id: str,
    document_id: str,
    language: str,
    index: int,
    created_at: str,
    quiz_id: str = "",
) -> dict[str, Any]:
    """把通过校验的草稿转为落库行（云端不执行代码自验）。"""
    kind = item.kind
    if kind == EXERCISE_CODE:
        expected_output = item.expected_output
        reference_code = item.reference_code
        ref_answer = ""
        options = ""
        hints = json.dumps(
            [h for h in item.hints if str(h).strip()][:3], ensure_ascii=False
        )
        teaching_files = (
            json.dumps(
                [
                    {
                        "name": f.name,
                        "content": f.content,
                        "purpose": (f.purpose or "")[:80],
                    }
                    for f in item.teaching_files
                ],
                ensure_ascii=False,
            )
            if item.teaching_files
            else "[]"
        )
        lang = item.resolved_language(language)
        skeleton = item.skeleton_code
    elif kind == EXERCISE_MATH:
        expected_output = item.expected_output or item.reference_answer
        reference_code = ""
        ref_answer = item.reference_answer
        options = ""
        hints = json.dumps(
            [h for h in item.hints if str(h).strip()][:3], ensure_ascii=False
        )
        teaching_files = "[]"
        lang = ""
        skeleton = ""
    elif kind == "choice":
        expected_output = ""
        reference_code = ""
        ref_answer = ""
        options = json.dumps(item.options, ensure_ascii=False)
        hints = "[]"
        teaching_files = "[]"
        lang = ""
        skeleton = ""
    elif kind == "fill":
        expected_output = ""
        reference_code = ""
        ref_answer = ""
        options = ""
        hints = "[]"
        teaching_files = "[]"
        lang = ""
        skeleton = ""
    else:  # concept
        expected_output = ""
        reference_code = ""
        ref_answer = item.reference_answer
        options = ""
        hints = "[]"
        teaching_files = "[]"
        lang = ""
        skeleton = ""
    return _exercise_insert_params(
        exercise_id=new_id(),
        kp_id=kp_id,
        document_id=document_id,
        kind=kind,
        title=item.title,
        task_md=item.task,
        language=lang,
        skeleton_code=skeleton,
        expected_output=expected_output,
        reference_answer=ref_answer,
        reference_code=reference_code,
        options=options,
        answer=item.stored_answer(),
        quiz_id=quiz_id,
        order_index=index,
        hints=hints,
        is_hard_bone=False,
        parent_exercise_id="",
        self_verified=SELF_VERIFIED_NONE,
        teaching_files=teaching_files,
        created_at=created_at,
    )


async def replace_kp_exercises(
    db: AsyncSession,
    kp: Mapping[str, Any],
    items: list[Any],
    language: str,
    now: str,
) -> list[Mapping[str, Any]]:
    await delete_kp_normal_exercises(db, str(kp["id"]))
    saved: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        row = build_generated_exercise_row(
            item,
            kp_id=str(kp["id"]),
            document_id=str(kp.get("document_id") or ""),
            language=language,
            index=idx,
            created_at=now,
        )
        saved.append(await insert_exercise_row(db, row))
    return saved


async def replace_bridges(
    db: AsyncSession,
    parent: Mapping[str, Any],
    items: list[Any],
    now: str,
) -> list[Mapping[str, Any]]:
    old_ids = [
        str(r[0])
        for r in (
            await db.execute(
                text("SELECT id FROM exercises WHERE parent_exercise_id = :pid"),
                {"pid": parent["id"]},
            )
        ).all()
    ]
    await delete_exercises_by_ids(db, old_ids)
    saved: list[dict[str, Any]] = []
    for i, item in enumerate(items, 1):
        hints = json.dumps(
            [h for h in item.hints if str(h).strip()][:3], ensure_ascii=False
        )
        row = _exercise_insert_params(
            exercise_id=new_id(),
            kp_id=str(parent.get("knowledge_point_id") or ""),
            document_id=str(parent.get("document_id") or ""),
            kind=EXERCISE_CODE,
            title=item.title.strip() or f"支线搭桥 {i}",
            task_md=item.task.strip(),
            language=item.language or str(parent.get("language") or "") or "python",
            skeleton_code="",
            expected_output=item.expected_output.strip(),
            reference_answer=item.expected_output.strip(),
            reference_code=item.reference_code.strip(),
            options="",
            answer="",
            quiz_id="",
            order_index=int(parent.get("order_index") or 0),
            hints=hints,
            is_hard_bone=False,
            parent_exercise_id=str(parent["id"]),
            self_verified=SELF_VERIFIED_NONE,
            teaching_files="[]",
            created_at=now,
        )
        saved.append(await insert_exercise_row(db, row))
    return saved


async def replace_document_quizzes(
    db: AsyncSession,
    *,
    document: Mapping[str, Any],
    course_id: str,
    kp_ids: list[str],
    items: list[tuple[Any, Mapping[str, Any]]],
    language: str,
    now: str,
) -> dict[str, Any]:
    old_quiz_ids = [
        str(r[0])
        for r in (
            await db.execute(
                text("SELECT id FROM quizzes WHERE document_id = :doc_id"),
                {"doc_id": document["id"]},
            )
        ).all()
    ]
    for qid in old_quiz_ids:
        await delete_quiz_rows(db, qid)
    if old_quiz_ids:
        placeholders = ",".join(f":qid{i}" for i in range(len(old_quiz_ids)))
        params = {f"qid{i}": qid for i, qid in enumerate(old_quiz_ids)}
        await db.execute(text(f"DELETE FROM quizzes WHERE id IN ({placeholders})"), params)
    quiz_id = new_id()
    await db.execute(
        text(
            "INSERT INTO quizzes (id, document_id, course_id, kp_ids, title, created_at) "
            "VALUES (:id, :document_id, :course_id, :kp_ids, :title, :created_at)"
        ),
        {
            "id": quiz_id,
            "document_id": str(document["id"]),
            "course_id": course_id,
            "kp_ids": json.dumps(kp_ids, ensure_ascii=False),
            "title": f"随堂小测 · {document.get('title') or ''}",
            "created_at": now,
        },
    )
    for idx, (item, kp) in enumerate(items):
        row = build_generated_exercise_row(
            item,
            kp_id=str(kp["id"]),
            document_id=str(document["id"]),
            language=language,
            index=0,
            created_at=now,
            quiz_id=quiz_id,
        )
        # 小测题只保存 choice/fill/code 所需字段（对齐桌面 quiz.py）
        row["expected_output"] = (
            row["expected_output"] if item.kind == EXERCISE_CODE else ""
        )
        row["reference_code"] = (
            row["reference_code"] if item.kind == EXERCISE_CODE else ""
        )
        row["reference_answer"] = ""
        row["hints"] = "[]"
        row["teaching_files"] = "[]"
        await insert_exercise_row(db, row)
    quizzes = await list_quizzes(db, str(document["id"]))
    return next((q for q in quizzes if q["id"] == quiz_id), quizzes[0] if quizzes else {})


async def list_quizzes(db: AsyncSession, document_id: str) -> list[dict[str, Any]]:
    quizzes = (
        await db.execute(
            text(
                "SELECT * FROM quizzes WHERE document_id = :doc_id "
                "ORDER BY created_at DESC, id DESC"
            ),
            {"doc_id": document_id},
        )
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for q in quizzes:
        items = (
            await db.execute(
                text(
                    "SELECT * FROM exercises WHERE quiz_id = :qid "
                    "ORDER BY created_at ASC, knowledge_point_id ASC, id ASC"
                ),
                {"qid": q["id"]},
            )
        ).mappings().all()
        attached = await attach_meta(db, list(items))
        correct = sum(
            1
            for e in attached
            if e.get("latest_attempt") and e["latest_attempt"].get("passed") is True
        )
        out.append(
            {
                "id": str(q["id"]),
                "document_id": str(q.get("document_id") or ""),
                "course_id": str(q.get("course_id") or ""),
                "title": str(q.get("title") or ""),
                "kp_ids": _loads(q.get("kp_ids"), []),
                "created_at": str(q.get("created_at") or ""),
                "items": attached,
                "total": len(attached),
                "correct": correct,
            }
        )
    return out


async def load_section_texts(
    workspace: ServerLearningWorkspace,
    db: AsyncSession,
    document: Mapping[str, Any],
    section_ids: list[str],
) -> list[str]:
    if not section_ids:
        return []
    markdown = await read_document_markdown(workspace, db, document)
    blocks = parse_blocks(markdown)
    sections = await fetch_sections(db, str(document["id"]))
    by_id = {str(s["id"]): s for s in sections}
    texts: list[str] = []
    for sid in section_ids:
        sec = by_id.get(str(sid))
        if sec is None:
            continue
        order = int(sec.get("order_index") or 0)
        if 0 <= order < len(blocks):
            text_ = blocks[order].text
        else:
            text_ = str(sec.get("text_excerpt") or "")
        if text_:
            texts.append(text_)
    return texts


async def kp_context(
    workspace: ServerLearningWorkspace,
    db: AsyncSession,
    kp: Mapping[str, Any],
) -> tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]], list[str]]:
    doc = await fetch_document(db, str(kp.get("document_id") or ""))
    if doc is None:
        return None, None, []
    course = await fetch_course(db, str(doc.get("course_id") or ""))
    section_ids = _loads(kp.get("section_ids"), [])
    section_ids = [str(x) for x in section_ids] if isinstance(section_ids, list) else []
    texts = await load_section_texts(workspace, db, doc, section_ids)
    return doc, course, texts


async def get_preferences(db: AsyncSession) -> dict[str, Any]:
    row = (
        await db.execute(
            text("SELECT value FROM tenant_settings WHERE key = 'preferences'")
        )
    ).first()
    if row is None:
        return {}
    return _loads(row[0], {})


__all__ = [
    "add_manual_plan",
    "attach_meta",
    "attempt_out",
    "build_generated_exercise_row",
    "check_unlocked",
    "delete_exercise_tree",
    "delete_kp_normal_exercises",
    "delete_quiz_rows",
    "event_out",
    "fetch_attempt",
    "fetch_exercise",
    "fetch_knowledge_point",
    "fetch_plan",
    "get_preferences",
    "insert_event",
    "insert_exercise_row",
    "insert_plan",
    "kp_context",
    "list_exercises_for_document",
    "list_quizzes",
    "list_wrongbook",
    "load_section_texts",
    "local_today",
    "new_id",
    "plan_out",
    "purge_revisit_for_exercises",
    "record_assist",
    "replace_bridges",
    "replace_document_quizzes",
    "replace_kp_exercises",
    "revisit_history",
    "revisit_summary",
    "revisit_today",
    "save_plan_state",
    "schedule_after_attempt",
    "skip_today_plan",
    "study_ping",
    "study_today",
    "update_plan",
]
