"""原关卡隔天复做：数据模型（PRD §5.6.1，v0.6.4）。

调度在本地完成，不调用 LLM，不恢复旧复习模块（旧 feynman/review 表已移除）。
设计要点：
- RevisitPlan：每个关卡至多一条计划（exercise_id 唯一语义，应用层保证）
- RevisitEvent：每次复做提交的独立记录（区分独立通过/辅助通过/失败），不污染原有 ExerciseAttempt
- 连续 3 次独立通过且最后一次实际间隔 ≥ 7 天 → 出池（CONSOLIDATED）
- 间隔序列 1、3、7、14 天（14 天为预留；当前出池规则下不会安排第 4 次复做）
- 首页每个本地日默认最多推荐 5 道，可加练、可跳过；跳过不阻塞新课
"""
from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, UUIDPk, UserIdMixin, utcnow_iso

# 记忆状态
REVISIT_WAITING = "waiting"  # 待复做（计划中，等待下一到期日）
REVISIT_NEED_FIX = "need_fix"  # 需加强（最近一次复做失败或借助辅助后通过，次日再做）
REVISIT_CONSOLIDATED = "consolidated"  # 已巩固（连续 3 次独立通过且最后一次间隔 ≥ 7 天，出池）

# 复做结果分类
REVISIT_RESULT_INDEPENDENT = "independent"  # 独立通过（首次提交即通过且未查看提示/答案/历史）
REVISIT_RESULT_ASSISTED = "assisted"  # 辅助通过（借助提示/答案/历史解答后通过）
REVISIT_RESULT_FAILED = "failed"  # 失败

# 复做间隔（天）：首次安排在入池次日，之后依次 3、7、14
REVISIT_INTERVALS = (1, 3, 7, 14)
# 出池条件：连续 3 次独立通过，且最后一次实际间隔 ≥ 7 天
REVISIT_CONSOLIDATE_STREAK = 3
REVISIT_CONSOLIDATE_LAST_GAP = 7
# 首页默认每日推荐上限
REVISIT_DAILY_RECOMMEND = 5


class RevisitPlan(UUIDPk, UserIdMixin, CreatedAt, Base):
    """原关卡复做计划（每个 exercise 至多一条；同关卡只保留一条计划）。"""

    __tablename__ = "revisit_plans"

    exercise_id: Mapped[str] = mapped_column(String(32), index=True)
    document_id: Mapped[str] = mapped_column(String(32), default="", index=True)
    knowledge_point_id: Mapped[str] = mapped_column(String(32), default="")
    # 入池原因：wrong / hint / answer / favorite / manual
    source: Mapped[str] = mapped_column(String(20), default="wrong")
    # waiting / need_fix / consolidated
    status: Mapped[str] = mapped_column(String(20), default=REVISIT_WAITING)
    # 下一次复做的本地日期（YYYY-MM-DD）
    next_date: Mapped[str] = mapped_column(String(10), default="", index=True)
    # 距上次实际复做的间隔（天），用于出池的「最后一次实际间隔 ≥ 7 天」判定
    interval_days: Mapped[int] = mapped_column(Integer, default=1)
    # 连续独立通过次数（失败或辅助通过归零）
    streak: Mapped[int] = mapped_column(Integer, default=0)
    # 上次实际复做日期（YYYY-MM-DD）
    last_done_date: Mapped[str] = mapped_column(String(10), default="")
    # 当日是否已跳过（YYYY-MM-DD；按本地日记录，跨日自动失效）
    skipped_date: Mapped[str] = mapped_column(String(10), default="")
    # 是否手动加入（默认由答错/用提示/看答案/收藏触发）
    is_manual: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class RevisitEvent(UUIDPk, UserIdMixin, CreatedAt, Base):
    """单次复做记录（独立通过 / 辅助通过 / 失败），保留历史与巩固统计。"""

    __tablename__ = "revisit_events"

    plan_id: Mapped[str] = mapped_column(String(32), index=True)
    exercise_id: Mapped[str] = mapped_column(String(32), index=True)
    # 复做发生的本地日期（YYYY-MM-DD）
    day: Mapped[str] = mapped_column(String(10), default="", index=True)
    # independent / assisted / failed
    result: Mapped[str] = mapped_column(String(20), default=REVISIT_RESULT_FAILED)
    # 本次提交是否借助提示/答案/历史解答
    used_hint: Mapped[bool] = mapped_column(Boolean, default=False)
    used_answer: Mapped[bool] = mapped_column(Boolean, default=False)
    used_history: Mapped[bool] = mapped_column(Boolean, default=False)
    # 提交内容与执行摘要（便于历史回看）
    content: Mapped[str] = mapped_column(Text, default="")
    stdout: Mapped[str] = mapped_column(Text, default="")
    stderr: Mapped[str] = mapped_column(Text, default="")
    # 距上次实际复做的实际间隔（天），首次为距入池天数
    gap_days: Mapped[int] = mapped_column(Integer, default=0)
    # 本次之后计划所处状态（waiting / need_fix / consolidated）
    status_after: Mapped[str] = mapped_column(String(20), default=REVISIT_WAITING)
