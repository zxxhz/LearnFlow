"""桌面端本地学习空间适配器（批次 0.2）。

只绑定本地工作空间标识、本机数据目录和现有桌面会话工厂；
不读取全局固定路径以外的租户配置，不在此处初始化/迁移数据库。
"""
from __future__ import annotations

from pathlib import Path

from learnflow_core.workspace import BaseLearningWorkspace

from app.core.config import settings


def _local_session_factory():
    # 延迟导入：仅真正调用 session() 时才触碰现有桌面会话工厂
    from app.core.db import async_session_factory

    return async_session_factory()


class LocalLearningWorkspace(BaseLearningWorkspace):
    def __init__(self, files_root: Path | str | None = None, session_gen: int = 0) -> None:
        super().__init__(
            workspace_id="local",
            session_gen=session_gen,
            files_root=files_root if files_root is not None else settings.data_dir,
            session_factory=_local_session_factory,
            secret_box=None,
            llm_client_factory=None,
            task_scheduler=None,
        )


def get_local_workspace() -> LocalLearningWorkspace:
    return LocalLearningWorkspace()
