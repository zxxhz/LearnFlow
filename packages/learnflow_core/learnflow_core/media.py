"""PDF 文本提取/扫描页栅格化与图片压缩的共享实现。

桌面后端与云端重计算子进程共用本模块，避免解析规则与像素/页数上限两处漂移。
Pillow / pypdfium2 按需延迟导入，共享包本身不强制安装重型解析依赖。
"""
from __future__ import annotations

import base64
import io

# 图片上传上限（与桌面端原 images.py 一致）
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 60_000_000
IMAGE_MAX_SIDE = 1600
IMAGE_JPEG_QUALITY = 82

# 扫描版 PDF 单次视觉转写的页数上限（讲义级分批导入）
MAX_OCR_PAGES = 16
PDF_RENDER_MAX_SIDE = 1600
PDF_MAX_RENDER_PIXELS = 40_000_000
PDF_JPEG_QUALITY = 82


class MediaError(ValueError):
    """可展示的媒体解析错误（不包含内部对象地址或堆栈）。"""


class MediaLimitError(MediaError):
    """超过页数/像素等明确预算上限。"""


def _open_pdf(data: bytes):
    import pypdfium2 as pdfium

    try:
        return pdfium.PdfDocument(data)
    except Exception as exc:  # noqa: BLE001
        raise MediaError("PDF 文件无法解析，可能已损坏或加密") from exc


def extract_pdf_text(data: bytes) -> tuple[str, int]:
    """提取 PDF 全部文本层，页间以空行连接。返回 (text, page_count)。"""
    doc = _open_pdf(data)
    try:
        parts: list[str] = []
        page_count = 0
        for page in doc:
            page_count += 1
            textpage = page.get_textpage()
            try:
                parts.append(textpage.get_text_bounded() or "")
            finally:
                textpage.close()
                page.close()
        return "\n\n".join(parts), page_count
    finally:
        doc.close()


def pdf_needs_ocr(text: str, page_count: int) -> bool:
    """判断 PDF 是否为扫描版/图片型：文本总量低于阈值（平均每页约 30 字符，下限 200）。"""
    return len((text or "").strip()) < max(200, page_count * 30)


def rasterize_pdf_to_data_urls(
    data: bytes, max_pages: int = MAX_OCR_PAGES
) -> list[str]:
    """逐页渲染为 JPEG data URL（长边 ~1600px），供视觉模型转写扫描版 PDF。"""
    doc = _open_pdf(data)
    try:
        page_count = len(doc)
        if page_count > max_pages:
            raise MediaLimitError(
                f"该扫描版 PDF 共 {page_count} 页，超过单次转写上限 {max_pages} 页，请拆分后分批导入"
            )
        data_urls: list[str] = []
        for page in doc:
            w, h = page.get_size()
            scale = PDF_RENDER_MAX_SIDE / max(w, h, 1.0)
            if w * h * scale * scale > PDF_MAX_RENDER_PIXELS:
                scale = (PDF_MAX_RENDER_PIXELS / (w * h)) ** 0.5
            bitmap = page.render(scale=scale)
            try:
                pil = bitmap.to_pil()
            finally:
                bitmap.close()
                page.close()
            if pil.mode != "RGB":
                pil = pil.convert("RGB")
            buf = io.BytesIO()
            pil.save(buf, format="JPEG", quality=PDF_JPEG_QUALITY)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            data_urls.append(f"data:image/jpeg;base64,{b64}")
        return data_urls
    finally:
        doc.close()


def compress_image_bytes_to_data_url(raw: bytes, *, index: int = 0) -> str:
    """校验并压缩单张图片字节为 JPEG data URL（EXIF 转正、透明底合成白底）。"""
    from PIL import Image, ImageOps

    try:
        img = Image.open(io.BytesIO(raw))
        if img.width * img.height > MAX_IMAGE_PIXELS:
            raise MediaLimitError(
                f"第 {index + 1} 张图片尺寸过大（{img.width}×{img.height}），请缩小后再上传"
            )
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "PA") or (
            img.mode == "P" and "transparency" in img.info
        ):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        if max(w, h) > IMAGE_MAX_SIDE:
            scale = IMAGE_MAX_SIDE / max(w, h)
            img = img.resize(
                (max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS
            )
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=IMAGE_JPEG_QUALITY)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"
    except MediaError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MediaError("图片解析失败，请确认文件为有效照片（JPG/PNG）") from exc


def build_vision_messages(
    system_prompt: str, instruction: str, data_urls: list[str]
) -> list[dict]:
    """构造多模态 messages：system + user（文本指令在前，图片 data URL 按序跟随）。"""
    content: list[dict] = [{"type": "text", "text": instruction}]
    for url in data_urls:
        content.append({"type": "image_url", "image_url": {"url": url}})
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": content},
    ]


__all__ = [
    "IMAGE_JPEG_QUALITY",
    "IMAGE_MAX_SIDE",
    "MAX_IMAGE_BYTES",
    "MAX_IMAGE_PIXELS",
    "MAX_OCR_PAGES",
    "PDF_JPEG_QUALITY",
    "PDF_MAX_RENDER_PIXELS",
    "PDF_RENDER_MAX_SIDE",
    "MediaError",
    "MediaLimitError",
    "build_vision_messages",
    "compress_image_bytes_to_data_url",
    "extract_pdf_text",
    "pdf_needs_ocr",
    "rasterize_pdf_to_data_urls",
]
