from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.models.settings import DEFAULT_HL_COLORS
from app.schemas.common import ORMModel

REASONING_EFFORTS = ("", "low", "medium", "high")
_REASONING_EFFORT_ERROR = "推理强度仅支持留空、low、medium 或 high"


def normalize_reasoning_effort(value) -> str:
    """归一化推理强度；非法值抛出与 Pydantic 校验一致的 ValueError。"""
    if value is None:
        return ""
    cleaned = str(value).strip().lower()
    if cleaned not in REASONING_EFFORTS:
        raise ValueError(_REASONING_EFFORT_ERROR)
    return cleaned


class SceneLLMConfig(BaseModel):
    """场景级覆盖：空字段回落主配置（PRD §5.7）。"""

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    reasoning_effort: str = ""

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _validate_reasoning_effort(cls, v):
        return normalize_reasoning_effort(v)


class ScenesConfig(BaseModel):
    generation: SceneLLMConfig = SceneLLMConfig()
    chat: SceneLLMConfig = SceneLLMConfig()
    # 后台静默任务（画像演进等）：留空自动回落主配置，避免后台长跑烧高价对话模型
    task: SceneLLMConfig = SceneLLMConfig()
    # 视觉任务（拍照解题/扫描 PDF/图片转写）：留空回落生成或对话场景，再回落主配置
    vision: SceneLLMConfig = SceneLLMConfig()


class LLMConfig(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    reasoning_effort: str = ""

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _validate_reasoning_effort(cls, v):
        return normalize_reasoning_effort(v)


class Preferences(BaseModel):
    # 每章讲义篇幅预算（字）
    chapter_length: int = Field(default=3000, ge=500, le=20000)
    # 每个知识点生成的闯关关卡数（1-4，PRD §5.10）
    exercises_per_kp: int = Field(default=3, ge=1, le=4)
    # 划线高亮四色（hex），缺失/非法项回落默认
    highlight_colors: dict[str, str] = dict(DEFAULT_HL_COLORS)
    # 生成章节时是否自动划重点（默认关闭，倡导自主阅读并在章末对比）
    auto_highlight: bool = False
    # ADHD 阅读辅助模式：off | a | b
    adhd_mode: Literal["off", "a", "b"] = "off"
    # 课程阅读器字号（px，默认 16，范围 12-28）
    course_font_size: int = Field(default=16, ge=12, le=28)
    # 题库刷题页字号（px，默认 15，范围 12-28）
    drill_font_size: int = Field(default=15, ge=12, le=28)
    # 题库掌握阈值：连续未撤回答对 N 次自动视为已掌握（默认 2，范围 1-5）
    bank_mastery_threshold: int = Field(default=2, ge=1, le=5)

    @field_validator("highlight_colors", mode="before")
    @classmethod
    def _normalize_hl_colors(cls, v):
        merged = dict(DEFAULT_HL_COLORS)
        if isinstance(v, dict):
            for key in DEFAULT_HL_COLORS:
                val = v.get(key)
                if isinstance(val, str) and len(val) == 7 and val.startswith("#"):
                    try:
                        int(val[1:], 16)
                    except ValueError:
                        continue
                    merged[key] = val.lower()
        return merged


def _mask(key: str) -> str:
    return (key[:4] + "****" + key[-4:]) if len(key) > 8 else ("****" if key else "")


def _mask_scene(s: SceneLLMConfig) -> SceneLLMConfig:
    return s.model_copy(update={"api_key": _mask(s.api_key)})


class SettingsOut(BaseModel):
    llm: LLMConfig
    scenes: ScenesConfig
    preferences: Preferences

    @classmethod
    def masked(cls, llm: LLMConfig, scenes: ScenesConfig, preferences: Preferences) -> "SettingsOut":
        return cls(
            llm=llm.model_copy(update={"api_key": _mask(llm.api_key)}),
            scenes=ScenesConfig(
                generation=_mask_scene(scenes.generation),
                chat=_mask_scene(scenes.chat),
                task=_mask_scene(scenes.task),
                vision=_mask_scene(scenes.vision),
            ),
            preferences=preferences,
        )


class SettingsUpdate(BaseModel):
    llm: LLMConfig | None = None
    scenes: ScenesConfig | None = None
    preferences: Preferences | None = None


class LLMTestResult(BaseModel):
    ok: bool
    model_reply: str | None = None
    latency_ms: int | None = None
    error: str | None = None
