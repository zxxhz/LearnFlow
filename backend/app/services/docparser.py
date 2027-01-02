"""桌面文档块解析服务：统一复用共享包 learnflow_core.docparser。

保留原模块路径与导出符号，解析规则与云端完全一致。
"""
from learnflow_core.docparser import (  # noqa: F401
    BLOCK_TYPES,
    ParsedBlock,
    build_heading_path,
    chapter_outline_points,
    content_hash,
    normalize_text,
    parse_blocks,
)

__all__ = [
    "BLOCK_TYPES",
    "ParsedBlock",
    "build_heading_path",
    "chapter_outline_points",
    "content_hash",
    "normalize_text",
    "parse_blocks",
]
