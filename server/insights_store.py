"""云端统计画像、仪表盘、用量与跨模块搜索（批次 3 最后一轮）。

所有查询限定在认证租户 ``learnflow.db``；课程练习与独立题库分别统计后再汇总，
学习时长/掌握度/复习/搜索均读取当前账号数据，不读取旧 relay.db。
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from server import practice_store
from server.course_store import (
    _CJK_OR_SPECIAL,
    _build_snippet,
    _clean,
    _escape_like,
    search_documents,
)


def _body_matches_terms(body: str, terms: list[str]) -> bool:
    if not body or not terms:
        return False
    low = body.lower()
    return all(t.lower() in low for t in terms)

# ----------------------------------------------------
# LLM 成本估算（与桌面 usage_stats.py 同口径）
# ----------------------------------------------------
PRICE_TABLE: tuple[tuple[str, float, float], ...] = (
    ("deepseek-reasoner", 4.0, 16.0),
    ("deepseek-chat", 2.0, 8.0),
    ("deepseek-v3", 2.0, 8.0),
    ("deepseek-r1", 4.0, 16.0),
    ("glm-4.7", 4.0, 16.0),
    ("glm-4.6", 4.0, 16.0),
    ("glm-4.5", 4.0, 16.0),
    ("glm-4-flash", 0.0, 0.0),
    ("glm-4-air", 0.5, 0.5),
    ("glm-4-plus", 5.0, 5.0),
    ("glm-4", 5.0, 5.0),
    ("glm-z1", 0.0, 0.0),
    ("qwen-max", 2.4, 9.6),
    ("qwen-plus", 0.8, 2.0),
    ("qwen-turbo", 0.3, 0.6),
    ("qwen-long", 0.5, 2.0),
    ("qwen3", 1.0, 4.0),
    ("qwen2.5", 0.8, 2.0),
    ("kimi-k2", 4.0, 16.0),
    ("moonshot-v1-128k", 60.0, 60.0),
    ("moonshot-v1-32k", 24.0, 24.0),
    ("moonshot-v1-8k", 12.0, 12.0),
    ("moonshot", 12.0, 12.0),
    ("gpt-4o-mini", 1.1, 4.3),
    ("gpt-4o", 18.0, 72.0),
    ("gpt-4.1-mini", 2.9, 11.5),
    ("gpt-4.1", 14.4, 57.6),
    ("gpt-5-mini", 1.8, 14.4),
    ("gpt-5", 9.0, 72.0),
    ("o4-mini", 8.0, 32.0),
    ("o3-mini", 8.0, 32.0),
    ("o3", 14.4, 57.6),
    ("o1-mini", 8.0, 32.0),
    ("o1", 108.0, 432.0),
)

USAGE_COST_NOTE = (
    "估算费用为本地粗略估算（人民币），按内置模型参考单价计算，仅供参考，"
    "请以各模型官方账单为准；未匹配到价格表的模型按 0 计费。"
    "缓存命中数为输入 Token 中命中服务端缓存的部分（非额外计费）。"
    "缓存命中率按窗口内命中输入占比计算。"
)


def local_today() -> date:
    return practice_store.local_today()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_dt(raw: str | None) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def local_date_of(dt: datetime) -> date:
    return dt.astimezone().date()


def _local_day_lower_utc_iso(day: date) -> str:
    return datetime.combine(day, time.min).astimezone(timezone.utc).isoformat()


def match_price(model: str | None) -> Optional[tuple[float, float]]:
    name = (model or "").strip().lower()
    if not name:
        return None
    if "/" in name:
        name = name.rsplit("/", 1)[-1].strip()
    if not name:
        return None
    exact = None
    best: Optional[tuple[str, float, float]] = None
    for key, inp, out in PRICE_TABLE:
        if name == key:
            exact = (key, inp, out)
            break
        if key in name and (best is None or len(key) > len(best[0])):
            best = (key, inp, out)
    hit = exact or best
    if hit is None:
        return None
    return hit[1], hit[2]


def estimate_cost(model: str | None, prompt_tokens: int, completion_tokens: int) -> float:
    price = match_price(model)
    if price is None:
        return 0.0
    inp_price, out_price = price
    return round(
        (max(0, int(prompt_tokens)) * inp_price + max(0, int(completion_tokens)) * out_price)
        / 1_000_000,
        6,
    )


# ----------------------------------------------------
# 仪表盘
# ----------------------------------------------------
async def dashboard_summary(db: AsyncSession) -> dict[str, Any]:
    today = local_today()
    course_rows = (
        await db.execute(
            text(
                "SELECT c.id, c.title, c.status, c.updated_at, "
                "  (SELECT COUNT(*) FROM documents d WHERE d.course_id = c.id) AS total_chapters, "
                "  (SELECT COUNT(*) FROM documents d WHERE d.course_id = c.id "
                "    AND d.status = 'done') AS done_chapters "
                "FROM courses c WHERE c.status != 'archived' "
                "ORDER BY c.updated_at DESC"
            )
        )
    ).mappings().all()
    courses = [
        {
            "id": str(r["id"]),
            "title": str(r.get("title") or ""),
            "status": str(r.get("status") or ""),
            "done_chapters": int(r.get("done_chapters") or 0),
            "total_chapters": int(r.get("total_chapters") or 0),
            "updated_at": str(r.get("updated_at") or ""),
        }
        for r in course_rows
    ]

    # 薄弱知识点：课程练习最近一次有效作答 + 题库最近一次有效作答
    ex_rows = (
        await db.execute(
            text(
                "WITH ranked AS ("
                "  SELECT exercise_id, passed, ROW_NUMBER() OVER ("
                "    PARTITION BY exercise_id ORDER BY created_at DESC, id DESC"
                "  ) AS rn FROM exercise_attempts "
                "  WHERE is_revoked = 0 AND COALESCE(status, '') != 'unsupported'"
                "), latest AS (SELECT * FROM ranked WHERE rn = 1) "
                "SELECT e.knowledge_point_id AS kpid, "
                "  COUNT(l.exercise_id) AS answered_n, "
                "  COALESCE(SUM(CASE WHEN l.passed = 1 THEN 1 ELSE 0 END), 0) AS passed_n, "
                "  COALESCE(SUM(CASE WHEN l.passed = 0 THEN 1 ELSE 0 END), 0) AS failed_n "
                "FROM exercises e LEFT JOIN latest l ON l.exercise_id = e.id "
                "GROUP BY e.knowledge_point_id"
            )
        )
    ).mappings().all()
    kp_answered = {str(r["kpid"]): int(r["answered_n"] or 0) for r in ex_rows}
    kp_passed = {str(r["kpid"]): int(r["passed_n"] or 0) for r in ex_rows}
    kp_failed = {str(r["kpid"]): int(r["failed_n"] or 0) for r in ex_rows}

    bank_rows = (
        await db.execute(
            text(
                "WITH ranked AS ("
                "  SELECT question_id, passed, is_doubtful, ROW_NUMBER() OVER ("
                "    PARTITION BY question_id ORDER BY created_at DESC, id DESC"
                "  ) AS rn FROM bank_attempts WHERE is_revoked = 0"
                "), latest AS (SELECT * FROM ranked WHERE rn = 1) "
                "SELECT q.knowledge_point_id AS kpid, COUNT(*) AS answered_n, "
                "  COALESCE(SUM(CASE WHEN l.passed = 0 OR l.is_doubtful = 1 "
                "    THEN 1 ELSE 0 END), 0) AS failed_n "
                "FROM bank_questions q JOIN latest l ON l.question_id = q.id "
                "WHERE q.knowledge_point_id IS NOT NULL AND q.knowledge_point_id != '' "
                "GROUP BY q.knowledge_point_id"
            )
        )
    ).mappings().all()
    bank_answered = {str(r["kpid"]): int(r["answered_n"] or 0) for r in bank_rows}
    bank_failed = {str(r["kpid"]): int(r["failed_n"] or 0) for r in bank_rows}

    kp_rows = (
        await db.execute(
            text(
                "SELECT id, title, document_id FROM knowledge_points "
                "ORDER BY created_at DESC, id DESC"
            )
        )
    ).mappings().all()
    weak: list[dict[str, Any]] = []
    for kp in kp_rows:
        kpid = str(kp["id"])
        ex_answered = kp_answered.get(kpid, 0)
        ex_passed = kp_passed.get(kpid, 0)
        ex_failed = kp_failed.get(kpid, 0)
        b_answered = bank_answered.get(kpid, 0)
        b_failed = bank_failed.get(kpid, 0)
        answered_n = ex_answered + b_answered
        if answered_n == 0:
            continue
        b_passed = b_answered - b_failed
        mastery = round((ex_passed + b_passed) / answered_n * 100)
        total_failed = ex_failed + b_failed
        if mastery >= 85 and total_failed == 0:
            continue
        weak.append(
            {
                "knowledge_point_id": kpid,
                "title": str(kp.get("title") or ""),
                "document_id": str(kp.get("document_id") or ""),
                "exercise_fail": ex_failed,
                "bank_failed": b_failed,
                "bank_answered": b_answered,
                "mastery": mastery,
            }
        )
    weak.sort(key=lambda w: (w["mastery"], -(w["exercise_fail"] + w["bank_failed"])))

    # 84 天学习热力图（练习作答 + 题库作答，排除已撤销）
    lower = _local_day_lower_utc_iso(today - timedelta(days=83))
    counts: dict[str, int] = {}
    for table in ("exercise_attempts", "bank_attempts"):
        rows = (
            await db.execute(
                text(
                    f"SELECT substr(datetime(created_at, 'localtime'), 1, 10) AS day, "
                    f"COUNT(*) AS n FROM {table} WHERE is_revoked = 0 "
                    "AND created_at >= :lower GROUP BY day"
                ),
                {"lower": lower},
            )
        ).mappings().all()
        for r in rows:
            if r.get("day"):
                counts[str(r["day"])] = counts.get(str(r["day"]), 0) + int(r["n"] or 0)
    heatmap = []
    for i in range(83, -1, -1):
        day = today - timedelta(days=i)
        heatmap.append({"date": day.isoformat(), "count": counts.get(day.isoformat(), 0)})

    study_rows = (
        await db.execute(text("SELECT day, seconds FROM study_days"))
    ).mappings().all()
    seconds_by_day = {str(r["day"]): int(r.get("seconds") or 0) for r in study_rows}
    study_days = []
    for i in range(29, -1, -1):
        day = today - timedelta(days=i)
        study_days.append(
            {
                "date": day.isoformat(),
                "minutes": seconds_by_day.get(day.isoformat(), 0) // 60,
            }
        )
    study_minutes_7d = (
        sum(
            seconds_by_day.get((today - timedelta(days=i)).isoformat(), 0)
            for i in range(7)
        )
        // 60
    )

    since = (parse_dt(_now()) - timedelta(days=30)).isoformat()
    scene_rows = (
        await db.execute(
            text(
                "SELECT CASE WHEN scene IS NOT NULL AND scene != '' THEN scene "
                "  ELSE 'task' END AS scene, COUNT(*) AS calls, "
                "  COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens "
                "FROM model_attempts WHERE started_at >= :since "
                "GROUP BY scene ORDER BY scene"
            ),
            {"since": since},
        )
    ).mappings().all()
    llm_usage = None
    if scene_rows:
        totals = (
            await db.execute(
                text(
                    "SELECT COALESCE(SUM(prompt_tokens), 0) AS p, "
                    "COALESCE(SUM(completion_tokens), 0) AS c "
                    "FROM model_attempts WHERE started_at >= :since"
                ),
                {"since": since},
            )
        ).mappings().one()
        llm_usage = {
            "calls": sum(int(r["calls"] or 0) for r in scene_rows),
            "prompt_tokens": int(totals["p"] or 0),
            "completion_tokens": int(totals["c"] or 0),
            "by_scene": [
                {
                    "scene": str(r["scene"] or ""),
                    "calls": int(r["calls"] or 0),
                    "tokens": int(r["tokens"] or 0),
                }
                for r in scene_rows
            ],
        }

    return {
        "courses": courses,
        "weak_points": weak[:10],
        "heatmap": heatmap,
        "study_days": study_days,
        "study_minutes_7d": study_minutes_7d,
        "llm_usage": llm_usage,
    }


async def bank_heatmap(db: AsyncSession, weeks: int = 32) -> dict[str, Any]:
    today = local_today()
    total_days = max(1, min(52, int(weeks))) * 7
    first_day = today - timedelta(days=total_days - 1)
    lower = _local_day_lower_utc_iso(first_day)
    rows = (
        await db.execute(
            text(
                "SELECT substr(datetime(created_at, 'localtime'), 1, 10) AS day, "
                "COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN passed = 1 THEN 1 ELSE 0 END), 0) AS correct, "
                "COALESCE(SUM(CASE WHEN passed = 0 THEN 1 ELSE 0 END), 0) AS wrong "
                "FROM bank_attempts WHERE is_revoked = 0 AND created_at >= :lower "
                "GROUP BY day"
            ),
            {"lower": lower},
        )
    ).mappings().all()
    stats = {
        str(r["day"]): (
            int(r["total"] or 0),
            int(r["correct"] or 0),
            int(r["wrong"] or 0),
        )
        for r in rows
        if r.get("day")
    }
    out_days = []
    for i in range(total_days - 1, -1, -1):
        day_str = (today - timedelta(days=i)).isoformat()
        total, correct, wrong = stats.get(day_str, (0, 0, 0))
        out_days.append(
            {"date": day_str, "total": total, "correct": correct, "wrong": wrong}
        )

    today_wrong_rows = (
        await db.execute(
            text(
                "WITH ranked AS ("
                "  SELECT question_id, passed, is_doubtful, created_at, ROW_NUMBER() OVER ("
                "    PARTITION BY question_id ORDER BY created_at DESC, id DESC"
                "  ) AS rn FROM bank_attempts WHERE is_revoked = 0"
                ") SELECT b.id AS bank_id, b.name AS bank_name, r.created_at "
                "FROM ranked r JOIN bank_questions q ON q.id = r.question_id "
                "JOIN question_banks b ON b.id = q.bank_id "
                "WHERE r.rn = 1 AND (r.passed = 0 OR r.is_doubtful = 1)"
            )
        )
    ).mappings().all()
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    for r in today_wrong_rows:
        dt = parse_dt(r.get("created_at"))
        if dt is None or local_date_of(dt) != today:
            continue
        bid = str(r["bank_id"])
        counts[bid] = counts.get(bid, 0) + 1
        names[bid] = str(r.get("bank_name") or "已删除题库")
    today_wrong_banks = [
        {"bank_id": bid, "bank_name": names.get(bid, ""), "count": count}
        for bid, count in sorted(
            counts.items(), key=lambda kv: (-kv[1], names.get(kv[0], ""))
        )
        if count > 0
    ]
    return {
        "days": out_days,
        "today_wrong_count": sum(b["count"] for b in today_wrong_banks),
        "today_wrong_banks": today_wrong_banks,
    }


async def usage_daily(db: AsyncSession, days: int = 30) -> dict[str, Any]:
    days = max(1, min(365, int(days)))
    today = local_today()
    first_day = today - timedelta(days=days - 1)
    lower = _local_day_lower_utc_iso(first_day)
    window_dates = [
        (today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)
    ]
    window_set = set(window_dates)
    rows = (
        await db.execute(
            text(
                "SELECT substr(datetime(started_at, 'localtime'), 1, 10) AS day, "
                "model, COUNT(*) AS calls, "
                "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens), 0) AS completion_tokens "
                "FROM model_attempts WHERE started_at >= :lower "
                "GROUP BY day, model"
            ),
            {"lower": lower},
        )
    ).mappings().all()
    day_buckets: dict[str, list[float]] = {
        d: [0, 0, 0, 0.0] for d in window_dates
    }
    model_buckets: dict[str, list[float]] = {}
    for r in rows:
        day_str = str(r.get("day") or "")
        if not day_str or day_str not in window_set:
            continue
        model = str(r.get("model") or "")
        calls = int(r.get("calls") or 0)
        prompt_tokens = int(r.get("prompt_tokens") or 0)
        completion_tokens = int(r.get("completion_tokens") or 0)
        cost = estimate_cost(model, prompt_tokens, completion_tokens)
        dbucket = day_buckets[day_str]
        dbucket[0] += calls
        dbucket[1] += prompt_tokens
        dbucket[2] += completion_tokens
        dbucket[3] += cost
        mbucket = model_buckets.setdefault(model, [0, 0, 0, 0.0])
        mbucket[0] += calls
        mbucket[1] += prompt_tokens
        mbucket[2] += completion_tokens
        mbucket[3] += cost
    out_days = [
        {
            "date": d,
            "calls": int(day_buckets[d][0]),
            "prompt_tokens": int(day_buckets[d][1]),
            "completion_tokens": int(day_buckets[d][2]),
            "cache_hit_tokens": 0,
            "estimated_cost": round(day_buckets[d][3], 6),
        }
        for d in window_dates
    ]
    out_by_model = [
        {
            "model": model,
            "calls": int(v[0]),
            "prompt_tokens": int(v[1]),
            "completion_tokens": int(v[2]),
            "cache_hit_tokens": 0,
            "estimated_cost": round(v[3], 6),
        }
        for model, v in model_buckets.items()
    ]
    out_by_model.sort(key=lambda m: (-m["estimated_cost"], -m["calls"], m["model"]))
    return {
        "days": out_days,
        "by_model": out_by_model,
        "cost_estimated": True,
        "note": USAGE_COST_NOTE,
        "cache_hit_tokens": 0,
        "cache_hit_rate": 0.0,
    }


# ----------------------------------------------------
# 全局搜索（讲义 + 批注 + 题库；云端不提供导图）
# ----------------------------------------------------
def _parse_options_text(raw: Any) -> str:
    try:
        arr = json.loads(raw or "[]")
        if isinstance(arr, list):
            return " ".join(str(x) for x in arr if x)
    except (json.JSONDecodeError, TypeError):
        pass
    return ""


async def search_annotations(
    db: AsyncSession,
    terms: list[str],
    limit: int,
    course_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    if not terms:
        return []
    conds = []
    params: dict[str, Any] = {"l": limit * 2}
    for i, t in enumerate(terms):
        key = f"t{i}"
        params[key] = f"%{_escape_like(t)}%"
        conds.append(
            f"(a.exact LIKE :{key} ESCAPE '\\' OR COALESCE(a.note, '') LIKE :{key} ESCAPE '\\')"
        )
    filters = ["c.status != 'archived'"]
    if course_id:
        filters.append("c.id = :cid")
        params["cid"] = course_id
    rows = (
        await db.execute(
            text(
                "SELECT a.*, d.course_id AS course_id, d.title AS document_title, "
                "  c.title AS course_title "
                "FROM annotations a JOIN documents d ON d.id = a.document_id "
                "JOIN courses c ON c.id = d.course_id "
                f"WHERE {' AND '.join(conds)} AND {' AND '.join(filters)} "
                "ORDER BY a.updated_at DESC, a.id DESC LIMIT :l"
            ),
            params,
        )
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for a in rows:
        note = str(a.get("note") or "")
        exact = str(a.get("exact") or "")
        raw = f"批注：{note} ｜ 原文：{exact}" if note else exact
        out.append(
            {
                "kind": "annotation",
                "course_id": str(a["course_id"]),
                "course_title": str(a.get("course_title") or ""),
                "document_id": str(a["document_id"]),
                "document_title": str(a.get("document_title") or ""),
                "section_id": str(a.get("section_id") or ""),
                "heading": "个人批注" if note else "划线高亮",
                "title": str(a.get("document_title") or ""),
                "subtitle": f"{a.get('course_title') or ''} · {a.get('document_title') or ''} · 批注",
                "href": f"/read/{a['document_id']}?section={a.get('section_id') or ''}",
                "snippet": _build_snippet(raw, "", terms),
            }
        )
        if len(out) >= limit:
            break
    return out


async def search_bank_questions(
    db: AsyncSession, terms: list[str], limit: int
) -> list[dict[str, Any]]:
    if not terms:
        return []
    conds = []
    params: dict[str, Any] = {"l": limit * 2}
    for i, t in enumerate(terms):
        key = f"t{i}"
        params[key] = f"%{_escape_like(t)}%"
        conds.append(
            f"(q.title LIKE :{key} ESCAPE '\\' OR q.options LIKE :{key} ESCAPE '\\' "
            f"OR q.explanation LIKE :{key} ESCAPE '\\' "
            f"OR q.ai_explanation LIKE :{key} ESCAPE '\\')"
        )
    rows = (
        await db.execute(
            text(
                "SELECT q.*, b.name AS bank_name FROM bank_questions q "
                "JOIN question_banks b ON b.id = q.bank_id "
                f"WHERE {' AND '.join(conds)} ORDER BY q.seq ASC, q.id ASC LIMIT :l"
            ),
            params,
        )
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for q in rows:
        title = str(q.get("title") or "")
        hay = title
        if not _body_matches_terms(hay, terms):
            opts = _parse_options_text(q.get("options"))
            hay = " ".join(
                p
                for p in [
                    title,
                    opts,
                    str(q.get("explanation") or ""),
                    str(q.get("ai_explanation") or ""),
                ]
                if p
            )
        bank_name = str(q.get("bank_name") or "")
        out.append(
            {
                "kind": "bank",
                "course_id": f"bank:{q['bank_id']}",
                "course_title": bank_name,
                "document_id": "",
                "document_title": bank_name,
                "section_id": str(q["id"]),
                "heading": f"第 {int(q.get('seq') or 0)} 题",
                "title": bank_name,
                "subtitle": f"题库 · {bank_name} · 第 {int(q.get('seq') or 0)} 题",
                "href": f"/bank/{q['bank_id']}",
                "snippet": _build_snippet(hay, bank_name, terms),
            }
        )
        if len(out) >= limit:
            break
    return out


async def search_mindmaps(
    db: AsyncSession, terms: list[str], limit: int
) -> list[dict[str, Any]]:
    if not terms:
        return []
    conds = []
    params: dict[str, Any] = {"l": limit * 2}
    for i, t in enumerate(terms):
        key = f"t{i}"
        params[key] = f"%{_escape_like(t)}%"
        conds.append(
            f"(title LIKE :{key} ESCAPE '\\' OR topic LIKE :{key} ESCAPE '\\' "
            f"OR root LIKE :{key} ESCAPE '\\')"
        )
    rows = (
        await db.execute(
            text(
                "SELECT id, title, topic, root, updated_at FROM mind_maps "
                f"WHERE {' AND '.join(conds)} "
                "ORDER BY updated_at DESC, id DESC LIMIT :l"
            ),
            params,
        )
    ).mappings().all()
    out: list[dict[str, Any]] = []
    for row in rows:
        title = str(row.get("title") or "")
        hay = f"{title} {row.get('topic') or ''} {row.get('root') or ''}"
        out.append(
            {
                "kind": "mindmap",
                "course_id": f"mindmap:{row['id']}",
                "course_title": "思维导图",
                "document_id": "",
                "document_title": title,
                "section_id": "",
                "heading": "导图",
                "title": title,
                "subtitle": f"思维导图 · {title}",
                "href": f"/mindmap/{row['id']}",
                "snippet": _build_snippet(hay, title, terms),
            }
        )
        if len(out) >= limit:
            break
    return out


async def search_all(
    db: AsyncSession,
    query: str,
    *,
    limit: int = 30,
    course_id: Optional[str] = None,
    kind: Optional[str] = None,
) -> list[dict[str, Any]]:
    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    if not terms:
        return []
    want = (kind or "").strip().lower()
    if want == "document":
        return await search_documents(db, query, limit=limit, course_id=course_id)
    if want == "annotation":
        return await search_annotations(db, terms, limit, course_id=course_id)
    if want == "bank":
        return await search_bank_questions(db, terms, limit)
    if want == "mindmap":
        return await search_mindmaps(db, terms, limit)
    doc_hits = await search_documents(db, query, limit=limit, course_id=course_id)
    if course_id:
        ann_hits = await search_annotations(
            db, terms, min(15, limit), course_id=course_id
        )
        return (doc_hits + ann_hits)[:limit]
    ann_hits = await search_annotations(db, terms, 12)
    bank_hits = await search_bank_questions(db, terms, 12)
    mm_hits = await search_mindmaps(db, terms, 12)
    return (doc_hits[:20] + ann_hits + bank_hits + mm_hits)[: max(limit, 40)]


__all__ = [
    "USAGE_COST_NOTE",
    "bank_heatmap",
    "dashboard_summary",
    "estimate_cost",
    "local_date_of",
    "local_today",
    "parse_dt",
    "search_all",
    "search_annotations",
    "search_bank_questions",
    "search_mindmaps",
    "usage_daily",
]
