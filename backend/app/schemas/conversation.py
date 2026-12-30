import json
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import ORMModel


class MessageOut(ORMModel):
    id: str
    conversation_id: str
    role: str
    content: str
    meta: dict[str, Any] = Field(default_factory=dict)
    created_at: str

    @field_validator("meta", mode="before")
    @classmethod
    def _parse_meta(cls, v: Any) -> dict[str, Any]:
        if isinstance(v, dict):
            return v
        if isinstance(v, str) and v.strip():
            try:
                parsed = json.loads(v)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:  # noqa: BLE001
                return {}
        return {}


class MessageCreate(BaseModel):
    # 长度上限：防一条超长提问被 30 轮历史反复原样带入撑爆上下文（v0.5.1 体检 P2）
    content: str = Field(max_length=8000)
