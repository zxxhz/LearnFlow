"""桌面端同步元数据与正文版次表（批次 5 第二轮）。"""
from __future__ import annotations

from sqlalchemy import Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, utcnow_iso


class SyncBase(Base):
    __tablename__ = "sync_bases"

    domain: Mapped[str] = mapped_column(String(40), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    base_revision: Mapped[str] = mapped_column(String(80), default="")
    base_digest: Mapped[str] = mapped_column(String(128), default="")
    base_snapshot: Mapped[str] = mapped_column(Text, default="null")
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)


class SyncConflict(Base):
    __tablename__ = "sync_conflicts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    domain: Mapped[str] = mapped_column(String(40), index=True)
    entity_id: Mapped[str] = mapped_column(String(128), index=True)
    kind: Mapped[str] = mapped_column(String(40), default="fields")
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    local_json: Mapped[str] = mapped_column(Text, default="null")
    remote_json: Mapped[str] = mapped_column(Text, default="null")
    base_json: Mapped[str] = mapped_column(Text, default="null")
    base_revision: Mapped[str] = mapped_column(String(80), default="")
    local_revision: Mapped[str] = mapped_column(String(80), default="")
    remote_revision: Mapped[str] = mapped_column(String(80), default="")
    resolution: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    resolved_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    resolved_revision: Mapped[str] = mapped_column(String(80), default="")
    resolved_payload_json: Mapped[str] = mapped_column(Text, default="null")
    resolved_deleted: Mapped[int] = mapped_column(Integer, default=0)
    resolved_uploaded: Mapped[int] = mapped_column(Integer, default=0)


class SyncOperation(Base):
    __tablename__ = "sync_operations"

    operation_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    input_digest: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(20), default="ok")
    response_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)


class SyncCursor(Base):
    __tablename__ = "sync_cursors"

    domain: Mapped[str] = mapped_column(String(40), primary_key=True)
    cursor: Mapped[str] = mapped_column(String(128), default="")
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)


class SyncBinding(Base):
    """本机同步元数据当前绑定的规范 server_url + account_id。"""

    __tablename__ = "sync_binding"

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default="local")
    server_url: Mapped[str] = mapped_column(String(500), default="")
    account_id: Mapped[str] = mapped_column(String(128), default="")
    device_id: Mapped[str] = mapped_column(String(128), default="")
    bound_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)


class DocumentVersion(Base):
    __tablename__ = "document_versions"

    document_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    file_path: Mapped[str] = mapped_column(String(500), default="")
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[str] = mapped_column(String(40), default=utcnow_iso)
