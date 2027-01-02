"""图片上传共用处理：校验、Pillow 缩放压缩、转 base64 data URL（供多模态 LLM 使用）。

压缩/转正/透明底逻辑统一复用共享包 ``learnflow_core.media``；本模块只保留
桌面端 UploadFile 级的大小/类型校验与 HTTP 错误映射。
"""
import logging

from fastapi import HTTPException, UploadFile

from learnflow_core.media import (
    MAX_IMAGE_BYTES,
    MediaError,
    build_vision_messages,
    compress_image_bytes_to_data_url,
)

logger = logging.getLogger(__name__)


def _check_image(upload: UploadFile, index: int) -> bytes:
    """校验并读取单张图片：先 seek 到尾部取真实大小再读，杜绝先整读进内存的 RAM 尖峰。"""
    name = upload.filename or f"image_{index + 1}"
    ctype = (upload.content_type or "").lower()
    if not ctype.startswith("image/"):
        raise HTTPException(status_code=400, detail=f"第 {index + 1} 个文件不是图片（收到：{name}），仅支持拍照或图片上传")
    # 显式拒绝矢量类型（v0.5.3 体检 P3）：此前靠 Pillow 解析失败兜底，方向对但依赖隐式行为
    if ctype in ("image/svg+xml", "image/svg", "image/x-ms-bmp") or ctype.endswith("/svg"):
        raise HTTPException(status_code=400, detail=f"第 {index + 1} 个文件是矢量图（{name}），请转换为 JPG/PNG 后上传")
    f = upload.file
    f.seek(0, 2)  # 文件部分是 SpooledTemporaryFile：先取大小再有界读取
    size = f.tell()
    f.seek(0)
    if size == 0:
        raise HTTPException(status_code=400, detail=f"第 {index + 1} 个文件为空（{name}）")
    if size > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"第 {index + 1} 张图片超过 10MB 上限（{name}），请拍摄后适当裁剪再上传",
        )
    return f.read(size)


def compress_to_data_urls(uploads: list[UploadFile], max_count: int) -> list[str]:
    """校验并压缩上传图片，返回 data URL 列表（image/jpeg;base64）。"""
    if not uploads:
        raise HTTPException(status_code=400, detail="请先拍照或选择图片")
    if len(uploads) > max_count:
        raise HTTPException(status_code=400, detail=f"最多上传 {max_count} 张图片")

    data_urls: list[str] = []
    for i, upload in enumerate(uploads):
        raw = _check_image(upload, i)
        try:
            data_urls.append(compress_image_bytes_to_data_url(raw, index=i))
        except MediaError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    return data_urls


__all__ = [
    "MAX_IMAGE_BYTES",
    "build_vision_messages",
    "compress_to_data_urls",
]
