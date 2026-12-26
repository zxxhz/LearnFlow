"""文档改写保护：导入文档保留原文，禁止重新生成或段落修订改写。

界面接口与助教工具可能走不同调用链，保护必须放在服务入口（pipeline / revision / quiz），
不能只依赖 HTTP 层的前置检查。
"""
from __future__ import annotations


class ImportedDocumentError(ValueError):
    """导入文档被禁止改写。"""


IMPORTED_REGEN_MESSAGE = "导入的文档保留原文，不支持重新生成；如需 AI 重写，请新建课程后学习。"
IMPORTED_REVISE_MESSAGE = "导入的文档保留原文，不支持 AI 修订重写。"


def ensure_document_mutable(doc, *, action: str = "regenerate") -> None:
    """导入文档（source == 'imported'）拒绝任何改写，抛出 ImportedDocumentError。"""
    if getattr(doc, "source", None) == "imported":
        raise ImportedDocumentError(
            IMPORTED_REVISE_MESSAGE if action == "revise" else IMPORTED_REGEN_MESSAGE
        )
