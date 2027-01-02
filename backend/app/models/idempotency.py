"""桌面端写请求幂等与 Markdown 导入确认记录（批次 1）。"""
from __future__ import annotations

from sqlalchemy import Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow_iso


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    operation: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    input_digest: Mapped[str] = mapped_column(String(64), default="")
    status_code: Mapped[int] = mapped_column(Integer, default=0)
    response_json: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)


class CourseImportRecord(Base):
    __tablename__ = "course_imports"

    import_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    spec_digest: Mapped[str] = mapped_column(String(64), default="")
    course_id: Mapped[str] = mapped_column(String(32), default="")
    response_json: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
