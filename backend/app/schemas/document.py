import json

from pydantic import BaseModel, field_validator

from app.schemas.common import ORMModel


class DocumentOut(ORMModel):
    id: str
    course_id: str
    chapter_index: int
    title: str
    version: int
    status: str
    source: str = "generated"
    summary: str | None
    updated_at: str


class SectionOut(BaseModel):
    id: str
    order_index: int
    block_type: str
    heading_path: list[str] = []

    @field_validator("heading_path", mode="before")
    @classmethod
    def _parse(cls, v):
        if isinstance(v, str):
            return json.loads(v) if v else []
        return v


class DocumentContentOut(BaseModel):
    document: DocumentOut
    markdown: str
    blocks: list[SectionOut]


class CompareHighlightItem(BaseModel):
    section_id: str
    exact: str
    prefix: str = ""
    suffix: str = ""
    start_offset: int = 0
    end_offset: int = 0
    note: str = ""
    color: str = "yellow"
    is_matched: bool = False


class HighlightComparisonOut(BaseModel):
    user_highlight_count: int
    ai_candidate_count: int
    matched_count: int
    missed_count: int
    summary: str
    candidates: list[CompareHighlightItem]


class SectionReviseRequest(BaseModel):
    instruction: str
    apply: bool = False
    revised_markdown: str | None = None
    # 预览阶段返回的文档基准版本与段落内容哈希；应用时回传用于并发冲突检测
    base_version: int | None = None
    section_hash: str | None = None


class SectionPracticeImpact(BaseModel):
    """单段修订波及的下游练习（知识点级汇总，供前端一致性提醒）。"""

    kp_id: str
    kp_title: str
    exercise_count: int
    language: str = "python"


class SectionReviseResponse(BaseModel):
    section_id: str
    original_markdown: str
    verification_status: str  # confirmed_error | improved | verified_correct
    explanation: str
    revised_markdown: str
    applied: bool = False
    updated_full_markdown: str | None = None
    # 预览阶段返回：文档基准版本与目标段落内容哈希（应用时回传以检测并发修改）
    document_version: int | None = None
    section_hash: str | None = None
    # apply 成功后返回：该段落挂载的知识点及其练习数量（空 = 无下游练习）
    affected_practice: list[SectionPracticeImpact] = []
