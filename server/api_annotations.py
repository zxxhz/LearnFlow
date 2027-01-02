"""云端批注 CRUD 路由（租户 learnflow.db，DTO 对齐桌面与前端）。"""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, field_validator

from server.annotations_store import (
    annotation_out,
    create_annotation,
    delete_annotation,
    get_or_create_conversation,
    list_annotations,
    update_annotation,
)
from server.api_courses import _execute_write, _request_id
from server.course_store import canonical_digest, fetch_document
from server.workspace import get_current_server_workspace

router = APIRouter(tags=["annotations"])

AnnotationColor = Literal["yellow", "green", "blue", "pink"]
AnnotationStatus = Literal["active", "orphan"]


class AnchorIn(BaseModel):
    section_id: str
    exact: str
    prefix: str = ""
    suffix: str = ""
    start_offset: int = 0
    end_offset: int = 0

    @field_validator("exact")
    @classmethod
    def _exact_non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("划线内容为空")
        return v


class AnnotationCreate(AnchorIn):
    color: AnnotationColor = "yellow"
    note: Optional[str] = None


class AnnotationUpdate(BaseModel):
    color: Optional[AnnotationColor] = None
    note: Optional[str] = None
    status: Optional[AnnotationStatus] = None
    anchor: Optional[AnchorIn] = None


@router.get("/api/documents/{document_id}/annotations")
async def list_document_annotations(document_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        doc = await fetch_document(db, document_id)
        if doc is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        rows = await list_annotations(db, document_id)
        return [annotation_out(r) for r in rows]


@router.post("/api/documents/{document_id}/annotations")
async def create_document_annotation(
    document_id: str, body: AnnotationCreate, request: Request
):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {"document_id": document_id, "body": body.model_dump(mode="json")}
    )

    async def action(db):
        row, conv_id = await create_annotation(
            db,
            document_id,
            section_id=body.section_id,
            exact=body.exact,
            prefix=body.prefix,
            suffix=body.suffix,
            start_offset=body.start_offset,
            end_offset=body.end_offset,
            color=body.color,
            note=body.note,
        )
        return {
            "annotation": annotation_out(row),
            "conversation_id": conv_id,
        }, 200

    return await _execute_write(
        workspace,
        operation="annotations.create",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.patch("/api/annotations/{annotation_id}")
async def patch_annotation(
    annotation_id: str, body: AnnotationUpdate, request: Request
):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest(
        {
            "annotation_id": annotation_id,
            "body": body.model_dump(mode="json", exclude_unset=True),
        }
    )

    async def action(db):
        anchor = body.anchor.model_dump(mode="json") if body.anchor is not None else None
        row = await update_annotation(
            db,
            annotation_id,
            color=body.color,
            note=body.note,
            status=body.status,
            anchor=anchor,
        )
        return annotation_out(row), 200

    return await _execute_write(
        workspace,
        operation="annotations.update",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.delete("/api/annotations/{annotation_id}")
async def remove_annotation(annotation_id: str, request: Request):
    request_id = _request_id(request)
    workspace = get_current_server_workspace()
    digest = canonical_digest({"annotation_id": annotation_id})

    async def action(db):
        await delete_annotation(db, annotation_id)
        return {"ok": True}, 200

    return await _execute_write(
        workspace,
        operation="annotations.delete",
        request_id=request_id,
        input_digest=digest,
        action=action,
    )


@router.get("/api/annotations/{annotation_id}/conversation")
async def annotation_conversation(annotation_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        conv_id = await get_or_create_conversation(db, annotation_id)
        await db.commit()
    return {"conversation_id": conv_id}
