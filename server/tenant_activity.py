"""租户在途请求计数（上传、导出、同步、流式响应等）。

删除租户前等待该账号所有已通过鉴权的请求退出，避免关闭连接/删除目录时
仍有请求在写文件或迟到创建目录。计数使用线程锁，兼容同步测试客户端与
服务端事件循环。
"""
from __future__ import annotations

import asyncio
import threading
from typing import Optional


class TenantActivityTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def enter(self, user_id: str) -> None:
        uid = str(user_id)
        with self._lock:
            self._counts[uid] = int(self._counts.get(uid, 0)) + 1

    def leave(self, user_id: str) -> None:
        uid = str(user_id)
        with self._lock:
            current = int(self._counts.get(uid, 0)) - 1
            if current <= 0:
                self._counts.pop(uid, None)
            else:
                self._counts[uid] = current

    def count(self, user_id: str) -> int:
        with self._lock:
            return int(self._counts.get(str(user_id), 0))

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    async def wait_idle(self, user_id: str, timeout: Optional[float] = 10.0) -> bool:
        """等待在途请求结束；超时返回 False（调用方应保留删除中状态）。"""
        uid = str(user_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout) if timeout is not None else None
        while self.count(uid) > 0:
            if deadline is not None and loop.time() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True


tenant_activity = TenantActivityTracker()

__all__ = ["TenantActivityTracker", "tenant_activity"]
