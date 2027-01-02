"""WebSocket 反向隧道核心管理器。

职责：
1. 监听并管理本地客户端通过 /ws/relay 建立的反向长连接。
2. 维护连接状态（在线/离线、最后心跳时间、客户端信息、能力标签）。
3. 提供 dispatch_request 接口：
   将云端收到的 API/AI 请求打包成 RPC 消息下发给本地客户端，
   并通过异步队列接收本地回传的流式 Chunks（如 SSE），实时 yield 供 StreamingResponse 转发给前端。
4. 提供超时检测、断线感知与异常恢复机制。
"""
import asyncio
import base64
import json
import logging
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from learnflow_core.sync_frames import Assembly, frames
from server.tenant_activity import tenant_activity
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import WebSocket, WebSocketDisconnect

from learnflow_core.relay_protocol import (
    HEARTBEAT_ONLY_MODE,
    NODE_PROTOCOLS,
    NODE_PROTOCOL_INFER_V1,
    PAIRED_MODE,
    SYNC_PROTOCOLS,
    SYNC_PROTOCOL_V1,
    negotiate_protocols,
    sanitize_inference_payload,
)
from learnflow_core.sync_core import SyncValidationError, validate_sync_frame_common

from server.admin_db import admin_db
from server.config import settings
from server.tenancy import get_current_user_id

logger = logging.getLogger("server.tunnel")


class WorkerOfflineError(Exception):
    """本地客户端 Worker 离线异常。"""
    pass


class WorkerRequestTimeoutError(Exception):
    """请求转发给本地 Worker 超时异常。"""
    pass


class InferenceError(Exception):
    """专用推理协议错误基类。"""

    code = "NODE_INFERENCE_ERROR"

    def __init__(self, message: str, detail: str = "", code: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail
        if code:
            self.code = code


class InferenceUnavailableError(InferenceError):
    code = "NODE_INFERENCE_UNAVAILABLE"


class InferenceTimeoutError(InferenceError):
    code = "NODE_INFERENCE_TIMEOUT"


class InferenceDisconnectedError(InferenceError):
    code = "NODE_INFERENCE_DISCONNECTED"


class InferenceRemoteError(InferenceError):
    code = "NODE_INFERENCE_REMOTE_ERROR"


# 下发本地 Worker 前必须剥离的代理链请求头。
# VPS 前置 TLS 终结层会为所有入站请求注入 X-Forwarded-For（真实客户端公网 IP），
# 若透传到本地后端，本地 uvicorn（proxy_headers 默认开启且放行回环来源）会采信该头
# 把请求来源改写为外部 IP，导致本地 _AccessGuard 将回环 worker 误判为"局域网设备"而 403。
_FORWARDED_HEADERS = frozenset({
    "x-forwarded-for",
    "x-real-ip",
    "x-forwarded-proto",
    "x-forwarded-host",
    "x-forwarded-port",
    "forwarded",
})

# 回传给云端调用方时需要丢弃的响应头（逐跳头与长度头由 ASGI 层自行生成）
_DROP_RESPONSE_HEADERS = frozenset({"transfer-encoding", "content-length", "connection"})


@dataclass
class WorkerConnection:
    worker_id: str
    websocket: WebSocket
    user_id: str = ""
    client_id: str = "learnflow-local"
    client_name: str = "本地客户端"
    version: str = "1.0.0"
    connected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_heartbeat: float = field(default_factory=time.time)
    capabilities: list[str] = field(default_factory=list)
    # 批次 5：配对设备身份与独立协议协商
    auth_kind: str = "legacy"  # legacy(测试) / legacy_unpaired / device
    paired: bool = False
    device_id: str = ""
    device_name: str = ""
    device_auth_gen: int = 0
    inference_granted: bool = False
    sync_granted: bool = False
    node_protocol: Optional[str] = None
    sync_protocol: Optional[str] = None
    hello_done: bool = False
    pending_infer: dict[str, asyncio.Queue] = field(default_factory=dict)
    sync_parts: Assembly = field(default_factory=lambda: Assembly("sync_request"))


class TunnelManager:
    """反向隧道全局管理器（按 API 用户归属隔离 Worker）。"""

    def __init__(self):
        self._workers: dict[str, WorkerConnection] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _scope_user(user_id: Optional[str]) -> Optional[str]:
        """未显式指定时优先使用当前请求用户；无请求上下文则返回 None（表示全局/任意）。"""
        if user_id is not None:
            return user_id
        try:
            return get_current_user_id()
        except Exception:  # noqa: BLE001
            return None

    def is_worker_online(self, user_id: Optional[str] = None) -> bool:
        """检查当前用户是否有活跃的本地 Worker（无上下文时检查任意 Worker）。"""
        scope = self._scope_user(user_id)
        now = time.time()
        for worker in self._workers.values():
            if now - worker.last_heartbeat < 60 and (scope is None or worker.user_id == scope):
                return True
        return False

    def has_worker_for_user(self, user_id: str) -> bool:
        now = time.time()
        return any(
            now - w.last_heartbeat < 60 and w.user_id == user_id for w in self._workers.values()
        )

    def get_user_worker_info(self, user_id: str) -> Optional[dict[str, Any]]:
        """返回指定用户当前活跃 Worker 的轻量设备元数据。"""
        now = time.time()
        for w in reversed(list(self._workers.values())):
            if now - w.last_heartbeat < 60 and w.user_id == user_id:
                return {
                    "client_name": w.client_name,
                    "version": w.version,
                    "connected_at": w.connected_at,
                    "last_heartbeat_seconds_ago": round(now - w.last_heartbeat, 1),
                }
        return None

    def get_active_worker(self, user_id: Optional[str] = None) -> Optional[WorkerConnection]:
        """获取当前用户最优活跃 Worker。"""
        scope = self._scope_user(user_id)
        now = time.time()
        for worker in reversed(list(self._workers.values())):
            if now - worker.last_heartbeat < 60 and (scope is None or worker.user_id == scope):
                return worker
        return None

    def _status_for_worker(self, active_worker: Optional[WorkerConnection]) -> dict[str, Any]:
        worker_info = None
        if active_worker:
            worker_info = {
                "worker_id": active_worker.worker_id,
                "user_id": active_worker.user_id,
                "client_id": active_worker.client_id,
                "client_name": active_worker.client_name,
                "version": active_worker.version,
                "connected_at": active_worker.connected_at,
                "last_heartbeat_seconds_ago": round(time.time() - active_worker.last_heartbeat, 1),
                "capabilities": active_worker.capabilities,
                "pending_requests_count": len(active_worker.pending_infer),
            }
        return {
            "online": active_worker is not None,
            "worker_count": 1 if active_worker else 0,
            "worker_info": worker_info,
        }

    def get_status(self, user_id: Optional[str] = None, aggregate: bool = False) -> dict[str, Any]:
        """获取隧道连接状态摘要；aggregate=True 或当前无用户上下文时汇总全部。"""
        scope = None if aggregate else self._scope_user(user_id)
        now = time.time()
        if scope is None:
            active_workers = [
                w for w in self._workers.values() if now - w.last_heartbeat < 60
            ]
            active_worker = active_workers[-1] if active_workers else None
            worker_info = None
            if active_worker:
                worker_info = {
                    "worker_id": active_worker.worker_id,
                    "user_id": active_worker.user_id,
                    "client_id": active_worker.client_id,
                    "client_name": active_worker.client_name,
                    "version": active_worker.version,
                    "connected_at": active_worker.connected_at,
                    "last_heartbeat_seconds_ago": round(now - active_worker.last_heartbeat, 1),
                    "capabilities": active_worker.capabilities,
                    "pending_requests_count": len(active_worker.pending_infer),
                }
            return {
                "online": bool(active_workers),
                "worker_count": len(active_workers),
                "worker_info": worker_info,
            }
        active_worker = self.get_active_worker(scope)
        return self._status_for_worker(active_worker)

    def get_aggregate_status(self) -> dict[str, Any]:
        return self.get_status(aggregate=True)

    def count_active_workers(self) -> int:
        now = time.time()
        return sum(1 for w in self._workers.values() if now - w.last_heartbeat < 60)

    async def register(
        self, websocket: WebSocket, client_info: dict, user_id: str = ""
    ) -> WorkerConnection:
        """注册新接入的本地客户端 Worker（绑定到所属 API 用户）。"""
        worker_id = uuid.uuid4().hex[:12]
        worker = WorkerConnection(
            worker_id=worker_id,
            websocket=websocket,
            user_id=str(user_id or ""),
            client_id=client_info.get("client_id", f"worker-{worker_id}"),
            client_name=client_info.get("client_name", "本地 LearnFlow 节点"),
            version=client_info.get("version", "1.0.0"),
            capabilities=client_info.get("capabilities", []),
            auth_kind=str(client_info.get("auth_kind") or "legacy"),
            paired=bool(client_info.get("paired")),
            device_id=str(client_info.get("device_id") or ""),
            device_name=str(client_info.get("device_name") or ""),
            device_auth_gen=int(client_info.get("device_auth_gen") or 0),
            inference_granted=bool(client_info.get("inference_granted")),
            sync_granted=bool(client_info.get("sync_granted")),
        )
        async with self._lock:
            self._workers[worker_id] = worker
        logger.info(
            "本地 Worker 连接注册成功: id=%s, user=%s, name=%s, version=%s",
            worker_id,
            worker.user_id,
            worker.client_name,
            worker.version,
        )
        return worker

    async def unregister(self, worker_id: str):
        """注销断开的本地 Worker 并唤醒所有挂起的请求（推理不重放）。"""
        async with self._lock:
            worker = self._workers.pop(worker_id, None)

        if worker:
            logger.warning("本地 Worker 断开注销: id=%s", worker_id)
            for req_id, q in list(worker.pending_infer.items()):
                await q.put(
                    (
                        "fatal",
                        {
                            "code": "NODE_INFERENCE_DISCONNECTED",
                            "message": "本地推理节点连接已断开，结果未知（不会自动重放）",
                            "detail": f"request_id={req_id}",
                        },
                    )
                )

    async def disconnect_user(self, user_id: str, reason: str = "access revoked") -> int:
        """主动关闭某用户的所有 Worker 连接（禁用/轮换/吊销 key 后立即生效）。"""
        async with self._lock:
            targets = [w for w in self._workers.values() if w.user_id == str(user_id)]
            for w in targets:
                self._workers.pop(w.worker_id, None)
        for w in targets:
            for req_id, q in list(w.pending_infer.items()):
                await q.put(
                    (
                        "fatal",
                        {
                            "code": "NODE_INFERENCE_DISCONNECTED",
                            "message": "账号授权已失效，推理连接已断开（结果未知，不会重放）",
                            "detail": f"request_id={req_id}",
                        },
                    )
                )
            try:
                await w.websocket.close(code=4401, reason=reason)
            except Exception:  # noqa: BLE001
                pass
        if targets:
            logger.info("已断开用户 %s 的 %d 个 Worker 连接", user_id, len(targets))
        return len(targets)

    async def disconnect_device(
        self, device_id: str, reason: str = "device revoked", close_code: int = 4403
    ) -> int:
        """关闭指定设备的活跃连接并终止在途推理（不重放）。"""
        if not device_id:
            return 0
        async with self._lock:
            targets = [w for w in self._workers.values() if w.device_id == device_id]
            for w in targets:
                self._workers.pop(w.worker_id, None)
        for w in targets:
            for req_id, q in list(w.pending_infer.items()):
                await q.put(
                    (
                        "fatal",
                        {
                            "code": "NODE_INFERENCE_DISCONNECTED",
                            "message": reason,
                            "detail": f"request_id={req_id}",
                        },
                    )
                )
            try:
                await w.websocket.close(code=close_code, reason=reason)
            except Exception:  # noqa: BLE001
                pass
        if targets:
            logger.info("已断开设备 %s 的 %d 个连接：%s", device_id, len(targets), reason)
        return len(targets)

    async def notify_device_updated(self, device: dict[str, Any], reason: str = "grants updated") -> int:
        """把最新授权与代次通知在线设备；撤销推理授权时中止在途推理。"""
        device_id = str(device.get("device_id") or "")
        if not device_id:
            return 0
        async with self._lock:
            targets = [w for w in self._workers.values() if w.device_id == device_id]
        for w in targets:
            w.device_auth_gen = int(device.get("auth_gen") or w.device_auth_gen)
            grants = device.get("grants") if isinstance(device.get("grants"), dict) else {}
            w.inference_granted = bool(grants.get("inference"))
            w.sync_granted = bool(grants.get("sync"))
            if not w.inference_granted:
                for req_id, q in list(w.pending_infer.items()):
                    try:
                        await w.websocket.send_text(
                            json.dumps({"type": "infer_cancel", "request_id": req_id})
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    await q.put(
                        (
                            "fatal",
                            {
                                "code": "NODE_INFERENCE_REVOKED",
                                "message": "推理授权已撤销，推理已取消",
                                "detail": f"request_id={req_id}",
                            },
                        )
                    )
            try:
                await w.websocket.send_text(
                    json.dumps(
                        {
                            "type": "device_updated",
                            "device_id": device_id,
                            "device_gen": w.device_auth_gen,
                            "grants": {
                                "sync": w.sync_granted,
                                "inference": w.inference_granted,
                            },
                            "reason": reason,
                        },
                        ensure_ascii=False,
                    )
                )
            except Exception:  # noqa: BLE001
                pass
        return len(targets)

    def _worker_is_active_inference(self, worker: WorkerConnection, user_id: Optional[str] = None) -> bool:
        if worker.auth_kind != "device" or not worker.device_id:
            return False
        if time.time() - worker.last_heartbeat >= 60:
            return False
        if not worker.hello_done or worker.node_protocol != NODE_PROTOCOL_INFER_V1:
            return False
        fresh = admin_db.validate_active_device(
            worker.device_id,
            expected_gen=worker.device_auth_gen,
            user_id=user_id or worker.user_id,
        )
        if not fresh:
            return False
        grants = fresh.get("grants") or {}
        return bool(grants.get("inference"))

    def is_device_online(self, user_id: str, device_id: str) -> bool:
        if not device_id:
            return False
        scope = self._scope_user(user_id)
        for worker in list(self._workers.values()):
            if scope is not None and worker.user_id != scope:
                continue
            if worker.auth_kind == "device" and worker.device_id == device_id:
                return True
        return False

    def has_inference_node(self, user_id: Optional[str] = None) -> bool:
        scope = self._scope_user(user_id)
        for worker in list(self._workers.values()):
            if scope is not None and worker.user_id != scope:
                continue
            if self._worker_is_active_inference(worker, scope):
                return True
        return False

    def get_inference_worker(self, user_id: Optional[str] = None) -> Optional[WorkerConnection]:
        scope = self._scope_user(user_id)
        for worker in reversed(list(self._workers.values())):
            if scope is not None and worker.user_id != scope:
                continue
            if self._worker_is_active_inference(worker, scope):
                return worker
        return None

    async def _handle_hello(self, worker: WorkerConnection, msg: dict[str, Any]) -> None:
        if worker.auth_kind != "device":
            # 兼容未配对节点：只能注册与心跳，不协商任何业务协议
            worker.hello_done = True
            worker.node_protocol = None
            worker.sync_protocol = None
            try:
                await worker.websocket.send_text(
                    json.dumps(
                        {
                            "type": "hello_ack",
                            "ok": True,
                            "mode": HEARTBEAT_ONLY_MODE,
                            "paired": False,
                            "device_gen": None,
                            "node_protocol": None,
                            "sync_protocol": None,
                            "grants": {"sync": False, "inference": False},
                            "supported": {"node": list(NODE_PROTOCOLS), "sync": list(SYNC_PROTOCOLS)},
                        },
                        ensure_ascii=False,
                    )
                )
            except Exception:  # noqa: BLE001
                pass
            return

        fresh = admin_db.validate_active_device(worker.device_id, user_id=worker.user_id)
        if not fresh:
            try:
                await worker.websocket.send_text(
                    json.dumps(
                        {
                            "type": "hello_error",
                            "code": "DEVICE_UNAUTHORIZED",
                            "detail": "设备未配对、已撤销或账号代次已失效",
                        },
                        ensure_ascii=False,
                    )
                )
                await worker.websocket.close(code=4401, reason="device unauthorized")
            except Exception:  # noqa: BLE001
                pass
            return

        client_gen = msg.get("device_gen")
        try:
            client_gen_int = int(client_gen)
        except (TypeError, ValueError):
            client_gen_int = -1
        if client_gen_int != int(fresh.get("auth_gen") or 0):
            try:
                await worker.websocket.send_text(
                    json.dumps(
                        {
                            "type": "hello_error",
                            "code": "DEVICE_GENERATION_MISMATCH",
                            "detail": "设备授权代次已变化，请刷新配对状态后重连",
                            "device_gen": int(fresh.get("auth_gen") or 0),
                            "grants": fresh.get("grants") or {"sync": False, "inference": False},
                        },
                        ensure_ascii=False,
                    )
                )
                await worker.websocket.close(code=4403, reason="device generation mismatch")
            except Exception:  # noqa: BLE001
                pass
            return

        protocols_alias = msg.get("protocols") if isinstance(msg.get("protocols"), dict) else {}
        node_offered = msg.get("node_protocols")
        if node_offered is None:
            node_offered = (
                msg.get("node_protocol")
                or msg.get("node_protocol_version")
                or protocols_alias.get("node")
                or protocols_alias.get("node_protocol")
            )
        sync_offered = msg.get("sync_protocols")
        if sync_offered is None:
            sync_offered = (
                msg.get("sync_protocol")
                or msg.get("sync_protocol_version")
                or protocols_alias.get("sync")
                or protocols_alias.get("sync_protocol")
            )
        if isinstance(node_offered, str):
            node_offered = [node_offered]
        if isinstance(sync_offered, str):
            sync_offered = [sync_offered]
        negotiated = negotiate_protocols(node_offered, sync_offered)
        grants = fresh.get("grants") or {}
        worker.device_auth_gen = int(fresh.get("auth_gen") or 0)
        worker.inference_granted = bool(grants.get("inference"))
        worker.sync_granted = bool(grants.get("sync"))
        worker.device_name = str(fresh.get("device_name") or worker.device_name)
        worker.node_protocol = negotiated["node_protocol"]
        worker.sync_protocol = negotiated["sync_protocol"]
        worker.hello_done = True
        try:
            await worker.websocket.send_text(
                json.dumps(
                    {
                        "type": "hello_ack",
                        "ok": True,
                        "mode": PAIRED_MODE,
                        "paired": True,
                        "device_id": worker.device_id,
                        "device_name": worker.device_name,
                        "device_gen": worker.device_auth_gen,
                        "account": {
                            "id": str(fresh.get("account_id") or ""),
                            "name": str(fresh.get("account_name") or ""),
                        },
                        "node_protocol": worker.node_protocol,
                        "sync_protocol": worker.sync_protocol,
                        "negotiated": {
                            "node_protocol": worker.node_protocol,
                            "sync_protocol": worker.sync_protocol,
                        },
                        "protocols": {
                            "node": worker.node_protocol,
                            "sync": worker.sync_protocol,
                        },
                        "grants": {
                            "sync": worker.sync_granted,
                            "inference": worker.inference_granted,
                        },
                        "supported": {"node": list(NODE_PROTOCOLS), "sync": list(SYNC_PROTOCOLS)},
                        "server_time": datetime.now(timezone.utc).isoformat(),
                    },
                    ensure_ascii=False,
                )
            )
        except Exception:  # noqa: BLE001
            pass

    async def _handle_sync_request(self, worker: WorkerConnection, msg: dict[str, Any]) -> None:
        request_id = str(msg.get("request_id") or "")

        async def _send_error(code: str, message: str, *, retryable: bool = False) -> None:
            try:
                await worker.websocket.send_text(
                    json.dumps(
                        {
                            "type": "sync_error",
                            "request_id": request_id,
                            "ok": False,
                            "code": code,
                            "message": message,
                            "retryable": bool(retryable),
                        },
                        ensure_ascii=False,
                    )
                )
            except Exception:  # noqa: BLE001
                pass

        if worker.auth_kind != "device" or not worker.device_id:
            await _send_error("SYNC_NOT_PAIRED", "设备尚未完成配对，拒绝同步")
            return
        if not worker.hello_done or worker.sync_protocol != SYNC_PROTOCOL_V1:
            await _send_error("SYNC_PROTOCOL_NOT_NEGOTIATED", "未协商同步协议 lf-sync/1")
            return
        fresh = admin_db.validate_active_device(worker.device_id, user_id=worker.user_id)
        if not fresh:
            await _send_error("DEVICE_UNAUTHORIZED", "设备未配对、已撤销或账号代次已失效")
            return
        if int(fresh.get("auth_gen") or 0) != int(worker.device_auth_gen):
            await _send_error("DEVICE_GENERATION_MISMATCH", "设备授权代次已变化")
            return
        if not bool((fresh.get("grants") or {}).get("sync")):
            await _send_error("SYNC_NOT_AUTHORIZED", "本设备未获得同步授权")
            return
        ok, code, message = validate_sync_frame_common(msg)
        if not ok:
            await _send_error(code, message)
            return
        if str(msg.get("device_id") or "") != worker.device_id:
            await _send_error("SYNC_DEVICE_MISMATCH", "同步帧 device_id 与连接设备不一致")
            return
        if int(msg.get("device_gen") or 0) != int(fresh.get("auth_gen") or 0):
            await _send_error("DEVICE_GENERATION_MISMATCH", "设备授权代次已变化")
            return
        if str(msg.get("sync_protocol") or "") != SYNC_PROTOCOL_V1:
            await _send_error("SYNC_PROTOCOL_NOT_NEGOTIATED", "未协商同步协议 lf-sync/1")
            return
        from server import sync_engine

        try:
            result = await sync_engine.handle_sync_request(
                user_id=worker.user_id,
                device_id=worker.device_id,
                request_id=request_id,
                body=msg,
            )
        except sync_engine.SyncError as exc:
            await _send_error(exc.code, exc.message, retryable=exc.retryable)
            return
        except SyncValidationError as exc:
            await _send_error(getattr(exc, "code", "SYNC_INVALID_PAYLOAD"), str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("处理同步请求失败: %s", exc, exc_info=True)
            await _send_error("SYNC_INTERNAL_ERROR", "云端同步处理失败，请稍后重试", retryable=True)
            return
        try:
            for part in frames({"type": "sync_response", "request_id": request_id, "ok": True, "result": result}):
                await worker.websocket.send_text(part)
        except ValueError as exc:
            logger.warning("同步响应分片超限: %s", exc)
            await _send_error("SYNC_TOO_LARGE", str(exc) or "同步响应超过 64 MiB")
        except Exception:  # noqa: BLE001
            pass

    async def handle_message(self, worker: WorkerConnection, raw_message: str):
        """处理本地 Worker 发送过来的 WebSocket 消息。"""
        try:
            msg = json.loads(raw_message)
        except Exception:
            logger.warning("收到无效 JSON 帧: %s", raw_message[:100])
            return

        if msg.get("type") == "sync_part":
            if not worker.sync_granted or worker.sync_protocol != SYNC_PROTOCOL_V1:
                try:
                    await worker.websocket.send_text(
                        json.dumps(
                            {
                                "type": "sync_error",
                                "request_id": "",
                                "ok": False,
                                "code": "SYNC_NOT_AUTHORIZED",
                                "message": "设备未获分片同步授权",
                                "retryable": False,
                            },
                            ensure_ascii=False,
                        )
                    )
                except Exception:  # noqa: BLE001
                    pass
                return
            try:
                msg = worker.sync_parts.accept(msg)
            except ValueError as exc:
                worker.sync_parts.reset()
                try:
                    await worker.websocket.send_text(
                        json.dumps(
                            {
                                "type": "sync_error",
                                "request_id": "",
                                "ok": False,
                                "code": "SYNC_INVALID_PART",
                                "message": str(exc),
                                "retryable": False,
                            },
                            ensure_ascii=False,
                        )
                    )
                except Exception:  # noqa: BLE001
                    pass
                return
            if msg is None:
                return
        msg_type = msg.get("type")
        worker.last_heartbeat = time.time()

        # 1. 心跳消息
        if msg_type == "ping":
            try:
                await worker.websocket.send_text(json.dumps({"type": "pong", "timestamp": time.time()}))
            except Exception:
                pass
            return
        elif msg_type == "pong":
            return

        # 2. 注册更新
        elif msg_type == "register":
            worker.client_id = msg.get("client_id", worker.client_id)
            worker.client_name = msg.get("client_name", worker.client_name)
            worker.version = msg.get("version", worker.version)
            worker.capabilities = msg.get("capabilities", worker.capabilities)
            try:
                await worker.websocket.send_text(
                    json.dumps({"type": "registered", "status": "ok", "worker_id": worker.worker_id})
                )
            except Exception:
                pass
            return

        # 2.1 协议独立协商（节点推理协议与同步协议分开）
        elif msg_type == "hello":
            await self._handle_hello(worker, msg)
            return

        # 2.15 专用同步协议请求（复用设备连接，授权/代次/协议分别校验）
        elif msg_type == "sync_request":
            tenant_activity.enter(worker.user_id)
            try:
                await self._handle_sync_request(worker, msg)
            finally:
                tenant_activity.leave(worker.user_id)
            return

        # 2.2 专用推理协议回传帧
        elif msg_type in (
            "infer_start",
            "infer_delta",
            "infer_usage",
            "infer_end",
            "infer_error",
        ):
            request_id = str(msg.get("request_id") or "")
            queue = worker.pending_infer.get(request_id)
            if not queue:
                # 已取消/超时/重连前的迟到帧直接丢弃，不重放
                return
            if msg_type == "infer_start":
                return
            if msg_type == "infer_delta":
                text = msg.get("text")
                if isinstance(text, str) and text:
                    await queue.put(("delta", text))
                return
            if msg_type == "infer_usage":
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    await queue.put(("usage", usage))
                return
            if msg_type == "infer_end":
                await queue.put(("end", msg))
                return
            # infer_error
            await queue.put(("remote_error", msg))
            return

        if msg_type in ("request", "response_start", "start", "chunk", "response_chunk", "end", "response_end", "error", "response_error"):
            logger.debug("忽略已下线的旧 HTTP 隧道帧: type=%s", msg_type)
            return

    async def dispatch_inference(
        self,
        *,
        user_id: str,
        payload: dict[str, Any],
        timeout: float = 180.0,
    ) -> AsyncIterator[dict[str, Any]]:
        """通过专用推理协议下发一次生成请求并流式产出事件（不重放、不走 HTTP）。"""
        try:
            clean_payload = sanitize_inference_payload(payload)
        except ValueError as exc:
            raise InferenceUnavailableError("推理请求不符合专用协议白名单", str(exc)) from exc

        worker = self.get_inference_worker(user_id)
        if not worker:
            raise InferenceUnavailableError(
                "没有已授权且在线的本地推理节点",
                "需要配对设备、开启推理授权并完成节点协议协商",
            )
        fresh = admin_db.validate_active_device(
            worker.device_id,
            expected_gen=worker.device_auth_gen,
            user_id=worker.user_id,
        )
        if not fresh or not bool((fresh.get("grants") or {}).get("inference")):
            raise InferenceUnavailableError("本地推理授权已失效", "设备已撤销或推理授权已关闭")

        request_id = uuid.uuid4().hex
        queue: asyncio.Queue = asyncio.Queue()
        worker.pending_infer[request_id] = queue
        frame = {
            "type": "infer_request",
            "request_id": request_id,
            "device_id": worker.device_id,
            "device_gen": worker.device_auth_gen,
            "payload": clean_payload,
        }
        finished = False
        try:
            try:
                await worker.websocket.send_text(json.dumps(frame, ensure_ascii=False))
            except Exception as exc:  # noqa: BLE001
                raise InferenceDisconnectedError(
                    "向本地推理节点发送请求失败", str(exc)
                ) from exc
            while True:
                try:
                    event_type, data = await asyncio.wait_for(queue.get(), timeout=timeout)
                except asyncio.TimeoutError as exc:
                    try:
                        await worker.websocket.send_text(
                            json.dumps({"type": "infer_cancel", "request_id": request_id})
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    finished = True
                    raise InferenceTimeoutError(
                        "等待本地推理节点响应超时", f"timeout={timeout}s"
                    ) from exc
                if event_type == "delta":
                    yield {"type": "delta", "text": str(data)}
                elif event_type == "usage":
                    yield {"type": "usage", "usage": data}
                elif event_type == "end":
                    finished = True
                    status = str(data.get("status") or "ok")
                    if status == "cancelled":
                        raise InferenceDisconnectedError(
                            "本地推理已取消（结果未知，不会自动重放）",
                            f"request_id={request_id}",
                            code="NODE_INFERENCE_CANCELLED",
                        )
                    yield {
                        "type": "end",
                        "content": str(data.get("content") or ""),
                        "tool_calls": data.get("tool_calls") if isinstance(data.get("tool_calls"), list) else [],
                        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else {},
                        "usage_estimated": bool(data.get("usage_estimated")),
                        "status": status,
                    }
                    return
                elif event_type == "remote_error":
                    finished = True
                    code = str(data.get("code") or "NODE_INFERENCE_ERROR")
                    message = str(data.get("message") or "本地推理失败")
                    detail = str(data.get("detail") or "")
                    raise InferenceRemoteError(message, detail, code=code)
                elif event_type == "fatal":
                    finished = True
                    code = str(data.get("code") or "NODE_INFERENCE_ERROR")
                    message = str(data.get("message") or "本地推理节点不可用")
                    detail = str(data.get("detail") or "")
                    raise InferenceDisconnectedError(message, detail, code=code)
        finally:
            worker.pending_infer.pop(request_id, None)
            if not finished:
                try:
                    await worker.websocket.send_text(
                        json.dumps({"type": "infer_cancel", "request_id": request_id})
                    )
                except Exception:  # noqa: BLE001
                    pass


tunnel_manager = TunnelManager()


async def handle_relay_websocket(websocket: WebSocket):
    """WebSocket /ws/relay 核心端点处理函数。

    支持两种身份：
    - 已配对设备：固定 device_id + device_secret（校验账号启用、账号代次、设备代次），
      完成节点协议/同步协议独立协商后仅可经授权使用专用推理协议；
    - 兼容未配对节点：仍可用账号 API key 连接，但只允许注册与心跳，不接收业务请求。
    """
    client_ip = websocket.client.host if websocket.client else ""
    device_id = (websocket.headers.get("x-device-id") or "").strip()
    device_secret = (websocket.headers.get("x-device-token") or "").strip()
    auth_kind = "legacy_unpaired"
    device: Optional[dict[str, Any]] = None
    user_id = ""

    if device_id or device_secret:
        device = admin_db.verify_device_credentials(device_id, device_secret)
        if not device:
            logger.warning("配对设备鉴权失败，拒绝连接: device_id=%s", device_id[:64])
            await websocket.close(code=4401, reason="Unauthorized device")
            return
        auth_kind = "device"
        user_id = str(device.get("account_id") or "")
        admin_db.touch_api_user_last_used(user_id, ip=client_ip, force=True)
        admin_db.touch_device_last_seen(device_id, ip=client_ip)
    else:
        token = websocket.query_params.get("token", "")
        if not token:
            token = websocket.headers.get("x-server-token") or websocket.headers.get("x-access-token", "")
        if not token:
            cookie_str = websocket.headers.get("cookie", "")
            for part in cookie_str.split(";"):
                part = part.strip()
                if part.startswith("lf_server_token="):
                    token = urllib.parse.unquote(part[16:]).strip()
                    break
                elif part.startswith("lf_token="):
                    token = urllib.parse.unquote(part[9:]).strip()
                    break

        user = admin_db.get_api_user_by_key(token) if token else None
        if not user or not user.get("enabled"):
            logger.warning("本地 Worker 鉴权失败，拒绝连接")
            await websocket.close(code=4401, reason="Unauthorized token")
            return
        user_id = str(user["id"])
        admin_db.touch_api_user_last_used(user_id, ip=client_ip, force=True)

    await websocket.accept()

    if auth_kind == "device" and device:
        # 同一固定设备重连时替换旧连接，旧连接在途推理不重放
        await tunnel_manager.disconnect_device(
            device_id, reason="replaced by new connection", close_code=4409
        )

    # 提取客户端元信息
    client_info = {
        "client_id": websocket.query_params.get("client_id", "learnflow-local"),
        "client_name": websocket.query_params.get("client_name", "本地 LearnFlow 节点"),
        "version": websocket.query_params.get("version", "1.0.0"),
        "auth_kind": auth_kind,
        "paired": bool(device),
        "device_id": device_id if device else "",
        "device_name": str((device or {}).get("device_name") or websocket.query_params.get("client_name", "")),
        "device_auth_gen": int((device or {}).get("auth_gen") or 0),
        "inference_granted": bool(((device or {}).get("grants") or {}).get("inference")),
        "sync_granted": bool(((device or {}).get("grants") or {}).get("sync")),
    }

    worker = await tunnel_manager.register(websocket, client_info, user_id=user_id)

    # 发送连接建立确认帧（兼容既有客户端先收 registered 的顺序）
    try:
        await websocket.send_text(
            json.dumps({
                "type": "registered",
                "status": "ok",
                "worker_id": worker.worker_id,
                "paired": bool(device),
                "auth_kind": auth_kind,
                "device_id": worker.device_id,
                "server_time": datetime.now(timezone.utc).isoformat(),
            })
        )
    except Exception:
        pass

    try:
        while True:
            raw_text = await websocket.receive_text()
            admin_db.touch_api_user_last_used(user_id, ip=client_ip, min_interval=60.0)
            await tunnel_manager.handle_message(worker, raw_text)
    except WebSocketDisconnect:
        logger.info("Worker WebSocket 正常断开: %s", worker.worker_id)
    except Exception as e:
        logger.warning("Worker WebSocket 异常断开: %s (%s)", worker.worker_id, e)
    finally:
        await tunnel_manager.unregister(worker.worker_id)
