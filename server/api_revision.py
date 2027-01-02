"""云端知识点查询与选段修订路由（对齐现有桌面前端 DTO）。"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from server.api_generation import _error_json, _model_error_response
from server.course_store import fetch_document
from server.knowledge_store import (
    knowledge_point_out,
    list_knowledge_points,
)
from server.model_client import ModelError
from server.revision_service import (
    RevisionConflictError,
    RevisionImportedError,
    RevisionInvalidError,
    RevisionNotFoundError,
    apply_section_revision,
    preview_section_revision,
)
from server.tenant_config import ModelConfigError
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_revision")

router = APIRouter(tags=["revision"])


class SectionReviseIn(BaseModel):
    instruction: str = ""
    apply: bool = False
    revised_markdown: Optional[str] = None
    base_version: Optional[int] = None
    section_hash: Optional[str] = None


@router.get("/api/documents/{document_id}/knowledge-points")
async def get_document_knowledge_points(document_id: str):
    workspace = get_current_server_workspace()
    async with workspace.session() as db:
        doc = await fetch_document(db, document_id)
        if doc is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        rows = await list_knowledge_points(db, document_id)
        return [knowledge_point_out(r) for r in rows]


@router.post("/api/documents/{document_id}/sections/{section_id}/revise")
async def revise_section(
    document_id: str,
    section_id: str,
    body: SectionReviseIn,
):
    workspace = get_current_server_workspace()
    if not body.apply:
        try:
            return await preview_section_revision(
                workspace, document_id, section_id, body.instruction
            )
        except RevisionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (RevisionImportedError, RevisionInvalidError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ModelConfigError as exc:
            return _model_error_response(exc)
        except ModelError as exc:
            return _error_json(exc.http_status, exc.code, exc.message)
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("选段修订预览失败")
            return _error_json(502, "REVISE_FAILED", "选段修订失败，请稍后重试")

    try:
        return await apply_section_revision(
            workspace,
            document_id,
            section_id,
            body.revised_markdown or "",
            base_version=body.base_version,
            section_hash=body.section_hash,
        )
    except RevisionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RevisionImportedError, RevisionInvalidError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001
        logger.exception("应用选段修订失败")
        raise HTTPException(status_code=503, detail="保存修订失败，请稍后重试")


__all__ = ["router"]
