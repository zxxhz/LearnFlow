"""云端租户学习空间适配器（批次 0.3a-1）。

绑定认证后的租户工作空间标识、会话代次与受管目录；``session()`` 惰性返回
``tenant_engine_pool.session(...)`` 异步上下文（仅构造对象不建目录不建库，进入时才校验身份与初始化）。
本适配器绝不回退到旧 ``relay.db``，也不主动创建目录。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from learnflow_core.secretbox import EnvSecretBox
from learnflow_core.workspace import BaseLearningWorkspace, WorkspaceError

from server.tenancy import get_current_auth, get_current_user_id, get_tenants_root
from server.tenant_db import tenant_engine_pool


def _safe_user_component(user_id: str) -> str:
    safe = "".join(ch for ch in str(user_id) if ch.isalnum() or ch in ("-", "_"))
    if not safe or safe != user_id:
        raise WorkspaceError(f"非法租户标识：{user_id!r}")
    return safe


class ServerLearningWorkspace(BaseLearningWorkspace):
    def __init__(self, user_id: str, session_gen: int = 0, secret_box: Any = None) -> None:
        safe = _safe_user_component(user_id)
        self.user_id = safe
        # 约定云端受管文件目录；不 mkdir，不初始化 relay.db / learnflow.db
        files_root: Path = get_tenants_root() / safe / "files"
        super().__init__(
            workspace_id=str(user_id),
            session_gen=session_gen,
            files_root=files_root,
            session_factory=None,
            secret_box=secret_box if secret_box is not None else EnvSecretBox.from_env(),
            llm_client_factory=None,
            task_scheduler=None,
        )

    def session(self) -> Any:
        expected = self.session_gen if self.session_gen > 0 else None
        return tenant_engine_pool.session(self.user_id, expected_session_gen=expected)


def get_current_server_workspace(session_gen: int = 0) -> ServerLearningWorkspace:
    uid = get_current_user_id()
    if not uid:
        raise WorkspaceError("缺少已认证租户身份")
    effective_gen = int(session_gen)
    if effective_gen <= 0:
        auth = get_current_auth() or {}
        try:
            effective_gen = int(auth.get("session_gen") or 0)
        except (TypeError, ValueError):
            effective_gen = 0
    return ServerLearningWorkspace(uid, session_gen=effective_gen)
