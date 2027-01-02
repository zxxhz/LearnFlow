"""本地 WebSocket 客户端长连接守护进程（批次 5 首轮）。

职责：
- 已配对设备使用固定 device_id + 设备密钥连接 /ws/relay；未配对时兼容账号访问 key，
  但服务端只允许注册与心跳；
- 建连后发送 hello，分别协商节点推理协议与同步协议；
- 只接收并处理专用推理协议帧（infer_request / infer_cancel），用本地模型流式回传；
- 重连仅恢复注册与心跳，不重放未完成的推理请求。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import websockets

from learnflow_core.relay_protocol import (
    NODE_PROTOCOLS,
    NODE_PROTOCOL_INFER_V1,
    SYNC_PROTOCOLS,
    SYNC_PROTOCOL_V1,
)

from app.models.base import utcnow_iso
from app.services.relay.config import (
    RelayClientConfig,
    get_relay_config,
    normalize_http_url,
    normalize_ws_url,
    update_relay_config,
)
from app.services.relay.device import load_or_create_device_identity
from app.services.relay.worker import handle_inference_request

logger = logging.getLogger(__name__)


class SyncTransportError(RuntimeError):
    """同步帧传输/云端错误（code 与云端 sync_error 对齐）。"""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = str(code or "SYNC_TRANSPORT_ERROR")
        self.message = str(message or "同步传输失败")
        self.retryable = bool(retryable)


def _mask_token(token: str) -> str:
    """脱敏令牌：前端展示状态用，绝不回传明文。"""
    if not token:
        return ""
    if len(token) > 6:
        return token[:2] + "****" + token[-2:]
    return "****"


class RelayClient:
    """管理与云端服务器的持久 WebSocket 连接。"""

    def __init__(self) -> None:
        self.status: str = "disconnected"  # disconnected / connecting / connected / error
        self.last_error: str | None = None
        self.last_connected_at: str | None = None
        self.latency_ms: int | None = None
        self.node_protocol: str | None = None
        self.sync_protocol: str | None = None
        self.negotiated_mode: str | None = None
        self.server_grants: dict[str, bool] = {"sync": False, "inference": False}
        self.worker_id: str = ""

        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._send_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._current_ws: Any = None
        self._active_worker_tasks: set[asyncio.Task] = set()
        self.pending_sync: dict[str, asyncio.Future] = {}
        self._auto_sync_started: bool = False
        self._sync_send_lock = asyncio.Lock()
        self.connected_scope: dict[str, Any] = {}

    def get_status_dict(self) -> dict[str, Any]:
        """返回当前的连接状态字典（绝不回传设备密钥或账号密钥）。"""
        cfg = get_relay_config()
        device_id = ""
        if cfg.paired:
            try:
                device_id = str(load_or_create_device_identity()["device_id"])
            except Exception:  # noqa: BLE001
                device_id = ""
        return {
            "enabled": cfg.enabled,
            "status": self.status,
            "server_url": cfg.server_url,
            "server_token": "",
            "token": "",  # 前端别名（脱敏：永不回传明文令牌）
            "has_server_token": bool(cfg.server_token),
            "server_token_masked": _mask_token(cfg.server_token),
            "auto_sync": cfg.auto_sync,
            "ai_mode": cfg.ai_mode,
            "actual_ai_mode": cfg.ai_mode,
            "effective_ai_mode": cfg.ai_mode,
            "last_sync_at": cfg.last_sync_at,
            "last_connected_at": self.last_connected_at,
            "last_error": self.last_error,
            "error_message": self.last_error,
            "latency_ms": self.latency_ms,
            "paired": cfg.paired,
            "account": {"id": cfg.account_id, "name": cfg.account_name},
            "device_id": device_id,
            "device_name": cfg.device_name,
            "device_gen": cfg.device_gen,
            "grants": {"sync": cfg.sync_granted, "inference": cfg.inference_granted},
            "paired_at": cfg.paired_at,
            "node_protocol": self.node_protocol,
            "sync_protocol": self.sync_protocol,
            "negotiated_mode": self.negotiated_mode,
            "supported_protocols": {"node": list(NODE_PROTOCOLS), "sync": list(SYNC_PROTOCOLS)},
        }

    def _auth_headers(self, cfg: RelayClientConfig) -> dict[str, str]:
        if cfg.paired:
            identity = load_or_create_device_identity()
            return {
                "x-device-id": str(identity["device_id"]),
                "x-device-token": str(identity["device_secret"]),
            }
        if cfg.server_token:
            return {"x-server-token": cfg.server_token}
        return {}

    async def start(self) -> None:
        if self._task and not self._task.done():
            logger.info("RelayClient 已在运行中")
            return
        self._stop_event = asyncio.Event()
        self._sync_send_lock = asyncio.Lock()
        self._task = asyncio.create_task(self._run_daemon())
        logger.info("RelayClient 守护任务已启动")

    async def stop(self) -> None:
        logger.info("正在停止 RelayClient...")
        self._stop_event.set()
        if self._current_ws:
            try:
                await self._current_ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._current_ws = None
        self._fail_pending_sync("SYNC_DISCONNECTED", "连接已停止，同步结果未知")
        self.connected_scope = {}
        await self._cancel_active_workers()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self.status = "disconnected"
        logger.info("RelayClient 已安全停止")

    async def restart(self) -> None:
        await self.stop()
        cfg = get_relay_config()
        if cfg.enabled:
            await self.start()

    async def send_message(self, message: dict[str, Any]) -> None:
        await self._send_queue.put(message)

    def _fail_pending_sync(self, code: str, message: str) -> None:
        pending = list(self.pending_sync.items())
        self.pending_sync.clear()
        for request_id, fut in pending:
            if not fut.done():
                fut.set_exception(SyncTransportError(code, message, retryable=False))

    async def request_sync(self, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        """发送 sync_request 并等待同一 request_id 的 sync_response（不重放）。"""
        cfg = get_relay_config()
        if not cfg.paired:
            raise SyncTransportError("PAIRING_REQUIRED", "设备尚未配对，无法同步")
        if not cfg.sync_granted:
            raise SyncTransportError("SYNC_NOT_AUTHORIZED", "本设备未获得同步授权")
        if self.status != "connected" or self._current_ws is None:
            raise SyncTransportError("SYNC_NOT_CONNECTED", "设备未连接到云端，无法同步", retryable=True)
        if self.sync_protocol != SYNC_PROTOCOL_V1:
            raise SyncTransportError("SYNC_PROTOCOL_NOT_NEGOTIATED", "未协商同步协议 lf-sync/1")
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            raise SyncTransportError("SYNC_REQUEST_ID_REQUIRED", "缺少同步 request_id")
        identity = load_or_create_device_identity()
        scope = self.connected_scope or {}
        if not scope:
            raise SyncTransportError("SYNC_NOT_CONNECTED", "当前连接未完成配对握手", retryable=True)
        try:
            connected_gen = int(scope.get("device_gen") or 0)
        except (TypeError, ValueError):
            connected_gen = -1
        if (
            normalize_http_url(cfg.server_url) != str(scope.get("server_url") or "")
            or str(cfg.account_id or "") != str(scope.get("account_id") or "")
            or int(cfg.device_gen or 0) != connected_gen
            or str(identity["device_id"]) != str(scope.get("device_id") or "")
        ):
            raise SyncTransportError(
                "SYNC_STATE_CHANGED",
                "当前连接的账号/服务器/设备代次与本地配对状态不一致，拒绝使用旧连接同步",
                retryable=False,
            )
        frame = {
            "type": "sync_request",
            "request_id": request_id,
            "device_id": str(identity["device_id"]),
            "device_gen": int(cfg.device_gen),
            "sync_protocol": self.sync_protocol,
            "domains": payload.get("domains"),
            "mode": payload.get("mode") or "both",
            "cursor": payload.get("cursor") or "",
            "snapshot": payload.get("snapshot") or {},
            "bases": payload.get("bases") or {},
            "resolutions": payload.get("resolutions") or [],
        }
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self.pending_sync[request_id] = fut
        try:
            from learnflow_core.sync_frames import frames
            ws = self._current_ws
            async with self._sync_send_lock:
                try:
                    for part in frames(frame):
                        await ws.send(part)
                except ValueError as exc:
                    raise SyncTransportError("SYNC_FRAME_INVALID", str(exc), retryable=False) from exc
            result = await asyncio.wait_for(fut, timeout=timeout)
            return result if isinstance(result, dict) else {}
        except asyncio.TimeoutError as exc:
            raise SyncTransportError("SYNC_TIMEOUT", "等待云端同步响应超时，结果未知（不重放）", retryable=True) from exc
        finally:
            self.pending_sync.pop(request_id, None)

    async def _run_auto_sync(self) -> None:
        """同步授权且协议协商完成后执行一次自动双向同步（新协议，非旧覆盖）。"""
        try:
            from app.services.relay.sync_engine import SyncError, sync_now

            logger.info("RelayClient: 开始自动同步...")
            result = await sync_now(mode="both", auto=True)
            logger.info("RelayClient: 自动同步完成: %s", result.get("counts"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("RelayClient: 自动同步未完成: %s", exc)

    async def _cancel_active_workers(self) -> None:
        tasks = [t for t in self._active_worker_tasks if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._active_worker_tasks.clear()

    async def _run_daemon(self) -> None:
        backoff = 2.0
        max_backoff = 30.0
        while not self._stop_event.is_set():
            cfg = get_relay_config()
            if not cfg.enabled:
                self.status = "disconnected"
                self.last_error = None
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
                continue

            headers = self._auth_headers(cfg)
            if not headers:
                self.status = "error"
                self.last_error = "尚未配对且未配置访问密钥"
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 1.5, max_backoff)
                continue

            ws_url = normalize_ws_url(cfg.server_url, "")
            self.status = "connecting"
            self.last_error = None
            logger.info("RelayClient 尝试连接云端中转: %s", cfg.server_url)
            try:
                async with websockets.connect(
                    ws_url,
                    additional_headers=headers,
                    open_timeout=10.0,
                    ping_interval=25.0,
                    ping_timeout=20.0,
                    close_timeout=5.0,
                    proxy=None,
                ) as ws:
                    self._current_ws = ws
                    self.status = "connected"
                    self.last_error = None
                    self.last_connected_at = utcnow_iso()
                    self._auto_sync_started = False
                    self.connected_scope = {}
                    backoff = 2.0
                    logger.info("RelayClient 已成功连入云端服务器: %s", cfg.server_url)

                    hello_msg = {
                        "type": "hello",
                        "node_protocols": list(NODE_PROTOCOLS),
                        "sync_protocols": list(SYNC_PROTOCOLS),
                        "device_gen": int(cfg.device_gen) if cfg.paired else None,
                    }
                    await ws.send(json.dumps(hello_msg, ensure_ascii=False))

                    sender_task = asyncio.create_task(self._sender_loop(ws))
                    heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
                    receiver_task = asyncio.create_task(self._receiver_loop(ws))
                    done, pending = await asyncio.wait(
                        [sender_task, heartbeat_task, receiver_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    # 连接断开：取消在途推理，服务端不会重放，桌面也不保留待重放队列
                    self._fail_pending_sync(
                        "SYNC_DISCONNECTED", "连接已断开，同步结果未知（不会自动重放）"
                    )
                    self.connected_scope = {}
                    await self._cancel_active_workers()
                    # 清空旧连接遗留的待发帧（如已取消任务的收尾帧），避免重连后误发
                    self._send_queue = asyncio.Queue()
                    for finished in done:
                        exc = finished.exception() if not finished.cancelled() else None
                        if exc is not None:
                            raise exc
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                self.status = "error"
                self.last_error = str(exc)
                logger.warning(
                    "RelayClient 连接断开或异常 (%s)，将于 %.1f 秒后尝试重连",
                    exc,
                    backoff,
                )
            finally:
                self._current_ws = None
                if self.status == "connected":
                    self.status = "disconnected"
            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 1.5, max_backoff)
        self.status = "disconnected"

    async def _sender_loop(self, ws: Any) -> None:
        while not self._stop_event.is_set():
            try:
                msg = await self._send_queue.get()
                await ws.send(json.dumps(msg, ensure_ascii=False))
                self._send_queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("RelayClient 发送消息失败: %s", exc)
                break

    async def _heartbeat_loop(self, ws: Any) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(20.0)
                await ws.send(json.dumps({"type": "ping", "timestamp": time.time()}))
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.debug("RelayClient 心跳发送异常: %s", exc)
                break

    def _apply_device_update(self, data: dict[str, Any]) -> None:
        updates: dict[str, Any] = {}
        if "device_gen" in data and data.get("device_gen") is not None:
            try:
                updates["device_gen"] = int(data["device_gen"])
            except (TypeError, ValueError):
                pass
        grants = data.get("grants")
        if isinstance(grants, dict):
            updates["inference_granted"] = bool(grants.get("inference"))
            updates["sync_granted"] = bool(grants.get("sync"))
            self.server_grants = {
                "sync": bool(grants.get("sync")),
                "inference": bool(grants.get("inference")),
            }
        if updates:
            update_relay_config(**updates)

    async def _receiver_loop(self, ws: Any) -> None:
        from learnflow_core.sync_frames import Assembly
        assembly = Assembly("sync_response")
        async for raw in ws:
            try:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                msg = json.loads(raw)
            except Exception as exc:  # noqa: BLE001
                logger.warning("解析来自云端的中转消息失败: %s", exc)
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "sync_part":
                msg = assembly.accept(msg)
                if msg is None:
                    continue
            msg_type = msg.get("type")
            if msg_type == "ping":
                await self.send_message({"type": "pong", "timestamp": msg.get("timestamp")})
            elif msg_type == "pong":
                sent_ts = msg.get("timestamp")
                if isinstance(sent_ts, (int, float)):
                    self.latency_ms = max(1, int((time.time() - sent_ts) * 1000))
            elif msg_type == "registered":
                self.worker_id = str(msg.get("worker_id") or "")
            elif msg_type == "hello_ack":
                self.negotiated_mode = str(msg.get("mode") or "")
                self.node_protocol = msg.get("node_protocol")
                self.sync_protocol = msg.get("sync_protocol")
                self._apply_device_update(msg)
                if msg.get("paired"):
                    account = msg.get("account") if isinstance(msg.get("account"), dict) else {}
                    updates: dict[str, Any] = {"paired": True}
                    if account.get("id"):
                        updates["account_id"] = str(account.get("id") or "")
                    if account.get("name"):
                        updates["account_name"] = str(account.get("name") or "")
                    if msg.get("device_name"):
                        updates["device_name"] = str(msg.get("device_name") or "")
                    update_relay_config(**updates)
                    cfg_ack = get_relay_config()
                    self.connected_scope = {
                        "server_url": normalize_http_url(cfg_ack.server_url),
                        "account_id": str(account.get("id") or cfg_ack.account_id or ""),
                        "device_id": str(msg.get("device_id") or ""),
                        "device_gen": int(msg.get("device_gen") or cfg_ack.device_gen or 0),
                    }
                else:
                    self.connected_scope = {}
                logger.info(
                    "节点协议协商完成: mode=%s node=%s sync=%s grants=%s",
                    self.negotiated_mode,
                    self.node_protocol,
                    self.sync_protocol,
                    self.server_grants,
                )
                cfg_now = get_relay_config()
                if (
                    cfg_now.paired
                    and cfg_now.sync_granted
                    and self.sync_protocol == SYNC_PROTOCOL_V1
                    and cfg_now.auto_sync
                    and not self._auto_sync_started
                ):
                    self._auto_sync_started = True
                    asyncio.create_task(self._run_auto_sync())
            elif msg_type == "sync_response":
                request_id = str(msg.get("request_id") or "")
                fut = self.pending_sync.pop(request_id, None)
                if fut is not None and not fut.done():
                    if msg.get("ok"):
                        fut.set_result(msg.get("result") if isinstance(msg.get("result"), dict) else {})
                    else:
                        fut.set_exception(
                            SyncTransportError(
                                str(msg.get("code") or "SYNC_REMOTE_ERROR"),
                                str(msg.get("message") or "云端同步失败"),
                                retryable=bool(msg.get("retryable")),
                            )
                        )
            elif msg_type == "sync_error":
                request_id = str(msg.get("request_id") or "")
                fut = self.pending_sync.pop(request_id, None)
                if fut is not None and not fut.done():
                    fut.set_exception(
                        SyncTransportError(
                            str(msg.get("code") or "SYNC_REMOTE_ERROR"),
                            str(msg.get("message") or "云端拒绝同步"),
                            retryable=bool(msg.get("retryable")),
                        )
                    )
            elif msg_type == "hello_error":
                self.last_error = str(msg.get("detail") or msg.get("code") or "协议协商失败")
                self._apply_device_update(msg)
                self.connected_scope = {}
                logger.warning("云端拒绝节点握手: %s", msg)
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001
                    pass
            elif msg_type == "device_updated":
                self._apply_device_update(msg)
                if self.connected_scope and msg.get("device_gen") is not None:
                    try:
                        self.connected_scope["device_gen"] = int(msg.get("device_gen"))
                    except (TypeError, ValueError):
                        pass
                logger.info(
                    "设备授权已更新: gen=%s grants=%s",
                    msg.get("device_gen"),
                    msg.get("grants"),
                )
                if not self.server_grants.get("inference"):
                    for task in list(self._active_worker_tasks):
                        if not task.done():
                            task.cancel()
                if not self.server_grants.get("sync"):
                    self._fail_pending_sync("SYNC_NOT_AUTHORIZED", "同步授权已被撤销")
                else:
                    cfg_now = get_relay_config()
                    if (
                        cfg_now.paired
                        and cfg_now.auto_sync
                        and self.sync_protocol == SYNC_PROTOCOL_V1
                        and not self._auto_sync_started
                    ):
                        self._auto_sync_started = True
                        asyncio.create_task(self._run_auto_sync())
            elif msg_type == "infer_request":
                cfg = get_relay_config()
                gen_ok = True
                if cfg.paired and msg.get("device_gen") is not None:
                    try:
                        gen_ok = int(msg.get("device_gen")) == int(cfg.device_gen)
                    except (TypeError, ValueError):
                        gen_ok = False
                authorized = bool(
                    cfg.paired
                    and cfg.inference_granted
                    and self.node_protocol == NODE_PROTOCOL_INFER_V1
                    and gen_ok
                )
                task = asyncio.create_task(
                    handle_inference_request(self.send_message, msg, authorized=authorized)
                )
                task._relay_request_id = msg.get("request_id")  # type: ignore[attr-defined]
                self._active_worker_tasks.add(task)
                task.add_done_callback(self._active_worker_tasks.discard)
            elif msg_type == "infer_cancel":
                request_id = msg.get("request_id")
                for task in list(self._active_worker_tasks):
                    if not task.done() and getattr(task, "_relay_request_id", None) == request_id:
                        task.cancel()
                        break
            elif msg_type == "request":
                # 旧 HTTP 隧道帧一律拒绝，绝不访问本地业务接口
                logger.warning("拒绝旧 HTTP 隧道请求帧（桌面仅支持专用推理协议）")
                request_id = msg.get("request_id")
                if request_id:
                    await self.send_message(
                        {
                            "type": "infer_error",
                            "request_id": request_id,
                            "code": "UNSUPPORTED_FRAME",
                            "message": "桌面仅接受专用推理协议，禁止 HTTP 业务/系统/代码执行请求",
                        }
                    )
            else:
                logger.debug("收到其他云端消息: %s", msg_type)


relay_client = RelayClient()


async def test_relay_connection(server_url: str, server_token: str = "") -> dict[str, Any]:
    """主动测试与指定云端服务器的连通性（兼容旧账号 Key 探测）。"""
    ws_url = normalize_ws_url(server_url, server_token)
    headers = {}
    if server_token:
        headers["x-server-token"] = server_token
    start_time = time.time()
    try:
        async with websockets.connect(
            ws_url,
            additional_headers=headers if headers else None,
            open_timeout=6.0,
            close_timeout=3.0,
            proxy=None,
        ) as ws:
            latency = max(1, int((time.time() - start_time) * 1000))
            await ws.send(json.dumps({"type": "ping", "test": True}))
            return {
                "ok": True,
                "success": True,
                "message": f"成功连接至云端中转服务器 (延迟 {latency}ms)",
                "latency_ms": latency,
            }
    except Exception as exc:  # noqa: BLE001
        latency = max(1, int((time.time() - start_time) * 1000))
        err_msg = str(exc)
        if "401" in err_msg or "403" in err_msg:
            detail = "连接被拒绝：Token 认证失败，请检查 Server Token 配置"
        elif "502" in err_msg or "504" in err_msg:
            detail = "网关返回 502/504：请检查服务器地址或反向代理配置"
        elif "503" in err_msg:
            detail = "服务端返回 503：云端服务正在维护或不可用，请稍后重试"
        elif "refused" in err_msg.lower() or "10061" in err_msg:
            detail = f"无法连接到服务器 {server_url}：连接被拒绝，请确认服务端已启动并在指定端口监听"
        else:
            detail = f"连接失败: {err_msg}"
        return {
            "ok": False,
            "success": False,
            "message": detail,
            "latency_ms": latency,
        }
