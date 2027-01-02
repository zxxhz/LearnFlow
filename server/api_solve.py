"""云端拍照解题（图片经受限子进程解析，视觉模型流式经 ModelCaller 记录用量）。"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from learnflow_core.media import MAX_IMAGE_BYTES, build_vision_messages
from learnflow_core.prompt import render_prompt
from learnflow_core.recompute import RecomputeKind

from server.api_generation import _model_error_response
from server.api_import_media import _recompute_http_error
from server.model_client import ModelCaller, ModelError
from server.recompute_service import RecomputeFailedError, run_recompute
from server.sync_model_tasks import finish_sync_model_task, start_sync_model_task
from server.tenant_config import ModelConfigError, load_llm_runtime_config
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_solve")

router = APIRouter(tags=["solve"])

MAX_SOLVE_IMAGES = 3

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _read_upload_bytes(
    upload: UploadFile, name: str, max_bytes: int, too_large_detail: str
) -> bytes:
    if upload.size is not None and upload.size > max_bytes:
        raise HTTPException(status_code=400, detail=too_large_detail)
    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(256 * 1024):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=400, detail=too_large_detail)
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/api/solve/photo")
async def solve_photo_route(
    images: list[UploadFile] = File(...),
    hint: str = Form(""),
):
    workspace = get_current_server_workspace()
    if not images:
        raise HTTPException(status_code=400, detail="请先拍照或选择图片")
    if len(images) > MAX_SOLVE_IMAGES:
        raise HTTPException(
            status_code=400, detail=f"最多上传 {MAX_SOLVE_IMAGES} 张图片"
        )
    raws: list[bytes] = []
    for i, upload in enumerate(images):
        name = upload.filename or f"image_{i + 1}"
        ctype = (upload.content_type or "").lower()
        if not ctype.startswith("image/"):
            raise HTTPException(
                status_code=400,
                detail=f"第 {i + 1} 个文件不是图片（收到：{name}），仅支持拍照或图片上传",
            )
        if ctype in ("image/svg+xml", "image/svg", "image/x-ms-bmp") or ctype.endswith("/svg"):
            raise HTTPException(
                status_code=400,
                detail=f"第 {i + 1} 个文件是矢量图（{name}），请转换为 JPG/PNG 后上传",
            )
        too_large = f"第 {i + 1} 张图片超过 10MB 上限（{name}），请拍摄后适当裁剪再上传"
        raw = await _read_upload_bytes(upload, name, MAX_IMAGE_BYTES, too_large)
        if not raw:
            raise HTTPException(
                status_code=400, detail=f"第 {i + 1} 个文件为空（{name}）"
            )
        raws.append(raw)

    data_urls: list[str] = []
    for i, raw in enumerate(raws):
        try:
            output = await run_recompute(
                RecomputeKind.IMAGE_PARSE,
                workspace.workspace_id,
                raw,
                {"index": i},
            )
        except RecomputeFailedError as exc:
            raise _recompute_http_error(
                exc, "图片解析失败，请确认文件为有效照片（JPG/PNG）"
            ) from exc
        data_url = output.get("data_url") if isinstance(output, dict) else None
        if not isinstance(data_url, str) or not data_url:
            raise HTTPException(
                status_code=400, detail="图片解析失败，请确认文件为有效照片（JPG/PNG）"
            )
        data_urls.append(data_url)

    try:
        config = await load_llm_runtime_config(workspace, scene="vision", fallback_scene="chat")
    except ModelConfigError as exc:
        return _model_error_response(exc)

    hint_clean = (hint or "").strip()[:2000]
    system_prompt = render_prompt("solve_photo", HINT=hint_clean or "（未填写）")
    instruction = (
        f"以下是 {len(data_urls)} 张题目照片，请按系统规则直接给出答案与分步解析。"
        f"用户附加说明：{hint_clean or '无'}"
    )
    messages = build_vision_messages(system_prompt, instruction, data_urls)
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="solve_photo",
        operation="solve_photo",
        request_json={"images": len(data_urls), "hint_len": len(hint_clean)},
    )
    caller = ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=task_id,
        step_id=step_id,
        config=config,
        operation="solve_photo",
        round=1,
    )

    async def gen():
        error_text = None
        try:
            async for ev in caller.stream_chat(messages):
                if ev.get("type") == "delta" and ev.get("text"):
                    yield _sse({"type": "delta", "text": str(ev["text"])})
            yield _sse({"type": "done"})
        except asyncio.CancelledError:
            error_text = "拍照解题请求已取消"
            raise
        except ModelError as exc:
            error_text = exc.message
            yield _sse({"type": "error", "detail": exc.message})
            return
        except Exception:  # noqa: BLE001
            logger.exception("云端拍照解题流异常")
            error_text = "解答服务中断，请稍后重试"
            yield _sse({"type": "error", "detail": error_text})
            return
        finally:
            await finish_sync_model_task(workspace, task_id, step_id, error=error_text)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


__all__ = ["router"]
