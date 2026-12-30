"""题库课程（BankCourse）服务层：多章节组织、跨章节聚合统计、抽轮与删除级联。

设计要点：
- `QuestionBank.bank_course_id` 与 `BankCourse.linked_course_id` 均为普通字符串列，不建外键，
  避免学习课程/题库课程删除与跨端同步 FK 冲突。
- 课程汇总准确度 `accuracy` 按 `sum(correct_attempts) / sum(total_attempts) * 100` 计算，
  绝不对各章节百分比取平均；`new_count` 跨章节按 `_question_dedup_key` 去重，与
  `draw_round_multi(mode="new")` 同口径。
"""
from __future__ import annotations

import random

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import read_snapshot
from app.models.bank import (
    QUESTION_ESSAY,
    BankAttempt,
    BankCourse,
    BankQuestion,
    QuestionBank,
)
from app.models.base import utcnow_iso
from app.models.course import Course
from app.services import bank as bank_service


def _empty_stats() -> dict:
    return {
        "question_count": 0,
        "answered": 0,
        "new_count": 0,
        "attempts": 0,
        "correct": 0,
        "accuracy": 0,
        "wrong_count": 0,
        "today_wrong_count": 0,
        "by_type": {},
        "mastered_count": 0,
        "key_count": 0,
        "favorite_count": 0,
        "slain_count": 0,
    }


async def normalize_bank_course_id(db: AsyncSession, bank_course_id: str) -> str:
    """校验题库课程存在；空串表示独立题库；不存在抛 ValueError。"""
    cid = (bank_course_id or "").strip()[:32]
    if not cid:
        return ""
    course = await db.get(BankCourse, cid)
    if course is None:
        raise ValueError("题库课程不存在或已被删除")
    return cid


async def normalize_linked_course_id(db: AsyncSession, linked_course_id: str) -> str:
    """校验关联的学习课程存在；空串表示不关联；不存在抛 ValueError。"""
    cid = (linked_course_id or "").strip()[:32]
    if not cid:
        return ""
    course = await db.get(Course, cid)
    if course is None:
        raise ValueError("关联的学习课程不存在或已被删除")
    return cid


async def list_linked_course_options(db: AsyncSession) -> list[dict]:
    """所有可关联的学习课程（跳过 archived）。"""
    rows = (
        await db.execute(
            select(Course.id, Course.title, Course.status)
            .where(Course.status != "archived")
            .order_by(Course.title, Course.id)
        )
    ).all()
    return [
        {
            "course_id": str(r.id),
            "course_title": r.title or "",
            "status": r.status or "",
        }
        for r in rows
    ]


async def next_chapter_order(db: AsyncSession, bank_course_id: str) -> int:
    if not bank_course_id:
        return 0
    max_order = await db.scalar(
        select(func.coalesce(func.max(QuestionBank.chapter_order), 0)).where(
            QuestionBank.bank_course_id == bank_course_id
        )
    )
    return int(max_order or 0) + 1


async def resolve_bank_course_names(
    db: AsyncSession, course_ids: list[str]
) -> dict[str, str]:
    ids = list({str(x) for x in course_ids if x})
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(BankCourse.id, BankCourse.name).where(BankCourse.id.in_(ids))
        )
    ).all()
    return {str(r.id): (r.name or "") for r in rows}


async def resolve_linked_course_titles(
    db: AsyncSession, linked_ids: list[str]
) -> dict[str, str]:
    ids = list({str(x) for x in linked_ids if x})
    if not ids:
        return {}
    rows = (
        await db.execute(select(Course.id, Course.title).where(Course.id.in_(ids)))
    ).all()
    return {str(r.id): (r.title or "") for r in rows}


async def latest_attempts_multi(
    db: AsyncSession, bank_ids: list[str]
) -> dict[str, BankAttempt]:
    """多个题库每题最近一次未撤回作答（created_at 升序遍历，后者覆盖）。"""
    ids = [str(x) for x in bank_ids if x]
    if not ids:
        return {}
    attempts = (
        await db.scalars(
            select(BankAttempt)
            .where(BankAttempt.bank_id.in_(ids), BankAttempt.is_revoked.is_(False))
            .order_by(BankAttempt.created_at)
        )
    ).all()
    latest: dict[str, BankAttempt] = {}
    for a in attempts:
        latest[a.question_id] = a
    return latest


async def mastered_question_ids_multi(
    db: AsyncSession, bank_ids: list[str], threshold: int | None = None
) -> set[str]:
    """多个题库已掌握题目 id：最近连续 threshold 次未撤回且未存疑通过。"""
    ids = [str(x) for x in bank_ids if x]
    if not ids:
        return set()
    if threshold is None:
        threshold = await bank_service.get_mastery_threshold(db)
    rows = (
        await db.execute(
            select(
                BankAttempt.question_id,
                BankAttempt.passed,
                BankAttempt.is_doubtful,
            )
            .where(BankAttempt.bank_id.in_(ids), BankAttempt.is_revoked.is_(False))
            .order_by(BankAttempt.created_at.desc(), BankAttempt.id.desc())
        )
    ).all()
    return bank_service._mastered_from_attempts(  # noqa: SLF001
        [(str(r[0]), bool(r[1]) and not bool(r[2])) for r in rows], threshold
    )


async def wrong_question_ids_multi(
    db: AsyncSession, bank_ids: list[str]
) -> list[str]:
    """多个题库的错题池：最近一次未撤回作答未通过或存疑。"""
    latest = await latest_attempts_multi(db, bank_ids)
    return [
        qid
        for qid, a in latest.items()
        if (not a.passed) or getattr(a, "is_doubtful", False)
    ]


async def course_stats(db: AsyncSession, bank_ids: list[str]) -> dict:
    """跨多个题库的精确汇总统计（WAL 快照一致口径）。"""
    ids = list({str(x) for x in bank_ids if x})
    if not ids:
        return _empty_stats()
    async with read_snapshot(db):
        return await _course_stats_snapshot(db, ids)


async def _course_stats_snapshot(db: AsyncSession, bank_ids: list[str]) -> dict:
    if not bank_ids:
        return _empty_stats()
    from app.services.prefs import local_date_of, local_today, parse_dt

    today = local_today()
    threshold = await bank_service.get_mastery_threshold(db)

    totals = (
        await db.execute(
            select(
                func.count().label("n"),
                func.sum(case((BankAttempt.passed.is_(True), 1), else_=0)).label("ok"),
            ).where(
                BankAttempt.bank_id.in_(bank_ids),
                BankAttempt.is_revoked.is_(False),
            )
        )
    ).one()
    total_attempts = int(totals.n or 0)
    correct_attempts = int(totals.ok or 0)

    rn = func.row_number().over(
        partition_by=BankAttempt.question_id,
        order_by=BankAttempt.created_at.desc(),
    ).label("rn")
    ranked = (
        select(
            BankAttempt.question_id.label("qid"),
            BankAttempt.passed.label("ok"),
            BankAttempt.is_doubtful.label("is_doubtful"),
            BankAttempt.created_at.label("created_at"),
            rn,
        )
        .where(
            BankAttempt.bank_id.in_(bank_ids),
            BankAttempt.is_revoked.is_(False),
        )
        .subquery()
    )
    latest_rows = (
        await db.execute(
            select(ranked.c.qid, ranked.c.ok, ranked.c.is_doubtful, ranked.c.created_at).where(
                ranked.c.rn == 1
            )
        )
    ).all()
    latest_by_q = {
        str(r.qid): (bool(r.ok), bool(r.is_doubtful), r.created_at) for r in latest_rows
    }

    q_rows = (
        await db.execute(
            select(
                BankQuestion.id.label("qid"),
                BankQuestion.qtype.label("qtype"),
                BankQuestion.title.label("title"),
                BankQuestion.options.label("options"),
                BankQuestion.answer.label("answer"),
                BankQuestion.is_key.label("is_key"),
                BankQuestion.is_favorite.label("is_favorite"),
                BankQuestion.is_slain.label("is_slain"),
            ).where(BankQuestion.bank_id.in_(bank_ids))
        )
    ).all()

    mastered_ids = await mastered_question_ids_multi(db, bank_ids, threshold)

    question_count = len(q_rows)
    answered = 0
    correct_latest = 0
    wrong_count = 0
    today_wrong_count = 0
    mastered_count = 0
    key_count = 0
    favorite_count = 0
    slain_count = 0
    by_type: dict[str, dict] = {}
    for r in q_rows:
        qid = str(r.qid)
        slot = by_type.setdefault(r.qtype, {"total": 0, "wrong": 0})
        slot["total"] += 1
        if qid in latest_by_q:
            answered += 1
            ok, doubt, created_at = latest_by_q[qid]
            if (not ok) or doubt:
                wrong_count += 1
                slot["wrong"] += 1
                created = parse_dt(created_at) if created_at else None
                if created is not None and local_date_of(created) == today:
                    today_wrong_count += 1
            else:
                correct_latest += 1
        if qid in mastered_ids:
            mastered_count += 1
        if bool(r.is_key):
            key_count += 1
        if bool(r.is_favorite):
            favorite_count += 1
        if bool(r.is_slain):
            slain_count += 1

    new_count = question_count
    if q_rows and latest_by_q:
        fp_by_id = {str(r.qid): bank_service._question_dedup_key(r) for r in q_rows}  # noqa: SLF001
        answered_fp = {fp_by_id[qid] for qid in latest_by_q if qid in fp_by_id}
        new_count = len({key for key in fp_by_id.values() if key not in answered_fp})

    return {
        "question_count": question_count,
        "answered": answered,
        "new_count": new_count,
        "attempts": total_attempts,
        "correct": correct_latest,
        "accuracy": round(correct_attempts / total_attempts * 100, 1)
        if total_attempts
        else 0,
        "wrong_count": wrong_count,
        "today_wrong_count": today_wrong_count,
        "by_type": by_type,
        "mastered_count": mastered_count,
        "key_count": key_count,
        "favorite_count": favorite_count,
        "slain_count": slain_count,
    }


async def bulk_course_stats(
    db: AsyncSession, banks_by_course: dict[str, list[str]]
) -> dict[str, dict]:
    """批量计算多个题库课程的汇总统计（固定 4 条查询，消除 N+1）。"""
    out = {cid: _empty_stats() for cid in banks_by_course}
    all_bank_ids = list({bid for bids in banks_by_course.values() for bid in bids if bid})
    if not all_bank_ids:
        return out

    course_by_bank: dict[str, str] = {}
    for cid, bids in banks_by_course.items():
        for bid in bids:
            course_by_bank[str(bid)] = cid

    from app.services.prefs import local_date_of, local_today, parse_dt

    today = local_today()
    threshold = await bank_service.get_mastery_threshold(db)

    totals = (
        await db.execute(
            select(
                BankAttempt.bank_id.label("bid"),
                func.count().label("n"),
                func.sum(case((BankAttempt.passed.is_(True), 1), else_=0)).label("ok"),
            )
            .where(
                BankAttempt.bank_id.in_(all_bank_ids),
                BankAttempt.is_revoked.is_(False),
            )
            .group_by(BankAttempt.bank_id)
        )
    ).all()
    attempts_by_course: dict[str, list[int]] = {}
    for r in totals:
        cid = course_by_bank.get(str(r.bid))
        if not cid:
            continue
        pair = attempts_by_course.setdefault(cid, [0, 0])
        pair[0] += int(r.n or 0)
        pair[1] += int(r.ok or 0)

    rn = func.row_number().over(
        partition_by=BankAttempt.question_id,
        order_by=BankAttempt.created_at.desc(),
    ).label("rn")
    ranked = (
        select(
            BankAttempt.bank_id.label("bid"),
            BankAttempt.question_id.label("qid"),
            BankAttempt.passed.label("ok"),
            BankAttempt.is_doubtful.label("is_doubtful"),
            BankAttempt.created_at.label("created_at"),
            rn,
        )
        .where(
            BankAttempt.bank_id.in_(all_bank_ids),
            BankAttempt.is_revoked.is_(False),
        )
        .subquery()
    )
    latest_rows = (
        await db.execute(
            select(
                ranked.c.bid,
                ranked.c.qid,
                ranked.c.ok,
                ranked.c.is_doubtful,
                ranked.c.created_at,
            ).where(ranked.c.rn == 1)
        )
    ).all()
    latest_by_course: dict[str, dict[str, tuple[bool, bool, str]]] = {}
    for r in latest_rows:
        cid = course_by_bank.get(str(r.bid))
        if cid:
            latest_by_course.setdefault(cid, {})[str(r.qid)] = (
                bool(r.ok),
                bool(r.is_doubtful),
                r.created_at or "",
            )

    q_rows = (
        await db.execute(
            select(
                BankQuestion.bank_id.label("bid"),
                BankQuestion.id.label("qid"),
                BankQuestion.qtype.label("qtype"),
                BankQuestion.title.label("title"),
                BankQuestion.options.label("options"),
                BankQuestion.answer.label("answer"),
                BankQuestion.is_key.label("is_key"),
                BankQuestion.is_favorite.label("is_favorite"),
                BankQuestion.is_slain.label("is_slain"),
            ).where(BankQuestion.bank_id.in_(all_bank_ids))
        )
    ).all()
    qs_by_course: dict[str, list] = {}
    for r in q_rows:
        cid = course_by_bank.get(str(r.bid))
        if cid:
            qs_by_course.setdefault(cid, []).append(r)

    mastery_rows = (
        await db.execute(
            select(
                BankAttempt.bank_id,
                BankAttempt.question_id,
                BankAttempt.passed,
                BankAttempt.is_doubtful,
            )
            .where(
                BankAttempt.bank_id.in_(all_bank_ids),
                BankAttempt.is_revoked.is_(False),
            )
            .order_by(BankAttempt.created_at.desc(), BankAttempt.id.desc())
        )
    ).all()
    mastery_by_course: dict[str, list[tuple[str, bool]]] = {}
    for r in mastery_rows:
        cid = course_by_bank.get(str(r.bank_id))
        if cid:
            mastery_by_course.setdefault(cid, []).append(
                (str(r.question_id), bool(r.passed) and not bool(r.is_doubtful))
            )

    for cid, stats in out.items():
        qs = qs_by_course.get(cid, [])
        latest = latest_by_course.get(cid, {})
        mastered_ids = bank_service._mastered_from_attempts(  # noqa: SLF001
            mastery_by_course.get(cid, []), threshold
        )
        total_att, ok_att = attempts_by_course.get(cid, [0, 0])
        stats["question_count"] = len(qs)
        stats["answered"] = len(latest)
        stats["attempts"] = total_att
        stats["accuracy"] = round(ok_att / total_att * 100, 1) if total_att else 0
        by_type: dict[str, dict] = {}
        wrong_count = 0
        today_wrong_count = 0
        correct_latest = 0
        for r in qs:
            qid = str(r.qid)
            slot = by_type.setdefault(r.qtype, {"total": 0, "wrong": 0})
            slot["total"] += 1
            if qid in latest:
                ok, doubt, created_at = latest[qid]
                if (not ok) or doubt:
                    wrong_count += 1
                    slot["wrong"] += 1
                    created = parse_dt(created_at) if created_at else None
                    if created is not None and local_date_of(created) == today:
                        today_wrong_count += 1
                else:
                    correct_latest += 1
        stats["wrong_count"] = wrong_count
        stats["today_wrong_count"] = today_wrong_count
        stats["correct"] = correct_latest
        stats["by_type"] = by_type
        stats["mastered_count"] = sum(1 for r in qs if str(r.qid) in mastered_ids)
        stats["key_count"] = sum(1 for r in qs if bool(r.is_key))
        stats["favorite_count"] = sum(1 for r in qs if bool(r.is_favorite))
        stats["slain_count"] = sum(1 for r in qs if bool(r.is_slain))

        new_count = len(qs)
        if qs and latest:
            fp_by_id = {str(r.qid): bank_service._question_dedup_key(r) for r in qs}  # noqa: SLF001
            answered_fp = {fp_by_id[qid] for qid in latest if qid in fp_by_id}
            new_count = len({key for key in fp_by_id.values() if key not in answered_fp})
        stats["new_count"] = new_count
    return out


async def draw_round_multi(
    db: AsyncSession, bank_ids: list[str], mode: str, size: int
) -> tuple[list[BankQuestion], int]:
    """跨多个章节题库抽一轮题（保持章节顺序与 seq 去重基准）。"""
    ids = [str(x) for x in bank_ids if x]
    if not ids:
        return [], 0
    async with read_snapshot(db):
        bank_order = {bid: i for i, bid in enumerate(ids)}
        raw_questions = list(
            (
                await db.scalars(
                    select(BankQuestion)
                    .where(BankQuestion.bank_id.in_(ids))
                    .order_by(BankQuestion.seq)
                )
            ).all()
        )
        all_questions = sorted(
            raw_questions, key=lambda q: (bank_order.get(q.bank_id, 999999), q.seq)
        )
        # 非背题模式默认过滤缺答案客观题（无法判分；背题/编辑/AI 补答案仍可见）
        if mode != "recite":
            all_questions = [q for q in all_questions if bank_service._has_answer_for_drill(q)]  # noqa: SLF001

        if mode == "wrong":
            wrong_id_set = set(await wrong_question_ids_multi(db, ids))
            candidates = [q for q in all_questions if q.id in wrong_id_set]
            unique_candidates = bank_service._dedup_question_list(candidates)  # noqa: SLF001
        elif mode == "today_wrong":
            from app.services.prefs import local_date_of, local_today, parse_dt

            today = local_today()
            latest = await latest_attempts_multi(db, ids)
            today_wrong_ids = set()
            for qid, att in latest.items():
                if att.passed and not getattr(att, "is_doubtful", False):
                    continue
                created = parse_dt(att.created_at) if att.created_at else None
                if created is not None and local_date_of(created) == today:
                    today_wrong_ids.add(qid)
            candidates = [q for q in all_questions if q.id in today_wrong_ids]
            unique_candidates = bank_service._dedup_question_list(candidates)  # noqa: SLF001
        elif mode == "new":
            latest = await latest_attempts_multi(db, ids)
            attempted_ids = set(latest.keys())
            attempted_keys = {
                bank_service._question_dedup_key(q)  # noqa: SLF001
                for q in all_questions
                if q.id in attempted_ids
            }
            candidates = [
                q
                for q in all_questions
                if q.id not in attempted_ids
                and bank_service._question_dedup_key(q) not in attempted_keys  # noqa: SLF001
            ]
            unique_candidates = bank_service._dedup_question_list(candidates)  # noqa: SLF001
        elif mode == "essay":
            candidates = [q for q in all_questions if q.qtype == QUESTION_ESSAY]
            unique_candidates = bank_service._dedup_question_list(candidates)  # noqa: SLF001
        else:
            unique_candidates = bank_service._dedup_question_list(all_questions)  # noqa: SLF001

        pool_size = len(unique_candidates)
        if not unique_candidates:
            return [], 0
        if size and pool_size > size:
            picked = random.sample(unique_candidates, size)
        else:
            picked = list(unique_candidates)
            random.shuffle(picked)
        return picked, pool_size


async def reorder_course_chapters(
    db: AsyncSession, course_id: str, bank_ids: list[str]
) -> None:
    """按传入顺序重排课内章节（未列出的现有章节顺延在后），刷新 updated_at。"""
    chapters = list(
        (
            await db.scalars(
                select(QuestionBank)
                .where(QuestionBank.bank_course_id == course_id)
                .order_by(QuestionBank.chapter_order, QuestionBank.created_at)
            )
        ).all()
    )
    by_id = {b.id: b for b in chapters}
    seen: set[str] = set()
    ordered: list[QuestionBank] = []
    for bid in bank_ids:
        s = str(bid or "").strip()
        if s in by_id and s not in seen:
            seen.add(s)
            ordered.append(by_id[s])
    for b in chapters:
        if b.id not in seen:
            ordered.append(b)
    now = utcnow_iso()
    for idx, b in enumerate(ordered, start=1):
        if b.chapter_order != idx:
            b.chapter_order = idx
            b.updated_at = now
    await db.commit()


async def reorder_bank_list(
    db: AsyncSession,
    items: list[dict],
    course_chapters: dict[str, list[str]] | None = None,
) -> None:
    """批量重排顶层题库列表（课程与未归入课程的题库混排）及课程内章节顺序。"""
    courses = list((await db.scalars(select(BankCourse))).all())
    all_banks = list((await db.scalars(select(QuestionBank))).all())
    course_by_id = {c.id: c for c in courses}
    standalone_banks = [
        b
        for b in all_banks
        if not (b.bank_course_id or "") or (b.bank_course_id or "") not in course_by_id
    ]
    now = utcnow_iso()

    if items:
        top_map: dict[tuple[str, str], BankCourse | QuestionBank] = {
            ("course", c.id): c for c in courses
        }
        for b in standalone_banks:
            top_map[("bank", b.id)] = b

        seen_top: set[tuple[str, str]] = set()
        ordered_top: list[BankCourse | QuestionBank] = []
        for it in items:
            kind = str(it.get("kind") or "").strip()
            oid = str(it.get("id") or "").strip()
            key = (kind, oid)
            if key in top_map and key not in seen_top:
                seen_top.add(key)
                ordered_top.append(top_map[key])

        remaining = [obj for key, obj in top_map.items() if key not in seen_top]
        remaining.sort(key=lambda o: o.created_at or "", reverse=True)
        remaining.sort(key=lambda o: int(getattr(o, "sort_order", 0) or 0))
        ordered_top.extend(remaining)

        for idx, obj in enumerate(ordered_top, start=1):
            if int(getattr(obj, "sort_order", 0) or 0) != idx:
                obj.sort_order = idx
                obj.updated_at = now

    if course_chapters:
        for cid, bank_ids in course_chapters.items():
            if cid not in course_by_id:
                continue
            ch_list = [b for b in all_banks if (b.bank_course_id or "") == cid]
            ch_list.sort(key=lambda b: (int(b.chapter_order or 0), b.created_at or ""))
            by_id = {b.id: b for b in ch_list}
            seen_ch: set[str] = set()
            ordered_ch: list[QuestionBank] = []
            for bid in bank_ids:
                s = str(bid or "").strip()
                if s in by_id and s not in seen_ch:
                    seen_ch.add(s)
                    ordered_ch.append(by_id[s])
            for b in ch_list:
                if b.id not in seen_ch:
                    ordered_ch.append(b)
            for idx, b in enumerate(ordered_ch, start=1):
                if int(b.chapter_order or 0) != idx:
                    b.chapter_order = idx
                    b.updated_at = now

    await db.commit()


async def delete_bank_course(
    db: AsyncSession, course: BankCourse, delete_banks: bool = False
) -> None:
    """删除题库课程：默认保留下属章节题库（转为独立题库），delete_banks=True 时级联删除。"""
    course_id = course.id
    children = list(
        (
            await db.scalars(
                select(QuestionBank).where(QuestionBank.bank_course_id == course_id)
            )
        ).all()
    )
    if delete_banks:
        for b in children:
            await bank_service.delete_bank(db, b)
    else:
        if children:
            await db.execute(
                update(QuestionBank)
                .where(QuestionBank.bank_course_id == course_id)
                .values(bank_course_id="", chapter_order=0, sort_order=0, updated_at=utcnow_iso())
            )
    await bank_service._record_tombstones(db, "bank_course", [course_id])  # noqa: SLF001
    fresh = await db.get(BankCourse, course_id, populate_existing=True)
    if fresh is not None:
        await db.delete(fresh)
    await db.commit()
