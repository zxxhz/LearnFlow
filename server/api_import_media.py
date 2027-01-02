"""云端 PDF / 图片导入转写路由（沿用桌面前端转写接口）。

- 解析/压缩/栅格化经共享 ``LocalSubprocessRecomputeScheduler`` 在受预算约束的
  子进程中执行，硬超时终止并回收；
- 视觉转写模型配置读取租户 ``tenant_settings``/``tenant_secrets``，模型调用
  通过 ``ModelCaller`` 记录 attempt 用量；
- 纯文本层 PDF 无需模型即可导入；扫描版/图片需要租户已配置云端模型。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from learnflow_core.imports import MAX_FILE_BYTES, safe_filename
from learnflow_core.media import MAX_IMAGE_BYTES, MAX_OCR_PAGES, build_vision_messages
from learnflow_core.prompt import render_prompt
from learnflow_core.recompute import RecomputeKind

from server.api_generation import _error_json, _model_error_response
from server.model_client import ModelCaller, ModelError
from server.recompute_service import RecomputeFailedError, run_recompute
from server.sync_model_tasks import finish_sync_model_task, start_sync_model_task
from server.tenant_config import (
    LLMRuntimeConfig,
    ModelConfigError,
    load_llm_runtime_config,
)
from server.workspace import get_current_server_workspace

logger = logging.getLogger("server.api_import_media")

router = APIRouter(tags=["imports-media"])

MAX_PHOTO_IMAGES = 8
MAX_PDF_FILES = 3


async def _read_upload_bytes(
    f: UploadFile, name: str, max_bytes: int, too_large_detail: str
) -> bytes:
    if f.size is not None and f.size > max_bytes:
        raise HTTPException(status_code=400, detail=too_large_detail)
    chunks: list[bytes] = []
    total = 0
    while chunk := await f.read(256 * 1024):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=400, detail=too_large_detail)
        chunks.append(chunk)
    return b"".join(chunks)


def _recompute_http_error(exc: RecomputeFailedError, fallback: str) -> HTTPException:
    msg = (exc.error or "").strip()
    if exc.status == "timeout" or "硬超时" in msg:
        return HTTPException(status_code=504, detail="解析超时，已终止超时任务，请稍后重试")
    if "排队超时" in msg or "资源繁忙" in msg:
        return HTTPException(status_code=503, detail="解析服务繁忙，请稍后重试")
    if "预算上限" in msg:
        return HTTPException(status_code=400, detail=msg)
    if "超过单次转写上限" in msg:
        return HTTPException(status_code=400, detail=msg)
    return HTTPException(status_code=400, detail=fallback)


async def _vision_transcribe_markdown(
    workspace: Any,
    config: LLMRuntimeConfig,
    data_urls: list[str],
    hint: str,
    source_label: str,
) -> str:
    task_id, step_id = await start_sync_model_task(
        workspace,
        kind="import_transcribe",
        operation="vision_transcribe",
        request_json={"source": source_label, "images": len(data_urls)},
        chapter_index=0,
    )
    system_prompt = render_prompt(
        "import_transcribe", HINT=(hint or "").strip()[:2000] or "（未填写）"
    )
    instruction = (
        f"请将以下 {len(data_urls)} 张{source_label}转写为 Markdown 学习材料，"
        "按系统规则处理（忠实转写 + 概念通俗解释扩充 + 例题补全解题过程）。"
    )
    messages = build_vision_messages(system_prompt, instruction, data_urls)
    caller = ModelCaller(
        user_id=workspace.workspace_id,
        session_gen=workspace.session_gen,
        task_id=task_id,
        step_id=step_id,
        config=config,
        chapter_index=0,
        operation="vision_transcribe",
        round=1,
    )
    try:
        content = await caller.call(
            messages, json_mode=False, temperature=None
        )
    except asyncio.CancelledError:
        await finish_sync_model_task(
            workspace, task_id, step_id, error="图片转写请求已取消"
        )
        raise
    except ModelError as exc:
        await finish_sync_model_task(workspace, task_id, step_id, error=exc.message)
        raise
    except Exception:  # noqa: BLE001
        logger.warning("视觉转写模型调用异常：%s", source_label, exc_info=True)
        await finish_sync_model_task(
            workspace, task_id, step_id, error="图片转写模型调用失败"
        )
        raise
    content = (content or "").strip()
    if not content:
        await finish_sync_model_task(
            workspace, task_id, step_id, error="模型未返回转写内容"
        )
        raise HTTPException(
            status_code=502, detail="AI 未能从图片中转写出内容，请尝试更清晰的页面图片"
        )
    await finish_sync_model_task(workspace, task_id, step_id)
    return content


def _vision_error_response(exc: ModelError) -> JSONResponse:
    return _error_json(
        exc.http_status,
        exc.code,
        f"图片转写失败：{exc.message}。若反复出现，请确认「设置」页配置的模型支持视觉（多模态）",
    )


@router.post("/api/courses/import/photo-transcribe")
async def import_photo_transcribe(
    images: list[UploadFile] = File(...),
    hint: str = Form(""),
):
    workspace = get_current_server_workspace()
    if not images:
        raise HTTPException(status_code=400, detail="请先拍照或选择图片")
    if len(images) > MAX_PHOTO_IMAGES:
        raise HTTPException(
            status_code=400, detail=f"最多上传 {MAX_PHOTO_IMAGES} 张图片"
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
        too_large = (
            f"第 {i + 1} 张图片超过 10MB 上限（{name}），请拍摄后适当裁剪再上传"
        )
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
        config = await load_llm_runtime_config(workspace, scene="vision", fallback_scene="generation")
    except ModelConfigError as exc:
        return _model_error_response(exc)
    try:
        content = await _vision_transcribe_markdown(
            workspace,
            config,
            data_urls,
            (hint or "").strip()[:2000],
            "书籍页面照片",
        )
    except ModelConfigError as exc:
        return _model_error_response(exc)
    except ModelError as exc:
        return _vision_error_response(exc)
    return {"content": content}


@router.post("/api/courses/import/pdf-transcribe")
async def import_pdf_transcribe(
    files: list[UploadFile] = File(...),
    hint: str = Form(""),
):
    workspace = get_current_server_workspace()
    if not files:
        raise HTTPException(status_code=400, detail="请选择至少一个 PDF 文件")
    if len(files) > MAX_PDF_FILES:
        raise HTTPException(
            status_code=400, detail=f"一次最多导入 {MAX_PDF_FILES} 个 PDF 文件"
        )
    hint = (hint or "").strip()[:2000]
    md_parts: list[str] = []
    config: Optional[LLMRuntimeConfig] = None

    for idx, f in enumerate(files):
        name = safe_filename(f.filename or f"document_{idx + 1}.pdf")
        if not name.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"仅支持 PDF 文件，收到：{name}")
        data = await _read_upload_bytes(
            f, name, MAX_FILE_BYTES, f"PDF过大（上限 5MB）：{name}"
        )
        if not data:
            raise HTTPException(status_code=400, detail=f"PDF 文件为空：{name}")

        try:
            extracted = await run_recompute(
                RecomputeKind.PDF_EXTRACT,
                workspace.workspace_id,
                data,
                {"mode": "text"},
            )
        except RecomputeFailedError as exc:
            raise _recompute_http_error(
                exc, f"PDF 无法解析（{name}）：文件可能已损坏或加密"
            ) from exc
        if not isinstance(extracted, dict):
            raise HTTPException(
                status_code=400, detail=f"PDF 无法解析（{name}）：文件可能已损坏或加密"
            )
        text = str(extracted.get("text") or "")
        needs_ocr = bool(extracted.get("needs_ocr"))
        if not needs_ocr:
            md_parts.append(text.strip())
            continue

        if config is None:
            try:
                config = await load_llm_runtime_config(workspace, scene="vision", fallback_scene="generation")
            except ModelConfigError as exc:
                return _model_error_response(exc)
        try:
            rendered = await run_recompute(
                RecomputeKind.PDF_RASTERIZE,
                workspace.workspace_id,
                data,
                {"max_pages": MAX_OCR_PAGES},
            )
        except RecomputeFailedError as exc:
            raise _recompute_http_error(
                exc, f"扫描版 PDF 页面渲染失败（{name}）"
            ) from exc
        data_urls = rendered.get("data_urls") if isinstance(rendered, dict) else None
        if not isinstance(data_urls, list) or not data_urls:
            raise HTTPException(
                status_code=400, detail=f"扫描版 PDF 页面渲染失败（{name}）"
            )
        try:
            md_parts.append(
                await _vision_transcribe_markdown(
                    workspace,
                    config,
                    [str(u) for u in data_urls],
                    hint,
                    f"扫描版 PDF（{name}）页面",
                )
            )
        except ModelConfigError as exc:
            return _model_error_response(exc)
        except ModelError as exc:
            return _vision_error_response(exc)

    content = "\n\n".join(p for p in md_parts if p).strip()
    if not content:
        raise HTTPException(status_code=400, detail="未能从 PDF 中提取到任何内容")
    return {"content": content}


__all__ = ["router"]
