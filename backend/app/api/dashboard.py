from datetime import datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import Integer, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models import (
    BankAttempt,
    BankQuestion,
    Course,
    Document,
    Exercise,
    ExerciseAttempt,
    KnowledgePoint,
    LLMUsage,
    Message,
    QuestionBank,
    StudyDay,
)
from app.models.base import utcnow_iso
from app.schemas.dashboard import (
    BankHeatmapDay,
    BankHeatmapOut,
    BankTodayWrong,
    DashboardSummary,
    LLMUsageSummary,
    SceneUsage,
    StudyDayOut,
    UsageByModel,
    UsageDailyDay,
    UsageDailyOut,
    WeakPoint,
)
from app.services.prefs import local_date_of, local_today, parse_dt
from app.services.usage_stats import USAGE_COST_NOTE, estimate_cost

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/summary", response_model=DashboardSummary)
async def summary(db: AsyncSession = Depends(get_db)):
    # 章节进度按 course_id 聚合（SQL COUNT/GROUP BY 替代把全部文档拉入内存再过滤）
    total_rows = (
        await db.execute(
            select(Document.course_id, func.count().label("total")).group_by(Document.course_id)
        )
    ).all()
    doc_totals = {r.course_id: int(r.total) for r in total_rows}

    done_rows = (
        await db.execute(
            select(Document.course_id, func.count().label("done"))
            .where(Document.status == "done")
            .group_by(Document.course_id)
        )
    ).all()
    doc_done = {r.course_id: int(r.done) for r in done_rows}

    courses = (
        await db.scalars(select(Course).where(Course.status != "archived").order_by(Course.updated_at.desc()))
    ).all()
    course_items = []
    for c in courses:
        course_items.append(
            {
                "id": c.id,
                "title": c.title,
                "status": c.status,
                "done_chapters": doc_done.get(c.id, 0),
                "total_chapters": doc_totals.get(c.id, 0),
                "updated_at": c.updated_at,
            }
        )

    # 薄弱知识点：闯关练习通过率（最近一次作答）+ 失败题数，全部在 SQL 内聚合：
    # 最近一次作答窗口函数 → outer join 练习 → 按 kp 分组统计有作答数/通过数/失败数
    rn = func.row_number().over(
        partition_by=ExerciseAttempt.exercise_id, order_by=ExerciseAttempt.created_at.desc()
    ).label("rn")
    ranked = (
        select(ExerciseAttempt.exercise_id.label("eid"), ExerciseAttempt.passed.label("ok"), rn)
        .subquery()
    )
    latest = (
        select(ranked.c.eid, ranked.c.ok).where(ranked.c.rn == 1).subquery().alias("latest")
    )
    kp_stats_rows = (
        await db.execute(
            select(
                Exercise.knowledge_point_id.label("kpid"),
                func.sum(case((latest.c.eid.isnot(None), 1), else_=0)).label("answered_n"),
                func.sum(cast(latest.c.ok, Integer)).label("passed_n"),
                func.sum(case((latest.c.ok.is_(False), 1), else_=0)).label("failed_n"),
            )
            .outerjoin(latest, latest.c.eid == Exercise.id)
            .group_by(Exercise.knowledge_point_id)
        )
    ).all()
    kp_answered = {r.kpid: int(r.answered_n or 0) for r in kp_stats_rows}
    kp_passed = {r.kpid: int(r.passed_n or 0) for r in kp_stats_rows}
    kp_failed = {r.kpid: int(r.failed_n or 0) for r in kp_stats_rows}

    # 题库信号：对已关联知识点的题，取每题最近一次未撤回 BankAttempt，
    # 按 knowledge_point_id 聚合有作答题数 / 最近一次失败或存疑题数
    bank_rn = func.row_number().over(
        partition_by=BankAttempt.question_id, order_by=BankAttempt.created_at.desc()
    ).label("rn")
    bank_ranked = (
        select(
            BankAttempt.question_id.label("qid"),
            BankAttempt.passed.label("ok"),
            BankAttempt.is_doubtful.label("doubt"),
            bank_rn,
        )
        .where(BankAttempt.is_revoked.is_(False))
        .subquery()
    )
    bank_latest = (
        select(bank_ranked.c.qid, bank_ranked.c.ok, bank_ranked.c.doubt)
        .where(bank_ranked.c.rn == 1)
        .subquery()
        .alias("bank_latest")
    )
    bank_stats_rows = (
        await db.execute(
            select(
                BankQuestion.knowledge_point_id.label("kpid"),
                func.count().label("answered_n"),
                func.sum(
                    case(
                        (
                            or_(
                                bank_latest.c.ok.is_(False),
                                bank_latest.c.doubt.is_(True),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("failed_n"),
            )
            .join(bank_latest, bank_latest.c.qid == BankQuestion.id)
            .where(
                BankQuestion.knowledge_point_id.isnot(None),
                BankQuestion.knowledge_point_id != "",
            )
            .group_by(BankQuestion.knowledge_point_id)
        )
    ).all()
    bank_answered = {r.kpid: int(r.answered_n or 0) for r in bank_stats_rows}
    bank_failed = {r.kpid: int(r.failed_n or 0) for r in bank_stats_rows}

    kps = (await db.scalars(select(KnowledgePoint))).all()
    weak = []
    for kp in kps:
        ex_answered = kp_answered.get(kp.id, 0)
        ex_passed = kp_passed.get(kp.id, 0)
        ex_failed = kp_failed.get(kp.id, 0)
        b_answered = bank_answered.get(kp.id, 0)
        b_failed = bank_failed.get(kp.id, 0)
        answered_n = ex_answered + b_answered
        # 完全没有任何作答信号（练习与题库均未作答）的知识点不进薄弱榜
        if answered_n == 0:
            continue
        b_passed = b_answered - b_failed
        mastery = round((ex_passed + b_passed) / answered_n * 100)
        total_failed = ex_failed + b_failed
        if mastery >= 85 and total_failed == 0:
            continue
        weak.append(
            WeakPoint(
                knowledge_point_id=kp.id,
                title=kp.title,
                document_id=kp.document_id,
                exercise_fail=ex_failed,
                bank_failed=b_failed,
                bank_answered=b_answered,
                mastery=mastery,
            )
        )
    weak.sort(key=lambda w: (w.mastery, -(w.exercise_fail + w.bank_failed)))

    # 热力图：学习动作 = 用户提问（划线/课程问答）+ 闯关作答 + 题库作答，
    # 与 PRD §5.6「阅读、练习作答、对话研讨」口径一致（此前只数提问，纯阅读/刷题日是 0 格）
    today = local_today()
    # 三表聚合下推到 SQL：只取热力图窗口（前端固定 84 天）内的行按日计数，避免全表拉取。
    # created_at 为 UTC ISO 字符串（字典序可比），下界 = 窗口首日（today-83）本地零点换算 UTC ISO；
    # 分组用 datetime(created_at,'localtime') 保持既有「本地日」口径（等价于逐行 parse_dt + astimezone）。
    lower = (
        datetime.combine(today - timedelta(days=83), time.min)
        .astimezone(timezone.utc)
        .isoformat()
    )
    counts: dict = {}

    def _acc(rows) -> None:
        for day, n in rows:
            if day:
                counts[day] = counts.get(day, 0) + int(n)

    def _daily_counts(model, *conditions):
        day = func.substr(func.datetime(model.created_at, "localtime"), 1, 10).label("day")
        return select(day, func.count()).where(*conditions, model.created_at >= lower).group_by(day)

    _acc((await db.execute(_daily_counts(Message, Message.role == "user"))).all())
    _acc((await db.execute(_daily_counts(ExerciseAttempt))).all())
    _acc((await db.execute(_daily_counts(BankAttempt, BankAttempt.is_revoked.is_(False)))).all())
    heatmap = []
    for i in range(83, -1, -1):
        day = today - timedelta(days=i)
        heatmap.append({"date": day.isoformat(), "count": counts.get(day.isoformat(), 0)})

    # 学习时长：按本地日聚合的阅读分钟数
    study_rows = (await db.scalars(select(StudyDay))).all()
    seconds_by_day = {r.day: r.seconds for r in study_rows}
    study_days = []
    for i in range(29, -1, -1):
        day = today - timedelta(days=i)
        study_days.append(
            StudyDayOut(date=day.isoformat(), minutes=seconds_by_day.get(day.isoformat(), 0) // 60)
        )
    study_minutes_7d = sum(
        seconds_by_day.get((today - timedelta(days=i)).isoformat(), 0) for i in range(7)
    ) // 60

    # LLM Token 用量（近 30 天，SQL GROUP BY 聚合）
    since = (parse_dt(utcnow_iso()) - timedelta(days=30)).isoformat()
    scene_rows = (
        await db.execute(
            select(
                LLMUsage.scene,
                func.count().label("calls"),
                func.sum(LLMUsage.prompt_tokens + LLMUsage.completion_tokens).label("tokens"),
            )
            .where(LLMUsage.created_at >= since)
            .group_by(LLMUsage.scene)
            .order_by(LLMUsage.scene)
        )
    ).all()
    llm_usage = None
    if scene_rows:
        totals = (
            await db.execute(
                select(func.sum(LLMUsage.prompt_tokens), func.sum(LLMUsage.completion_tokens)).where(
                    LLMUsage.created_at >= since
                )
            )
        ).one()
        llm_usage = LLMUsageSummary(
            calls=sum(int(r.calls) for r in scene_rows),
            prompt_tokens=int(totals[0] or 0),
            completion_tokens=int(totals[1] or 0),
            by_scene=[
                SceneUsage(scene=r.scene, calls=int(r.calls), tokens=int(r.tokens or 0))
                for r in scene_rows
            ],
        )

    return DashboardSummary(
        courses=course_items,
        weak_points=weak[:10],
        heatmap=heatmap,
        study_days=study_days,
        study_minutes_7d=study_minutes_7d,
        llm_usage=llm_usage,
    )


def _local_day_lower_utc_iso(day) -> str:
    """本地零点换算成 UTC ISO 字符串，用于 created_at 下界（与 summary 口径一致）。"""
    return datetime.combine(day, time.min).astimezone(timezone.utc).isoformat()


@router.get("/bank-heatmap", response_model=BankHeatmapOut)
async def bank_heatmap(
    weeks: int = Query(32, ge=1, le=52), db: AsyncSession = Depends(get_db)
):
    """题库作答热力图：按本地日统计未撤回作答题数（总/对/错），零填充完整 weeks*7 天。"""
    today = local_today()
    total_days = weeks * 7
    first_day = today - timedelta(days=total_days - 1)
    lower = _local_day_lower_utc_iso(first_day)

    day_expr = func.substr(func.datetime(BankAttempt.created_at, "localtime"), 1, 10).label("day")
    rows = (
        await db.execute(
            select(
                day_expr,
                func.count().label("total"),
                func.sum(case((BankAttempt.passed.is_(True), 1), else_=0)).label("correct"),
                func.sum(case((BankAttempt.passed.is_(False), 1), else_=0)).label("wrong"),
            )
            .where(
                BankAttempt.is_revoked.is_(False),
                BankAttempt.created_at >= lower,
            )
            .group_by(day_expr)
        )
    ).all()
    stats: dict[str, tuple[int, int, int]] = {}
    for r in rows:
        if r.day:
            stats[r.day] = (int(r.total or 0), int(r.correct or 0), int(r.wrong or 0))

    out_days = []
    for i in range(total_days - 1, -1, -1):
        day_str = (today - timedelta(days=i)).isoformat()
        total, correct, wrong = stats.get(day_str, (0, 0, 0))
        out_days.append(BankHeatmapDay(date=day_str, total=total, correct=correct, wrong=wrong))

    # 今日错题：每题最近一次未撤回作答的本地日期为今天，且失败或存疑；按题库聚合
    # （孤立题目 / 题库已删除找不到 QuestionBank 的直接跳过，避免给出无法跳转的入口）
    rn = func.row_number().over(
        partition_by=BankAttempt.question_id,
        order_by=(BankAttempt.created_at.desc(), BankAttempt.id.desc()),
    ).label("rn")
    ranked = (
        select(
            BankAttempt.question_id.label("qid"),
            BankAttempt.passed.label("ok"),
            BankAttempt.is_doubtful.label("doubt"),
            BankAttempt.created_at.label("created_at"),
            rn,
        )
        .where(BankAttempt.is_revoked.is_(False))
        .subquery()
    )
    today_wrong_rows = (
        await db.execute(
            select(
                QuestionBank.id.label("bank_id"),
                QuestionBank.name.label("bank_name"),
                ranked.c.created_at,
            )
            .select_from(BankQuestion)
            .join(ranked, ranked.c.qid == BankQuestion.id)
            .join(QuestionBank, QuestionBank.id == BankQuestion.bank_id)
            .where(
                ranked.c.rn == 1,
                or_(ranked.c.ok.is_(False), ranked.c.doubt.is_(True)),
            )
        )
    ).all()
    today_wrong_counts: dict[str, int] = {}
    today_wrong_names: dict[str, str] = {}
    for r in today_wrong_rows:
        dt = parse_dt(r.created_at)
        if dt is None or local_date_of(dt) != today:
            continue
        bid = str(r.bank_id)
        today_wrong_counts[bid] = today_wrong_counts.get(bid, 0) + 1
        today_wrong_names[bid] = str(r.bank_name or "已删除题库")
    today_wrong_banks = [
        BankTodayWrong(
            bank_id=bid,
            bank_name=today_wrong_names.get(bid, ""),
            count=count,
        )
        for bid, count in sorted(
            today_wrong_counts.items(),
            key=lambda kv: (-kv[1], today_wrong_names.get(kv[0], "")),
        )
        if count > 0
    ]
    return BankHeatmapOut(
        days=out_days,
        today_wrong_count=sum(b.count for b in today_wrong_banks),
        today_wrong_banks=today_wrong_banks,
    )


@router.get("/usage-daily", response_model=UsageDailyOut)
async def usage_daily(
    days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)
):
    """LLM 日用量与成本估算：按本地日零填充，按模型汇总，成本为本地人民币粗估。"""
    today = local_today()
    first_day = today - timedelta(days=days - 1)
    lower = _local_day_lower_utc_iso(first_day)
    window_dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    window_set = set(window_dates)

    day_expr = func.substr(func.datetime(LLMUsage.created_at, "localtime"), 1, 10).label("day")
    rows = (
        await db.execute(
            select(
                day_expr,
                LLMUsage.model,
                func.count().label("calls"),
                func.sum(LLMUsage.prompt_tokens).label("prompt_tokens"),
                func.sum(LLMUsage.completion_tokens).label("completion_tokens"),
                func.sum(LLMUsage.cache_hit_tokens).label("cache_hit_tokens"),
            )
            .where(LLMUsage.created_at >= lower)
            .group_by(day_expr, LLMUsage.model)
        )
    ).all()

    day_buckets: dict[str, list[float]] = {
        d: [0, 0, 0, 0.0, 0] for d in window_dates  # calls, prompt, completion, cost, cache_hit
    }
    model_buckets: dict[str, list[float]] = {}
    for r in rows:
        day_str = r.day
        if not day_str or day_str not in window_set:
            continue
        model = r.model or ""
        calls = int(r.calls or 0)
        prompt_tokens = int(r.prompt_tokens or 0)
        completion_tokens = int(r.completion_tokens or 0)
        cache_hit_tokens = int(r.cache_hit_tokens or 0)
        cost = estimate_cost(model, prompt_tokens, completion_tokens)

        dbucket = day_buckets[day_str]
        dbucket[0] += calls
        dbucket[1] += prompt_tokens
        dbucket[2] += completion_tokens
        dbucket[3] += cost
        dbucket[4] += cache_hit_tokens

        mbucket = model_buckets.setdefault(model, [0, 0, 0, 0.0, 0])
        mbucket[0] += calls
        mbucket[1] += prompt_tokens
        mbucket[2] += completion_tokens
        mbucket[3] += cost
        mbucket[4] += cache_hit_tokens

    out_days = [
        UsageDailyDay(
            date=d,
            calls=int(day_buckets[d][0]),
            prompt_tokens=int(day_buckets[d][1]),
            completion_tokens=int(day_buckets[d][2]),
            cache_hit_tokens=int(day_buckets[d][4]),
            estimated_cost=round(day_buckets[d][3], 6),
        )
        for d in window_dates
    ]
    out_by_model = [
        UsageByModel(
            model=model,
            calls=int(v[0]),
            prompt_tokens=int(v[1]),
            completion_tokens=int(v[2]),
            cache_hit_tokens=int(v[4]),
            estimated_cost=round(v[3], 6),
        )
        for model, v in model_buckets.items()
    ]
    out_by_model.sort(key=lambda m: (-m.estimated_cost, -m.calls, m.model))

    total_prompt_tokens = sum(int(b[1]) for b in day_buckets.values())
    total_cache_hit_tokens = sum(int(b[4]) for b in day_buckets.values())
    cache_hit_rate = (
        round(total_cache_hit_tokens / total_prompt_tokens * 100, 2)
        if total_prompt_tokens > 0
        else 0.0
    )

    return UsageDailyOut(
        days=out_days,
        by_model=out_by_model,
        cost_estimated=True,
        note=USAGE_COST_NOTE,
        cache_hit_tokens=total_cache_hit_tokens,
        cache_hit_rate=cache_hit_rate,
    )
