"""一次性数据迁移：把旧版本生成的自动划重点保守标记为 is_auto=1。

老版本没有 is_auto 标志，清理逻辑只能按 note 前缀猜测，会误删用户手写的
「重点：……」这类备注。新版清理只按 is_auto 清理；为了老库里真正的旧自动
批注仍能在章节重生成时被清理，这里用**精确白名单**识别旧版自动生成逻辑
曾经写死过的 note 值，来源不明（不在白名单内、或前缀近似但整串不同）的
批注一律保留，不猜测。

迁移由 data_fixes 标记门控，幂等。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import text

logger = logging.getLogger(__name__)

_LEGACY_AUTO_FIX_KEY = "v0.6.1_mark_legacy_auto_highlights"

# 旧版自动划重点生成器（模型元数据/兜底提炼/提示词示例）会写出的固定 note 值。
# 只做整串精确匹配：手写「重点：复习边界条件」等不会被误标。
_LEGACY_AUTO_NOTES = (
    "重点提炼",
    "核心概念",
    "避坑要害",
    "黄金法则",
    "关键结论",
)


async def migrate_legacy_auto_highlights(conn) -> None:
    """把旧自动批注标记 is_auto=1；来源不明保留为手写（is_auto=0）。"""
    done = (
        await conn.execute(
            text("SELECT 1 FROM data_fixes WHERE key = :k"), {"k": _LEGACY_AUTO_FIX_KEY}
        )
    ).first()
    if done:
        return

    placeholders = ", ".join(f":n{i}" for i in range(len(_LEGACY_AUTO_NOTES)))
    params = {f"n{i}": note for i, note in enumerate(_LEGACY_AUTO_NOTES)}
    # 仅整串精确匹配旧版生成器写死过的 note 值；带冒号/后缀或其它自定义
    # 文案（如「重点：复习边界条件」「重点简析」）来源不明，一律保留为手写。
    result = await conn.execute(
        text(
            "UPDATE annotations SET is_auto = 1 "
            "WHERE is_auto = 0 "
            f"AND note IN ({placeholders})"
        ),
        params,
    )
    marked = result.rowcount if result.rowcount is not None else 0
    await conn.execute(
        text("INSERT INTO data_fixes (key, applied_at) VALUES (:k, :t)"),
        {"k": _LEGACY_AUTO_FIX_KEY, "t": datetime.now(timezone.utc).isoformat()},
    )
    if marked:
        logger.info("数据迁移：已保守标记 %d 条旧版自动划重点（is_auto=1）", marked)
