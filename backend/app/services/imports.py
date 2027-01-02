"""桌面 Markdown 导入服务：统一复用共享包 learnflow_core.imports。

保留原模块路径，桌面 API 与助教工具继续从本模块导入；切章/切片实现与云端一致。
"""
from learnflow_core.imports import (  # noqa: F401
    IMPORT_FORMAT_VERSION,
    IMPORT_TTL_SECONDS,
    MAX_FILES,
    MAX_FILE_BYTES,
    MD_EXTENSIONS,
    HeadingHit,
    ImportChapterSpec,
    ImportSpec,
    build_markdown_analysis,
    decode_text,
    default_import_title,
    detect_chapters,
    normalize,
    parse_import_spec,
    safe_filename,
    sha256_hex,
    slice_import_chapters,
    slice_text,
)

__all__ = [
    "IMPORT_FORMAT_VERSION",
    "IMPORT_TTL_SECONDS",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MD_EXTENSIONS",
    "HeadingHit",
    "ImportChapterSpec",
    "ImportSpec",
    "build_markdown_analysis",
    "decode_text",
    "default_import_title",
    "detect_chapters",
    "normalize",
    "parse_import_spec",
    "safe_filename",
    "sha256_hex",
    "slice_import_chapters",
    "slice_text",
]
