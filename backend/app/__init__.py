"""LearnFlow 桌面后端应用包。

源码直接启动时保证仓库内共享包 ``packages/learnflow_core`` 可导入（任意工作目录）；
打包安装或容器已安装共享包时优先使用已安装版本。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _ensure_shared_core_importable() -> None:
    if importlib.util.find_spec("learnflow_core") is not None:
        return
    candidate = Path(__file__).resolve().parents[2] / "packages" / "learnflow_core"
    if (candidate / "learnflow_core").is_dir():
        sys.path.insert(0, str(candidate))


_ensure_shared_core_importable()
