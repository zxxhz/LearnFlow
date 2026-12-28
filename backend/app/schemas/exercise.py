import json
import os
from typing import Annotated

from pydantic import BaseModel, StringConstraints, field_validator

from app.models.exercise import (
    EXERCISE_CHOICE,
    EXERCISE_CODE,
    EXERCISE_CONCEPT,
    EXERCISE_FILL,
    EXERCISE_MATH,
)
from app.schemas.common import ORMModel

from app.schemas.execution import LANG_ALIASES

MAX_ATTEMPT_LENGTH = 64_000
MAX_TASK_LENGTH = 20_000
MAX_OPTION_LENGTH = 2_000
CHOICE_LETTERS = "ABCDEFG"
# v0.6.4 §5.8 只读教学文件：白名单扩展名 + 单关合计 ≤ 1MB
_TEACHING_FILE_EXTS = {".txt", ".csv", ".json", ".h", ".hpp", ".hh", ".hxx"}
MAX_TEACHING_TOTAL_BYTES = 1024 * 1024
MAX_TEACHING_FILE_CHARS = 1024 * 1024


def _normalize_lang_str(v: str) -> str:
    return LANG_ALIASES.get(v.strip().lower(), "")


class ExerciseGenerateRequest(BaseModel):
    """按知识点出题：language 决定代码题语言，count 为 0 时用偏好值。"""

    knowledge_point_id: str
    language: str
    count: int = 0

    @field_validator("language")
    @classmethod
    def _normalize_lang(cls, v: str) -> str:
        lang = _normalize_lang_str(v)
        return lang or "python"

    @field_validator("count")
    @classmethod
    def _clamp_count(cls, v: int) -> int:
        return max(0, min(4, int(v)))


class QuizGenerateRequest(BaseModel):
    """随堂小测：跨知识点组卷（只出可自动判定的题型）。"""

    document_id: str
    kp_ids: list[str]
    language: str = "python"
    per_kp: int = 1

    @field_validator("kp_ids")
    @classmethod
    def _require_kps(cls, v: list[str]) -> list[str]:
        kps = [k for k in v if k.strip()]
        if not kps:
            raise ValueError("至少选择一个知识点")
        return kps

    @field_validator("language")
    @classmethod
    def _normalize_lang(cls, v: str) -> str:
        return _normalize_lang_str(v) or "python"

    @field_validator("per_kp")
    @classmethod
    def _clamp_per_kp(cls, v: int) -> int:
        return max(1, min(3, int(v)))


class ExerciseSubmitRequest(BaseModel):
    content: str
    is_doubtful: bool = False
    # 复做辅助标记（v0.6.4 §5.6.1）：复做时是否使用了提示/答案/历史解答
    used_hint: bool = False
    used_answer: bool = False
    used_history: bool = False
    # 是否为复做模式提交（从首页复做入口进入）
    revisit_mode: bool = False

    @field_validator("content")
    @classmethod
    def _content_size(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("提交内容为空")
        if len(v) > MAX_ATTEMPT_LENGTH:
            raise ValueError("提交内容过长（上限 64K 字符）")
        return v


class ExerciseAttemptOut(ORMModel):
    id: str
    exercise_id: str
    content: str
    status: str
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int | None
    passed: bool | None
    is_doubtful: bool = False
    feedback: str
    created_at: str


class ExerciseOut(ORMModel):
    id: str
    knowledge_point_id: str
    document_id: str
    kind: str
    title: str
    task_md: str
    language: str
    skeleton_code: str
    expected_output: str
    reference_answer: str
    reference_code: str = ""
    options: str = ""
    answer: str = ""
    quiz_id: str = ""
    order_index: int = 0
    is_hard_bone: bool = False
    parent_exercise_id: str = ""
    # 落库前沙箱自验结果：0 存量未验 / 1 已实测 / 2 输出已校准
    self_verified: int = 0
    hints: list[str] = []
    created_at: str
    # 闯关状态：同一知识点内前一关通过后才可作答（小测题/非代码题恒为可作答）
    unlocked: bool = True
    ever_passed: bool = False
    kp_title: str | None = None
    latest_attempt: ExerciseAttemptOut | None = None
    # 复做状态（v0.6.4 §5.6.1）：仅入池/复做过的关卡有值
    revisit_status: str = ""
    revisit_next_date: str = ""
    revisit_streak: int = 0
    revisit_interval_days: int = 0
    revisit_done_count: int = 0
    revisit_in_pool: bool = False
    # v0.6.4 §5.8 只读教学文件清单（仅文件名+用途，不下发正文）
    teaching_files: list[dict] = []

    @field_validator("hints", mode="before")
    @classmethod
    def _parse_hints(cls, v):
        """库中 hints 存 JSON 字符串，出参统一为列表。"""
        if isinstance(v, str):
            try:
                data = json.loads(v)
            except json.JSONDecodeError:
                return []
            return [str(x) for x in data] if isinstance(data, list) else []
        return v or []

    @field_validator("teaching_files", mode="before")
    @classmethod
    def _parse_teaching_files(cls, v):
        """库中 teaching_files 存 JSON 字符串，出参统一为列表（正文在 _attach_meta 中剥离）。"""
        if isinstance(v, str):
            try:
                data = json.loads(v or "[]")
            except json.JSONDecodeError:
                return []
            return data if isinstance(data, list) else []
        return v or []


class QuizOut(BaseModel):
    id: str
    document_id: str
    course_id: str
    title: str
    kp_ids: list[str]
    created_at: str
    items: list[ExerciseOut] = []
    total: int = 0
    correct: int = 0


# ---- LLM 结构化输出目标 ----

_KINDS = {EXERCISE_CODE, EXERCISE_CONCEPT, EXERCISE_CHOICE, EXERCISE_FILL, EXERCISE_MATH}


class TeachingFileItem(BaseModel):
    """只读教学文件（v0.6.4 §5.8）：仅 TXT/CSV/JSON 与 C/C++ 头文件，单关合计 ≤ 1MB。"""

    name: Annotated[str, StringConstraints(max_length=64)]
    content: Annotated[str, StringConstraints(max_length=MAX_TEACHING_FILE_CHARS)]
    purpose: str = ""

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        name = (v or "").strip()
        if not name or "/" in name or "\\" in name or ".." in name or ":" in name:
            raise ValueError("教学文件名非法")
        stem, ext = os.path.splitext(name)
        if not stem or ext.lower() not in _TEACHING_FILE_EXTS:
            raise ValueError("不支持的教學文件类型（仅允许 txt/csv/json 与 C/C++ 头文件）")
        return name


class ExerciseDraftItem(BaseModel):
    """出题 JSON 中单题的形状（chat_json 校验目标）。"""

    kind: str
    title: str
    # 题面/选项限长：防模型失控输出撑爆入库与渲染
    task: Annotated[str, StringConstraints(max_length=MAX_TASK_LENGTH)]
    language: str = ""
    skeleton_code: str = ""
    expected_output: str = ""
    reference_answer: str = ""
    reference_code: str = ""
    # 闯关代码关的渐进提示（按展开顺序）
    hints: list[str] = []
    options: list[Annotated[str, StringConstraints(max_length=MAX_OPTION_LENGTH)]] = []
    answer: str | list[str] = ""
    # 仅组卷出题用：题目归属的知识点序号（1-based，0/缺省 = 由服务端分配）
    kp_index: int = 0
    # 只读教学文件（可选，v0.6.4）：读取数据/头文件练习
    teaching_files: list[TeachingFileItem] = []

    @field_validator("kind")
    @classmethod
    def _valid_kind(cls, v: str) -> str:
        k = v.strip().lower()
        if k not in _KINDS:
            raise ValueError(f"未知的题型 {v}")
        return k

    @field_validator("language")
    @classmethod
    def _normalize_lang(cls, v: str) -> str:
        return _normalize_lang_str(v)

    def resolved_language(self, fallback: str) -> str:
        """代码题语言缺失时回落出题请求里选的语言。"""
        return self.language or fallback

    def _answer_list(self) -> list[str]:
        if isinstance(self.answer, list):
            return [str(x) for x in self.answer]
        return [self.answer] if self.answer else []

    def answer_letter(self) -> str:
        """单选题答案归一成大写字母（接受 "A"/"a"/"2" 等形式）。"""
        for raw in self._answer_list():
            t = str(raw).strip().upper().rstrip(".")
            if t in CHOICE_LETTERS:
                return t
            if t.isdigit():
                i = int(t)
                if 1 <= i <= len(CHOICE_LETTERS):
                    return CHOICE_LETTERS[i - 1]
        return ""

    def stored_answer(self) -> str:
        """落库形态：choice → 字母；fill → JSON 数组（可接受答案）；其余空串。"""
        if self.kind == EXERCISE_CHOICE:
            return self.answer_letter()
        if self.kind == EXERCISE_FILL:
            return json.dumps([a for a in self._answer_list() if str(a).strip()], ensure_ascii=False)
        return ""

    def is_complete(self) -> bool:
        if self.kind == EXERCISE_CODE:
            # 闯关关必须有任务与目标输出；参考实现任取其一（组卷题用骨架，闯关题用完整实现）
            return bool(
                self.task.strip()
                and self.expected_output.strip()
                and (self.skeleton_code.strip() or self.reference_code.strip())
            )
        if self.kind == EXERCISE_CHOICE:
            return bool(self.task.strip() and len(self.options) >= 2 and self.answer_letter())
        if self.kind == EXERCISE_FILL:
            return bool(self.task.strip() and any(str(a).strip() for a in self._answer_list()))
        if self.kind == EXERCISE_MATH:
            return bool(
                self.task.strip()
                and (self.expected_output.strip() or self.reference_answer.strip())
            )
        return bool(self.task.strip() and self.reference_answer.strip())



class ExerciseDraftSet(BaseModel):
    exercises: list[ExerciseDraftItem] = []

    @field_validator("exercises")
    @classmethod
    def _non_empty(cls, v: list[ExerciseDraftItem]) -> list[ExerciseDraftItem]:
        if not v:
            raise ValueError("模型未返回任何练习题")
        return v


class ConceptGrade(BaseModel):
    """概念题评分结果。"""

    passed: bool
    score: int = 0
    feedback: str = ""

    @field_validator("score")
    @classmethod
    def _score_range(cls, v):
        return max(0, min(100, int(v)))
