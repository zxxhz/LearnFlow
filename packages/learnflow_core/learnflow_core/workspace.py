"""学习空间（LearningWorkspace）精简契约。

共享用例显式接收 LearningWorkspace，不读取全局配置、全局会话工厂或固定目录。
真实新会话与租户库初始化留待批次 0.3；当前适配器仅负责身份、代次与目录/会话工厂绑定。
"""
from __future__ import annotations

from pathlib import PurePosixPath
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable


class WorkspaceError(RuntimeError):
    """学习空间契约错误。"""


class WorkspaceNotReadyError(WorkspaceError):
    """当前批次尚未接入真实会话/数据库。"""


def resolve_workspace_file(files_root: Path | str, relative_path: str) -> Path:
    """把库内纯 POSIX 相对路径解析到 files_root 内，拒绝越界与绝对路径。"""
    raw = str(relative_path or "")
    if not raw or "\\" in raw or ":" in raw or "\x00" in raw:
        raise WorkspaceError(f"非法工作区文件路径：{raw!r}")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in raw.split("/")):
        raise WorkspaceError(f"非法工作区文件路径：{raw!r}")
    root = Path(files_root).resolve()
    target = (root / Path(*pure.parts)).resolve()
    try:
        target.relative_to(root)
    except ValueError as e:
        raise WorkspaceError(f"工作区文件路径越界：{raw!r}") from e
    return target


@runtime_checkable
class LearningWorkspace(Protocol):
    workspace_id: str
    session_gen: int
    files_root: Path
    secret_box: Any
    llm_client_factory: Any
    task_scheduler: Any

    def session(self) -> Any:
        """返回当前学习库会话（AsyncSession）；未接入时抛出 WorkspaceNotReadyError。"""
        ...

    def resolve_file(self, relative_path: str) -> Path:
        ...


class BaseLearningWorkspace:
    """适配器共用基类：只绑定元数据与会话工厂，不主动创建目录或数据库。"""

    def __init__(
        self,
        *,
        workspace_id: str,
        session_gen: int,
        files_root: Path | str,
        session_factory: Optional[Any] = None,
        secret_box: Any = None,
        llm_client_factory: Any = None,
        task_scheduler: Any = None,
    ) -> None:
        self.workspace_id = str(workspace_id)
        self.session_gen = int(session_gen)
        self.files_root = Path(files_root)
        self._session_factory = session_factory
        self.secret_box = secret_box
        self.llm_client_factory = llm_client_factory
        self.task_scheduler = task_scheduler

    def session(self) -> Any:
        if self._session_factory is None:
            raise WorkspaceNotReadyError(
                f"学习空间 {self.workspace_id!r} 的会话尚未接入（留待批次 0.3）"
            )
        return self._session_factory()

    def resolve_file(self, relative_path: str) -> Path:
        return resolve_workspace_file(self.files_root, relative_path)
