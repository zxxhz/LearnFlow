from pydantic import BaseModel

from app.schemas.common import DayCount


class DashboardCourse(BaseModel):
    id: str
    title: str
    status: str
    done_chapters: int
    total_chapters: int
    updated_at: str


class WeakPoint(BaseModel):
    knowledge_point_id: str
    title: str
    document_id: str
    # 练习信号：最近一次作答失败的题数
    exercise_fail: int = 0
    # 题库信号：最近一次未撤回作答失败/存疑的题数
    bank_failed: int = 0
    # 题库信号：有未撤回作答记录的关联题数
    bank_answered: int = 0
    # 掌握度 0-100（练习 + 题库综合通过率）
    mastery: int = 50


class StudyDayOut(BaseModel):
    date: str
    minutes: int


class SceneUsage(BaseModel):
    scene: str
    calls: int
    tokens: int


class LLMUsageSummary(BaseModel):
    calls: int
    prompt_tokens: int
    completion_tokens: int
    by_scene: list[SceneUsage]


class DashboardSummary(BaseModel):
    courses: list[DashboardCourse]
    weak_points: list[WeakPoint]
    heatmap: list[DayCount]
    study_days: list[StudyDayOut] = []
    study_minutes_7d: int = 0
    llm_usage: LLMUsageSummary | None = None


class BankHeatmapDay(BaseModel):
    date: str  # YYYY-MM-DD（本地时区）
    total: int = 0
    correct: int = 0
    wrong: int = 0


class BankHeatmapOut(BaseModel):
    days: list[BankHeatmapDay]
    # 今日错题：每题最近一次未撤回作答发生在本地今天且失败/存疑，按题库聚合
    today_wrong_count: int = 0
    today_wrong_banks: list["BankTodayWrong"] = []


class BankTodayWrong(BaseModel):
    bank_id: str
    bank_name: str
    count: int = 0


class UsageDailyDay(BaseModel):
    date: str  # YYYY-MM-DD（本地时区）
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0  # prompt_tokens 子集：供应商命中缓存的输入 tokens
    estimated_cost: float = 0.0


class UsageByModel(BaseModel):
    model: str
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0  # prompt_tokens 子集：供应商命中缓存的输入 tokens
    estimated_cost: float = 0.0


class UsageDailyOut(BaseModel):
    days: list[UsageDailyDay]
    by_model: list[UsageByModel]
    cost_estimated: bool = True
    note: str = ""
    cache_hit_tokens: int = 0  # 窗口内缓存命中输入 tokens 合计
    cache_hit_rate: float = 0.0  # 缓存命中 tokens / 输入 tokens * 100（供应商口径）


BankHeatmapOut.model_rebuild()
