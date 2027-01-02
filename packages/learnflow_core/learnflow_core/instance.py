"""安装级非敏感实例标识：首次生成后落盘复用，重启稳定，不使用硬件信息。"""
from __future__ import annotations

import threading
import secrets
from pathlib import Path

_lock = threading.Lock()
INSTANCE_ID_FILENAME = "instance_id.txt"


def _valid(value: str) -> bool:
    v = (value or "").strip()
    return v.startswith("inst_") and 12 <= len(v) <= 96 and all(c.isalnum() or c in "_-" for c in v)


def ensure_instance_id(data_dir: Path | str) -> str:
    """读取或生成 ``<data_dir>/instance_id.txt``；不触碰任何业务数据库。"""
    root = Path(data_dir)
    path = root / INSTANCE_ID_FILENAME
    # 首版每个数据目录仅有一个服务进程，避免并发首访同时初始化。
    with _lock:
        try:
            current = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            root.mkdir(parents=True, exist_ok=True)
            current = "inst_" + secrets.token_hex(12)
            with path.open("x", encoding="utf-8") as out:
                out.write(current)
        if not _valid(current):
            raise RuntimeError("实例标识无效，请检查 instance_id.txt")
        return current
