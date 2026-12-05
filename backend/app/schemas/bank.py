"""题库刷题 schemas：预览 / 题目 / 作答结果 / 统计。

题目对学习者侧发的两种形态：
- 作答中（BankQuestionOut）：永不下发答案与解析
- 错题复习（BankWrongQuestionOut）：含答案原文与解析
"""
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

# 关键文本限长：题面 20k、选项单条 2k
MAX_TITLE_LENGTH = 20_000
MAX_OPTION_LENGTH = 2_000


class BankSkippedRow(BaseModel):
    row: int
    reason: str


class BankAnalysisOut(BaseModel):
    """导入预览：不含任何答案。"""

    name: str
    source_file: str
    question_count: int
    skipped_total: int
    skipped: list[BankSkippedRow]
    by_type: dict[str, int]
    by_difficulty: dict[str, int]
    samples: list["BankQuestionOut"]


class BankQuestionOut(BaseModel):
    id: str
    seq: int
    qtype: str
    title: str
    options: list[str]  # 按列位的 8 元素数组（含空串），字母 = 下标；判断题为 []
    difficulty: str
    ai_explanation: str = ""


class BankWrongQuestionOut(BankQuestionOut):
    """错题复习形态：含答案与解析。"""

    answer: str
    answer_raw: str
    explanation: str


class BankAttemptResult(BaseModel):
    attempt_id: str
    passed: bool
    is_doubtful: bool = False
    user_answer: str = ""  # 用户的作答内容（如 "C" / "A,C"），小结与复盘使用
    answer: str  # 字母串（"A" / "A,C"），供前端高亮正确项
    correct_answer: str  # 展示串（判断题 正确/错误，多选顿号连接）
    answer_raw: str
    explanation: str
    ai_explanation: str = ""


class BankStatsOut(BaseModel):
    question_count: int
    answered: int  # 答过（有作答记录）的题数
    new_count: int = 0  # 未作答的新题数
    attempts: int  # 作答流水总数（不含已撤回）
    correct: int  # 最近一次作答正确的题数
    accuracy: float  # 全部未撤回流水的累计正确率（%；已撤回的误触作答不计入）
    wrong_count: int  # 错题池大小
    by_type: dict[str, dict]




class BankReplaceSampleItem(BaseModel):
    title: str
    qtype: str
    old_answer: str | None = None
    new_answer: str | None = None
    user_answer: str | None = None
    recalibrated_passed: bool | None = None


class BankReplaceAnalyzeOut(BaseModel):
    bank_id: str
    bank_name: str
    new_source_file: str
    current_total: int
    new_total: int
    matched_count: int
    answered_retained: int
    unanswered_retained: int
    recalibrated_count: int
    removed_count: int
    added_count: int
    skipped_total: int = 0
    samples_recalibrated: list[BankReplaceSampleItem] = []
    samples_removed: list[str] = []
    samples_added: list[str] = []


class BankQuestionUpdateIn(BaseModel):
    title: Annotated[str, StringConstraints(max_length=MAX_TITLE_LENGTH)] | None = None
    options: (
        list[Annotated[str, StringConstraints(max_length=MAX_OPTION_LENGTH)]] | None
    ) = Field(default=None, max_length=8)
    answer: Annotated[str, StringConstraints(max_length=120)] | None = None
    explanation: Annotated[str, StringConstraints(max_length=MAX_TITLE_LENGTH)] | None = None
    difficulty: Annotated[str, StringConstraints(max_length=20)] | None = None
    recalibrate_attempts: bool = True


class BankQuestionUpdateOut(BaseModel):
    ok: bool = True
    question: BankWrongQuestionOut
    recalibrated_result: BankAttemptResult | None = None


class BankUpdateIn(BaseModel):
    name: str | None = None
    ai_prompt: str | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v):
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("题库名称不能为空")
        return v[:200]


class ParsedTextQuestionItem(BaseModel):
    qtype: str = "single"  # single | multi | judge
    title: Annotated[str, StringConstraints(max_length=MAX_TITLE_LENGTH)]
    options: list[Annotated[str, StringConstraints(max_length=MAX_OPTION_LENGTH)]] = []
    answer: str = "A"
    difficulty: str = "普通"
    explanation: str = ""


class PasteParseRequest(BaseModel):
    text: Annotated[str, StringConstraints(max_length=400_000)]


class PasteParseResponse(BaseModel):
    bank_title: str
    questions: list[ParsedTextQuestionItem]


class PasteImportRequest(BaseModel):
    name: str
    questions: list[ParsedTextQuestionItem]


class BankAddQuestionsRequest(BaseModel):
    questions: list[ParsedTextQuestionItem]


class BankAddQuestionsOut(BaseModel):
    ok: bool = True
    added: int
    question_count: int


class BankPromptPolishIn(BaseModel):
    prompt: str = ""
    bank_name: str = ""


class BankPromptPolishOut(BaseModel):
    polished_prompt: str


class BankAiExplainIn(BaseModel):
    picked: list[str] = Field(default_factory=list)


class BankOut(BaseModel):
    id: str
    name: str
    source_file: str
    question_count: int
    ai_prompt: str = ""
    created_at: str
    stats: BankStatsOut


class BankRoundRequest(BaseModel):
    mode: str = Field(default="all", pattern="^(all|random|new|wrong)$")
    size: int = Field(default=20, ge=1, le=100)


class BankRoundOut(BaseModel):
    bank_id: str
    mode: str
    questions: list[BankQuestionOut]
    wrong_pool_size: int  # wrong 模式下 = 错题池总量（供「再来一轮」判断）


class BankAttemptRequest(BaseModel):
    question_id: str
    content: list[Annotated[str, StringConstraints(max_length=16)]] = Field(
        default_factory=list, max_length=8
    )  # 提交字母，多选 ["A","C"]
    is_doubtful: bool = False
