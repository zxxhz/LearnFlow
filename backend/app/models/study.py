"""学习数据：每日阅读时长聚合 + LLM Token 用量流水。"""
from sqlalchemy import Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, UUIDPk, UserIdMixin, utcnow_iso


class StudyDay(Base):
    """按本地日期聚合的阅读时长（秒）。day = 本地日期 ISO 字符串，全局单行单日。"""

    __tablename__ = "study_days"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    seconds: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)


class LLMUsage(UUIDPk, CreatedAt, Base):
    """每次 LLM 调用的 Token 用量（成功返回时记录；流式取末块 usage，缺失则跳过）。"""

    __tablename__ = "llm_usages"

    scene: Mapped[str] = mapped_column(String(20), default="chat")
    model: Mapped[str] = mapped_column(String(100), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # 本次 prompt_tokens 中被供应商命中缓存的 token 数（prompt_tokens 的子集，不是额外 token）
    cache_hit_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)


class Quiz(UUIDPk, UserIdMixin, CreatedAt, Base):
    """随堂小测：跨知识点组卷，题目复用 Exercise（quiz_id 回指本表）。"""

    __tablename__ = "quizzes"

    document_id: Mapped[str] = mapped_column(String(32), index=True)
    course_id: Mapped[str] = mapped_column(String(32), default="")
    # 出题时选择的知识点 id 列表（JSON 数组）
    kp_ids: Mapped[str] = mapped_column(Text, default="[]")
    title: Mapped[str] = mapped_column(String(200), default="随堂小测")


class LearnerProfile(Base):
    """学习者认知画像与导学偏好。单用户模式下固定 id='local'。"""

    __tablename__ = "learner_profiles"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="local")
    background_summary: Mapped[str] = mapped_column(Text, default="")
    socratic_mode: Mapped[bool] = mapped_column(default=True)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso, onupdate=utcnow_iso)
    # 画像演进乐观锁版本号：人工编辑/重置递增，后台演进按请求开始版本条件更新
    revision: Mapped[int] = mapped_column(Integer, default=0)


class LearnerMisconception(UUIDPk, CreatedAt, Base):
    """学习者认知漏洞与高频易错标签（用于伴学出题与针对性导学）。

    scope：所属学科（coding/math/theory/general），Prompt 注入时按学科过滤防串味；
    source_type/source_id：证据来源（exercise/bank_question/conversation + 对象 id），
    支持从盲区一键回溯到当时的原始作答或对话。
    """

    __tablename__ = "learner_misconceptions"

    topic: Mapped[str] = mapped_column(String(100), default="", index=True)
    tag: Mapped[str] = mapped_column(String(100), default="")
    evidence: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="active")
    resolved_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    scope: Mapped[str] = mapped_column(String(20), default="general")
    source_type: Mapped[str] = mapped_column(String(20), default="")
    source_id: Mapped[str] = mapped_column(String(64), default="")
    # 合并多端同自然键误区时保留全部证据来源（JSON 数组）
    evidence_sources: Mapped[str] = mapped_column(Text, default="[]")

