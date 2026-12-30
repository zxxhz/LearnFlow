"""题库刷题 schemas：预览 / 题目 / 作答结果 / 统计。

题目对学习者侧发的两种形态：
- 作答中（BankQuestionOut）：永不下发答案与解析
- 错题复习（BankWrongQuestionOut）：含答案原文与解析
"""
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

# 关键文本限长：题面 20k、选项单条 2k
MAX_TITLE_LENGTH = 20_000
MAX_OPTION_LENGTH = 2_000


class BankSkippedRow(BaseModel):
    row: int
    reason: str


class BankBundleAnalysisOut(BaseModel):
    """多题库备份 JSON 的单个题库预览（不含答案）。"""

    key: str
    name: str
    question_count: int
    skipped_total: int
    by_type: dict[str, int]
    samples: list["BankQuestionOut"] = []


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
    # 多题库备份 JSON（如 {schemaVersion, banks:[...]}）拆出的全部非空题库；普通文件为空
    bundles: list[BankBundleAnalysisOut] = []


class BankBundlesImportOut(BaseModel):
    ok: bool = True
    banks: list["BankOut"] = []
    skipped_total: int = 0
    bank_course_id: str = ""


class BankQuestionOut(BaseModel):
    id: str
    seq: int
    qtype: str
    title: str
    options: list[str]  # 按列位的 8 元素数组（含空串），字母 = 下标；判断题为 []
    difficulty: str
    # v0.6.0 题干配图：data URL 数组（最多 5 张）
    images: list[str] = Field(default_factory=list)
    ai_explanation: str = ""
    # v0.6.0 题目标记与掌握度（周目内所有题都带）
    is_favorite: bool = False
    is_key: bool = False
    is_slain: bool = False
    mastered: bool = False
    # 关联知识点 id（空串 = 未关联）
    knowledge_point_id: str = ""
    # 仅 mode=recite 的 round 响应允许填充；其余模式保持空串，绝不提前泄露答案
    answer: str = ""
    answer_raw: str = ""
    explanation: str = ""
    # 最近一次未撤回作答内容（错题/分组面板展示主观题原始作答与重新自评用）
    last_answer: str = ""
    # 所属章节题库（跨章节抽轮/错题展示用）
    bank_id: str = ""
    bank_name: str = ""


class BankWrongQuestionOut(BankQuestionOut):
    """错题/分组浏览形态：必须填满答案与解析。"""

    answer: str
    answer_raw: str
    explanation: str
    is_doubtful: bool = False


class BankAttemptResult(BaseModel):
    attempt_id: str
    passed: bool
    is_doubtful: bool = False
    user_answer: str = ""  # 用户的作答内容（如 "C" / "A,C" / 主观题原文），小结与复盘使用
    answer: str  # 字母串（"A" / "A,C"），主观题为参考答案原文
    correct_answer: str  # 展示串（判断题 正确/错误，多选顿号连接，主观题参考答案）
    answer_raw: str
    explanation: str
    ai_explanation: str = ""
    # 主观题先核对参考答案、再由学员自评是否答对：该阶段尚未落库
    grade_pending: bool = False


class BankStatsOut(BaseModel):
    question_count: int
    answered: int  # 答过（有作答记录）的题数
    new_count: int = 0  # 未作答的新题数
    attempts: int  # 作答流水总数（不含已撤回）
    correct: int  # 最近一次作答正确的题数
    accuracy: float  # 全部未撤回流水的累计正确率（%；已撤回的误触作答不计入）
    wrong_count: int  # 错题池大小
    today_wrong_count: int = 0  # 今日错题池大小（最近一次未撤回作答在本地今天且未过或存疑）
    by_type: dict[str, dict]
    # v0.6.0 新统计口径
    mastered_count: int = 0
    key_count: int = 0
    favorite_count: int = 0
    slain_count: int = 0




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
    answer: Annotated[str, StringConstraints(max_length=MAX_TITLE_LENGTH)] | None = None
    explanation: Annotated[str, StringConstraints(max_length=MAX_TITLE_LENGTH)] | None = None
    difficulty: Annotated[str, StringConstraints(max_length=20)] | None = None
    # v0.6.0 题干配图：None=不修改；最多 5 张 data:image/(jpeg|png|webp|gif);base64 data URL
    images: list[str] | None = None
    recalibrate_attempts: bool = True

    @field_validator("images")
    @classmethod
    def _validate_images(cls, v):
        if v is None:
            return None
        from app.services.bank import validate_question_images

        return validate_question_images(v)


class BankQuestionUpdateOut(BaseModel):
    ok: bool = True
    question: BankWrongQuestionOut
    recalibrated_result: BankAttemptResult | None = None


class BankCreateIn(BaseModel):
    """手动新建空白章节题库（无需先上传文件或调用 AI）。"""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    bank_course_id: str = ""


class BankUpdateIn(BaseModel):
    name: str | None = None
    ai_prompt: str | None = None
    # 所属题库课程：空串移出为独立题库；None 表示不修改
    bank_course_id: str | None = None
    # 课内章节顺序（>=0）；None 表示不修改
    chapter_order: int | None = Field(default=None, ge=0)
    # 顶层列表显式排序（>=0）；None 表示不修改
    sort_order: int | None = Field(default=None, ge=0)
    # 历史兼容字段（旧版挂靠章节）：传空串解除挂靠；None 表示不修改
    document_id: str | None = None
    # 题量修正（同步合并时题库题数与实际行数对齐用；None 不修改）
    question_count: int | None = Field(default=None, ge=0)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v):
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("题库名称不能为空")
        return v[:200]

    @field_validator("bank_course_id", "document_id")
    @classmethod
    def _clean_id(cls, v):
        if v is None:
            return None
        return v.strip()[:32]


class ParsedTextQuestionItem(BaseModel):
    qtype: str = "single"  # single | multi | judge | essay
    title: Annotated[str, StringConstraints(max_length=MAX_TITLE_LENGTH)]
    options: list[Annotated[str, StringConstraints(max_length=MAX_OPTION_LENGTH)]] = []
    answer: Annotated[str, StringConstraints(max_length=MAX_TITLE_LENGTH)] = "A"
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
    bank_course_id: str | None = None
    document_id: str | None = None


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
    # 所属题库课程（空串 = 独立题库）
    bank_course_id: str = ""
    bank_course_name: str = ""
    chapter_order: int = 0
    sort_order: int = 0
    # 历史兼容字段（旧版章节刷题挂靠）
    document_id: str = ""
    document_title: str = ""
    course_title: str = ""
    chapter_label: str = ""


class BankLinkedCourseOptionOut(BaseModel):
    """题库课程可选关联的学习课程。"""

    course_id: str
    course_title: str
    status: str = ""


class BankCourseCreateIn(BaseModel):
    name: str
    description: str = ""
    linked_course_id: str = ""

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("题库课程名称不能为空")
        return s[:200]

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str) -> str:
        return (v or "").strip()[:1000]

    @field_validator("linked_course_id")
    @classmethod
    def _clean_linked(cls, v: str) -> str:
        return (v or "").strip()[:32]


class BankCourseUpdateIn(BaseModel):
    name: str | None = None
    description: str | None = None
    linked_course_id: str | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("题库课程名称不能为空")
        return s[:200]

    @field_validator("description")
    @classmethod
    def _clean_desc(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip()[:1000]

    @field_validator("linked_course_id")
    @classmethod
    def _clean_linked(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip()[:32]


class BankCourseReorderIn(BaseModel):
    bank_ids: list[str] = Field(default_factory=list)


class BankListOrderItem(BaseModel):
    kind: Literal["course", "bank"]
    id: str


class BankListReorderIn(BaseModel):
    items: list[BankListOrderItem] = Field(default_factory=list)
    course_chapters: dict[str, list[str]] = Field(default_factory=dict)


class BankCourseOut(BaseModel):
    id: str
    name: str
    description: str = ""
    linked_course_id: str = ""
    linked_course_title: str = ""
    sort_order: int = 0
    chapter_count: int = 0
    created_at: str
    updated_at: str = ""
    stats: BankStatsOut
    chapters: list[BankOut] = Field(default_factory=list)


class BankChapterOptionOut(BaseModel):
    """章节题库挂靠可选项：Document → Course，跳过孤儿。"""

    document_id: str
    document_title: str
    chapter_index: int
    course_id: str
    course_title: str


class BankQuestionMarkIn(BaseModel):
    """题目标记切换：至少提供一个字段。"""

    is_favorite: bool | None = None
    is_key: bool | None = None
    is_slain: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self):
        if self.is_favorite is None and self.is_key is None and self.is_slain is None:
            raise ValueError("至少需要提供 is_favorite / is_key / is_slain 中的一个字段")
        return self


class BankQuestionMarkOut(BaseModel):
    ok: bool = True
    question: BankWrongQuestionOut


class BankAiFillIn(BaseModel):
    scope: Literal["missing", "all"] = "missing"
    style: Literal["minimal", "normal"] = "normal"
    limit: int = Field(default=20, ge=1, le=20)


class BankAiFillOut(BaseModel):
    updated: int = 0
    failed: int = 0
    remaining: int = 0
    errors: list[str] = Field(default_factory=list)


class KnowledgePointTargetOut(BaseModel):
    """可关联知识点目标：联表 KnowledgePoint → Document → Course（跳过孤儿）。"""

    id: str
    title: str
    document_id: str
    document_title: str
    course_id: str
    course_title: str


class BankQuestionKnowledgePointIn(BaseModel):
    knowledge_point_id: str = ""  # 空串表示解除关联


class BankQuestionKnowledgePointOut(BaseModel):
    ok: bool = True
    question: BankWrongQuestionOut


class BankKnowledgeReportItem(BaseModel):
    knowledge_point_id: str
    title: str
    total_questions: int
    answered: int
    wrong: int
    accuracy: float


class BankKnowledgeReportOut(BaseModel):
    items: list[BankKnowledgeReportItem]


class BankAiLinkKnowledgePointsIn(BaseModel):
    scope: Literal["wrong_unlinked", "unlinked", "wrong"] = "wrong_unlinked"
    limit: int = Field(default=20, ge=1, le=20)


class BankAiLinkKnowledgePointsOut(BaseModel):
    linked: int = 0
    failed: int = 0
    remaining: int = 0
    errors: list[str] = Field(default_factory=list)


class BankRoundRequest(BaseModel):
    mode: str = Field(
        default="all",
        pattern="^(all|random|new|wrong|today_wrong|speed|recite|exam|essay)$",
    )
    size: int = Field(default=20, ge=1, le=500)

    @model_validator(mode="after")
    def _check_size_limit(self):
        limit = 500 if self.mode == "exam" else 100
        if self.size > limit:
            raise ValueError(f"size 上限为 {limit}（当前模式：{self.mode}）")
        return self


class BankCourseRoundRequest(BankRoundRequest):
    """跨章节抽轮请求：bank_ids 为空/None 时取课程全部章节。"""

    bank_ids: list[str] | None = None


class BankRoundOut(BaseModel):
    bank_id: str
    mode: str
    questions: list[BankQuestionOut]
    # wrong / today_wrong 模式下 = 对应候选池总量（供「再来一轮」判断）
    wrong_pool_size: int


class BankAttemptRequest(BaseModel):
    question_id: str
    content: list[Annotated[str, StringConstraints(max_length=64_000)]] = Field(
        default_factory=list, max_length=64
    )  # 提交字母，多选 ["A","C"]；主观题 [作答原文]
    is_doubtful: bool = False
    # 主观题自评：None=仅核对参考答案不落库（grade_pending）；True/False=按自评落库
    self_passed: bool | None = None
    # issue 07：可选作答 ID（请求/重试/云端备份贯穿同一 ID）；缺省由服务端生成
    attempt_id: str | None = Field(default=None, max_length=64)
