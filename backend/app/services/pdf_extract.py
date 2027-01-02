"""轻量 PDF 提取（pypdfium2，Apache-2.0）：文本层直取 + 扫描版栅格化。

解析规则与页数/像素上限统一复用共享包 ``learnflow_core.media``，云端重计算
子进程使用同一实现，避免两端漂移。
"""
from fastapi import HTTPException

from learnflow_core.media import (
    MAX_OCR_PAGES,
    MediaError,
    extract_pdf_text,
    pdf_needs_ocr,
    rasterize_pdf_to_data_urls as _rasterize_pdf_to_data_urls,
)


def rasterize_pdf_to_data_urls(data: bytes, max_pages: int = MAX_OCR_PAGES) -> list[str]:
    """逐页渲染为 JPEG data URL（长边 ~1600px），供视觉模型转写扫描版 PDF。"""
    try:
        return _rasterize_pdf_to_data_urls(data, max_pages=max_pages)
    except MediaError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


__all__ = [
    "MAX_OCR_PAGES",
    "extract_pdf_text",
    "pdf_needs_ocr",
    "rasterize_pdf_to_data_urls",
]
