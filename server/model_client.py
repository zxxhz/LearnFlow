"""云端 OpenAI 兼容模型客户端与 attempt 级用量记录。

每次实际向上游发送请求都会先在租户库 ``model_attempts`` 落一条 running 意图
（唯一 ``attempt_id``），请求结束后更新实际/估算用量与结果；失败、取消但已耗用
的调用同样保留。模型调用期间不持有数据库事务。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Callable, Optional, TypeVar

import httpx
from sqlalchemy import text

from learnflow_core.generation import estimate_prompt_tokens, estimate_tokens, extract_json
from learnflow_core.workspace import WorkspaceError
from server.admin_db import now_iso
from server.tenant_config import (
    LLMRuntimeConfig,
    LocalNodeOfflineError,
    ModelNotConfiguredError,
)
from server.tenant_db import tenant_engine_pool
from server.tunnel import (
    InferenceDisconnectedError,
    InferenceError,
    InferenceRemoteError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    tunnel_manager,
)

logger = logging.getLogger("server.model_client")

T = TypeVar("T")

# 测试可注入 httpx 传输层（例如 httpx.MockTransport）模拟兼容模型；生产为 None
_transport_override: Optional[httpx.AsyncBaseTransport] = None


def set_model_transport(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    global _transport_override
    _transport_override = transport


class ModelError(RuntimeError):
    code = "LLM_ERROR"
    http_status = 400

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class ModelAuthError(ModelError):
    code = "LLM_AUTH_ERROR"
    http_status = 400


class ModelRateLimitError(ModelError):
    code = "LLM_RATE_LIMIT"
    http_status = 429


class ModelConnectionError(ModelError):
    code = "LLM_CONNECTION_ERROR"
    http_status = 502


class ModelServiceError(ModelError):
    code = "LLM_SERVICE_ERROR"
    http_status = 502


class ModelParseError(ModelError):
    code = "LLM_PARSE_ERROR"
    http_status = 400


def _new_attempt_id() -> str:
    return uuid.uuid4().hex


def _to_nonneg_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError, OverflowError):
            return None


class ModelCaller:
    """绑定一个任务步骤的模型调用器：每个上游请求写入一条 attempt 记录。"""

    def __init__(
        self,
        *,
        user_id: str,
        session_gen: int,
        task_id: str,
        step_id: str,
        config: LLMRuntimeConfig,
        chapter_index: int = 0,
        operation: str = "",
        round: int = 1,
    ) -> None:
        self.user_id = user_id
        self.session_gen = int(session_gen)
        self.task_id = task_id
        self.step_id = step_id
        self.config = config
        self.chapter_index = int(chapter_index)
        self.operation = operation
        self.round = int(round)

    def _session(self):
        expected = self.session_gen if self.session_gen > 0 else None
        return tenant_engine_pool.session(self.user_id, expected_session_gen=expected)

    def _resolve_route(self) -> str:
        """在发起上游调用前解析 cloud/local/auto 路由（隐私约定：local 离线不转云）。"""
        mode = (self.config.ai_mode or "cloud").strip().lower()
        cloud_ready = bool(self.config.cloud_configured or self.config.configured)
        local_ready = tunnel_manager.has_inference_node(self.user_id)
        if mode == "local":
            if local_ready:
                return "local"
            raise LocalNodeOfflineError(
                "本地推理节点未连接或未授权推理；当前设置为 local，不会将内容改发云端模型"
            )
        if mode == "auto":
            if local_ready:
                return "local"
            if cloud_ready:
                return "cloud"
            raise ModelNotConfiguredError(
                "本地 AI 节点未连接或未授权推理，且当前账号未配置云端大模型。"
            )
        if not cloud_ready:
            raise ModelNotConfiguredError(
                "尚未配置云端模型，请先在「设置」页填写 Base URL、API Key 和模型名"
            )
        return "cloud"

    def _attempt_model_name(self, route: str) -> str:
        if route == "local":
            return "local-node"
        return self.config.model

    @staticmethod
    def _map_inference_error(exc: Exception) -> ModelError:
        if isinstance(exc, InferenceError):
            code = str(getattr(exc, "code", "") or "")
            message = str(getattr(exc, "message", "") or str(exc))
            detail = str(getattr(exc, "detail", "") or "")
            if isinstance(exc, InferenceRemoteError):
                if code == "LLM_AUTH_ERROR":
                    return ModelAuthError(message or "本地模型鉴权失败", detail)
                if code == "LLM_RATE_LIMIT":
                    return ModelRateLimitError(message or "本地模型限流或额度不足", detail)
                if code == "LLM_CONNECTION_ERROR":
                    return ModelConnectionError(message or "本地模型连接失败", detail)
                return ModelServiceError(message or "本地推理失败", detail or code)
            if isinstance(exc, (InferenceDisconnectedError, InferenceTimeoutError, InferenceUnavailableError)):
                return ModelConnectionError(
                    message or "本地推理节点连接中断或超时，结果未知（不会自动重放）",
                    detail or code,
                )
            return ModelServiceError(message or "本地推理失败", detail or code)
        return ModelServiceError("本地推理调用异常", str(exc))

    def _local_inference_payload(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        temperature: Optional[float] = 0.7,
        max_tokens: Optional[int] = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "messages": list(messages),
            "stream": True,
            "scene": self.config.scene or "chat",
        }
        if json_mode:
            payload["json_mode"] = True
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice
        return payload

    async def _start_attempt(
        self, attempt_id: str, started_at: str, *, model: Optional[str] = None
    ) -> None:
        async with self._session() as db:
            await db.execute(
                text(
                    "INSERT INTO model_attempts "
                    "(id, task_id, step_id, chapter_index, operation, round, scene, model, "
                    " status, prompt_tokens, completion_tokens, total_tokens, "
                    " usage_estimated, error, started_at, finished_at, duration_ms) "
                    "VALUES (:id, :task_id, :step_id, :chapter_index, :operation, :round, "
                    "        :scene, :model, 'running', 0, 0, 0, 0, NULL, :started_at, NULL, NULL)"
                ),
                {
                    "id": attempt_id,
                    "task_id": self.task_id,
                    "step_id": self.step_id,
                    "chapter_index": self.chapter_index,
                    "operation": self.operation,
                    "round": self.round,
                    "scene": self.config.scene or "",
                    "model": model if model is not None else self.config.model,
                    "started_at": started_at,
                },
            )
            await db.commit()

    async def _finish_attempt(
        self,
        attempt_id: str,
        *,
        status: str,
        prompt_tokens: int,
        completion_tokens: int,
        usage_estimated: bool,
        error: Optional[str],
        duration_ms: int,
    ) -> None:
        try:
            async with self._session() as db:
                await db.execute(
                    text(
                        "UPDATE model_attempts SET status = :status, "
                        "prompt_tokens = :prompt_tokens, "
                        "completion_tokens = :completion_tokens, "
                        "total_tokens = :total_tokens, "
                        "usage_estimated = :usage_estimated, error = :error, "
                        "finished_at = :finished_at, duration_ms = :duration_ms "
                        "WHERE id = :id"
                    ),
                    {
                        "status": status,
                        "prompt_tokens": max(0, int(prompt_tokens)),
                        "completion_tokens": max(0, int(completion_tokens)),
                        "total_tokens": max(0, int(prompt_tokens))
                        + max(0, int(completion_tokens)),
                        "usage_estimated": 1 if usage_estimated else 0,
                        "error": error,
                        "finished_at": now_iso(),
                        "duration_ms": max(0, int(duration_ms)),
                        "id": attempt_id,
                    },
                )
                await db.commit()
        except WorkspaceError:
            # 账号禁用/删除中：attempt 已无法落库，静默保留内存状态即可
            logger.debug("租户不可用，跳过模型调用记录收尾：%s", attempt_id)
        except Exception:  # noqa: BLE001
            # 账号禁用/删除或引擎关闭期间，attempt 收尾失败不得吞掉原始调用异常
            logger.warning("更新模型调用记录失败：%s", attempt_id, exc_info=True)

    async def _call_local(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        temperature: Optional[float] = 0.7,
        max_tokens: Optional[int] = None,
    ) -> str:
        attempt_id = _new_attempt_id()
        started_at = now_iso()
        t0 = time.perf_counter()
        await self._start_attempt(attempt_id, started_at, model=self._attempt_model_name("local"))
        prompt_estimate = estimate_prompt_tokens(messages)
        payload = self._local_inference_payload(
            messages,
            json_mode=json_mode,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        content_parts: list[str] = []
        usage: dict[str, Any] = {}
        usage_estimated = True
        try:
            async for event in tunnel_manager.dispatch_inference(
                user_id=self.user_id, payload=payload, timeout=180.0
            ):
                etype = event.get("type")
                if etype == "delta":
                    content_parts.append(str(event.get("text") or ""))
                elif etype == "usage":
                    if isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                elif etype == "end":
                    if isinstance(event.get("usage"), dict) and event["usage"]:
                        usage = event["usage"]
                    usage_estimated = bool(event.get("usage_estimated"))
                    if event.get("content"):
                        # 桌面端可能只发最终完整内容（非增量兼容），避免重复拼接
                        if not content_parts:
                            content_parts.append(str(event.get("content") or ""))
            content = "".join(content_parts)
            actual_prompt = _to_nonneg_int(usage.get("prompt_tokens"))
            actual_completion = _to_nonneg_int(usage.get("completion_tokens"))
            if actual_prompt is None or actual_completion is None:
                prompt_tokens = actual_prompt if actual_prompt is not None else prompt_estimate
                completion_tokens = (
                    actual_completion if actual_completion is not None else estimate_tokens(content)
                )
                estimated = True
            else:
                prompt_tokens = actual_prompt
                completion_tokens = actual_completion
                estimated = usage_estimated if usage else False
            await self._finish_attempt(
                attempt_id,
                status="ok",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                usage_estimated=estimated,
                error=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            return content
        except asyncio.CancelledError:
            await self._finish_attempt(
                attempt_id,
                status="cancelled",
                prompt_tokens=prompt_estimate,
                completion_tokens=estimate_tokens("".join(content_parts)),
                usage_estimated=True,
                error="本地推理被取消（结果未知）",
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            mapped = self._map_inference_error(exc)
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=mapped.message + (f"（{mapped.detail}）" if mapped.detail else ""),
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            raise mapped from exc

    async def call(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        temperature: Optional[float] = 0.7,
        max_tokens: Optional[int] = None,
    ) -> str:
        """执行一次上游请求并返回文本内容（不含业务重试）。"""
        route = self._resolve_route()
        if route == "local":
            return await self._call_local(
                messages,
                json_mode=json_mode,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        attempt_id = _new_attempt_id()
        started_at = now_iso()
        t0 = time.perf_counter()
        await self._start_attempt(attempt_id, started_at, model=self._attempt_model_name(route))

        prompt_estimate = estimate_prompt_tokens(messages)
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        url = f"{self.config.base_url}/chat/completions"

        timeout = httpx.Timeout(120.0, connect=10.0)
        transport = _transport_override
        client = httpx.AsyncClient(timeout=timeout, transport=transport)
        content = ""
        response_text = ""
        try:
            resp = await client.post(url, headers=headers, json=payload)
            response_text = resp.text
            if resp.status_code != 200:
                # 上游可能回显请求头、密钥或用户原文，任务记录只保留状态和已知错误类别。
                err = f"上游模型返回 HTTP {resp.status_code}"
                if resp.status_code in (400, 422) and "response_format" in response_text.lower():
                    err += " (response_format)"
                if resp.status_code in (401, 403):
                    raise ModelAuthError(
                        "LLM 服务鉴权失败，请检查 API Key 是否正确。", err
                    )
                if resp.status_code == 429:
                    raise ModelRateLimitError(
                        "LLM 服务限流或额度不足，请稍后重试。", err
                    )
                raise ModelServiceError(
                    "LLM 服务返回错误，请稍后重试或更换模型。", err
                )
            try:
                data = resp.json()
            except Exception as exc:  # noqa: BLE001
                raise ModelServiceError("模型响应不是合法 JSON", str(exc)) from exc
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                raise ModelServiceError("模型响应缺少 choices")
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            finish_reason = choices[0].get("finish_reason") if isinstance(choices[0], dict) else None
            if finish_reason is not None and str(finish_reason) not in ("stop", "tool_calls", "function_call"):
                raise ModelServiceError(
                    "模型输出未正常完成（可能被长度上限截断或被安全策略拦截），请重试或调整配置。",
                    f"finish_reason={finish_reason}",
                )
            raw_content = (message or {}).get("content") if isinstance(message, dict) else None
            if isinstance(raw_content, list):
                content = "".join(
                    str(part.get("text") or "") if isinstance(part, dict) else str(part)
                    for part in raw_content
                )
            else:
                content = str(raw_content or "")
            usage = data.get("usage") if isinstance(data, dict) else None
            usage_dict = usage if isinstance(usage, dict) else {}
            actual_prompt = _to_nonneg_int(usage_dict.get("prompt_tokens"))
            actual_completion = _to_nonneg_int(usage_dict.get("completion_tokens"))
            if actual_prompt is None or actual_completion is None:
                prompt_tokens = (
                    actual_prompt if actual_prompt is not None else prompt_estimate
                )
                completion_tokens = (
                    actual_completion
                    if actual_completion is not None
                    else estimate_tokens(content)
                )
                estimated = True
            else:
                prompt_tokens = actual_prompt
                completion_tokens = actual_completion
                estimated = False
            duration_ms = int((time.perf_counter() - t0) * 1000)
            await self._finish_attempt(
                attempt_id,
                status="ok",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                usage_estimated=estimated,
                error=None,
                duration_ms=duration_ms,
            )
            return content
        except asyncio.CancelledError:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            await self._finish_attempt(
                attempt_id,
                status="cancelled",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error="调用被取消（结果未知）",
                duration_ms=duration_ms,
            )
            raise
        except ModelError as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=exc.message + (f"（{exc.detail}）" if exc.detail else ""),
                duration_ms=duration_ms,
            )
            raise
        except httpx.TimeoutException as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error = ModelConnectionError(
                "无法连接到 LLM 服务，请检查服务地址（Base URL）与网络。",
                str(exc),
            )
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=error.message,
                duration_ms=duration_ms,
            )
            raise error from exc
        except httpx.HTTPError as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error = ModelConnectionError(
                "无法连接到 LLM 服务，请检查服务地址（Base URL）与网络。",
                str(exc),
            )
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=error.message,
                duration_ms=duration_ms,
            )
            raise error from exc
        except Exception as exc:
            if isinstance(exc, ModelError):
                raise
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error = ModelServiceError("模型调用异常", str(exc))
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=error.message,
                duration_ms=duration_ms,
            )
            raise error from exc
        finally:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass

    async def _stream_upstream(
        self,
        payload: dict[str, Any],
        prompt_estimate: int,
    ):
        """单次上游流式请求：落一条 attempt 并产出 delta / message_end 事件。"""
        attempt_id = _new_attempt_id()
        started_at = now_iso()
        t0 = time.perf_counter()
        await self._start_attempt(attempt_id, started_at)

        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        url = f"{self.config.base_url}/chat/completions"
        timeout = httpx.Timeout(180.0, connect=10.0)
        transport = _transport_override

        content_parts: list[str] = []
        tool_calls_map: dict[int, dict[str, Any]] = {}
        stream_complete = False
        usage_dict: dict[str, Any] = {}
        finished = False

        try:
            async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
                async with client.stream(
                    "POST", url, headers=headers, json=payload
                ) as resp:
                    if resp.status_code != 200:
                        raw = (await resp.aread()).decode("utf-8", errors="replace")
                        self._raise_http_status(resp.status_code, raw)
                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line or line.startswith(":") or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            stream_complete = True
                            break
                        try:
                            chunk = json.loads(data_str)
                        except ValueError as exc:
                            raise ModelServiceError("模型流返回了无法解析的数据") from exc
                        if not isinstance(chunk, dict) or chunk.get("error") is not None:
                            raise ModelServiceError("模型流返回错误，回复未完成")
                        usage = chunk.get("usage")
                        if isinstance(usage, dict):
                            usage_dict = usage
                        choices = chunk.get("choices")
                        if not isinstance(choices, list) or not choices:
                            continue
                        choice = choices[0] if isinstance(choices[0], dict) else {}
                        reason = choice.get("finish_reason")
                        if reason:
                            if reason not in ("stop", "tool_calls", "function_call"):
                                raise ModelServiceError("模型生成提前终止，回复未完成")
                            stream_complete = True
                        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                        text = delta.get("content")
                        if isinstance(text, list):
                            text = "".join(
                                str(part.get("text") or "")
                                if isinstance(part, dict)
                                else str(part)
                                for part in text
                            )
                        if text:
                            content_parts.append(str(text))
                            yield {"type": "delta", "text": str(text)}
                        for pos, tc in enumerate(delta.get("tool_calls") or []):
                            if not isinstance(tc, dict):
                                continue
                            idx = tc.get("index")
                            if not isinstance(idx, int):
                                idx = pos
                            entry = tool_calls_map.setdefault(
                                int(idx),
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            tc_id = tc.get("id")
                            if tc_id:
                                entry["id"] = str(tc_id)
                            fn = tc.get("function")
                            if isinstance(fn, dict):
                                fn_name = fn.get("name")
                                if fn_name:
                                    entry["function"]["name"] += str(fn_name)
                                fn_args = fn.get("arguments")
                                if fn_args:
                                    entry["function"]["arguments"] += str(fn_args)

            if not stream_complete or not (content_parts or tool_calls_map):
                raise ModelServiceError("模型流意外结束，回复未完成")
            content = "".join(content_parts)
            tool_calls: list[dict[str, Any]] = []
            for idx in sorted(tool_calls_map.keys()):
                entry = tool_calls_map[idx]
                name = str(entry["function"]["name"] or "").strip()
                try:
                    args = json.loads(entry["function"]["arguments"] or "{}")
                except ValueError as exc:
                    raise ModelServiceError("工具参数不完整") from exc
                if not name or not isinstance(args, dict):
                    raise ModelServiceError("工具调用格式不完整")
                tool_calls.append(
                    {
                        "id": entry["id"] or f"call_{idx}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": entry["function"]["arguments"] or "{}",
                        },
                    }
                )
            actual_prompt = _to_nonneg_int(usage_dict.get("prompt_tokens"))
            actual_completion = _to_nonneg_int(usage_dict.get("completion_tokens"))
            if actual_prompt is None or actual_completion is None:
                prompt_tokens = (
                    actual_prompt if actual_prompt is not None else prompt_estimate
                )
                completion_source = content
                if tool_calls:
                    completion_source += json.dumps(tool_calls, ensure_ascii=False)
                completion_tokens = (
                    actual_completion
                    if actual_completion is not None
                    else estimate_tokens(completion_source)
                )
                estimated = True
            else:
                prompt_tokens = actual_prompt
                completion_tokens = actual_completion
                estimated = False
            duration_ms = int((time.perf_counter() - t0) * 1000)
            await self._finish_attempt(
                attempt_id,
                status="ok",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                usage_estimated=estimated,
                error=None,
                duration_ms=duration_ms,
            )
            finished = True
            yield {
                "type": "message_end",
                "content": content,
                "tool_calls": tool_calls,
            }
        except asyncio.CancelledError:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            await self._finish_attempt(
                attempt_id,
                status="cancelled",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error="调用被取消（结果未知）",
                duration_ms=duration_ms,
            )
            finished = True
            raise
        except ModelError as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=exc.message + (f"（{exc.detail}）" if exc.detail else ""),
                duration_ms=duration_ms,
            )
            finished = True
            raise
        except httpx.TimeoutException as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error = ModelConnectionError(
                "无法连接到 LLM 服务，请检查服务地址（Base URL）与网络。",
                str(exc),
            )
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=error.message,
                duration_ms=duration_ms,
            )
            finished = True
            raise error from exc
        except httpx.HTTPError as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error = ModelConnectionError(
                "无法连接到 LLM 服务，请检查服务地址（Base URL）与网络。",
                str(exc),
            )
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=error.message,
                duration_ms=duration_ms,
            )
            finished = True
            raise error from exc
        except Exception as exc:
            if isinstance(exc, ModelError):
                raise
            duration_ms = int((time.perf_counter() - t0) * 1000)
            error = ModelServiceError("模型调用异常", str(exc))
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=error.message,
                duration_ms=duration_ms,
            )
            finished = True
            raise error from exc
        finally:
            if not finished:
                try:
                    await self._finish_attempt(
                        attempt_id,
                        status="cancelled",
                        prompt_tokens=prompt_estimate,
                        completion_tokens=estimate_tokens("".join(content_parts)),
                        usage_estimated=True,
                        error="流式连接提前关闭（结果未知）",
                        duration_ms=int((time.perf_counter() - t0) * 1000),
                    )
                except Exception:  # noqa: BLE001
                    pass

    @staticmethod
    def _raise_http_status(status_code: int, response_text: str) -> None:
        err = f"上游模型返回 HTTP {status_code}"
        lowered = (response_text or "").lower()
        for token in ("response_format", "stream_options", "tool_choice", "tools"):
            if token in lowered:
                err += f" ({token})"
                break
        if status_code in (401, 403):
            raise ModelAuthError("LLM 服务鉴权失败，请检查 API Key 是否正确。", err)
        if status_code == 429:
            raise ModelRateLimitError("LLM 服务限流或额度不足，请稍后重试。", err)
        raise ModelServiceError("LLM 服务返回错误，请稍后重试或更换模型。", err)

    async def _stream_local(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        temperature: Optional[float] = 0.7,
        max_tokens: Optional[int] = None,
    ):
        attempt_id = _new_attempt_id()
        started_at = now_iso()
        t0 = time.perf_counter()
        await self._start_attempt(attempt_id, started_at, model=self._attempt_model_name("local"))
        prompt_estimate = estimate_prompt_tokens(messages)
        payload = self._local_inference_payload(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
        )
        content_parts: list[str] = []
        usage: dict[str, Any] = {}
        usage_estimated = True
        finished = False
        try:
            async for event in tunnel_manager.dispatch_inference(
                user_id=self.user_id, payload=payload, timeout=180.0
            ):
                etype = event.get("type")
                if etype == "delta":
                    text = str(event.get("text") or "")
                    if text:
                        content_parts.append(text)
                        yield {"type": "delta", "text": text}
                elif etype == "usage":
                    if isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                elif etype == "end":
                    if isinstance(event.get("usage"), dict) and event["usage"]:
                        usage = event["usage"]
                    usage_estimated = bool(event.get("usage_estimated"))
                    if not content_parts and event.get("content"):
                        content_parts.append(str(event.get("content") or ""))
                    content = "".join(content_parts)
                    tool_calls = event.get("tool_calls") if isinstance(event.get("tool_calls"), list) else []
                    if not content.strip() and not tool_calls:
                        raise ModelServiceError("本地推理返回空输出，回复未完成")
                    actual_prompt = _to_nonneg_int(usage.get("prompt_tokens"))
                    actual_completion = _to_nonneg_int(usage.get("completion_tokens"))
                    if actual_prompt is None or actual_completion is None:
                        prompt_tokens = actual_prompt if actual_prompt is not None else prompt_estimate
                        completion_source = content
                        if tool_calls:
                            completion_source += json.dumps(tool_calls, ensure_ascii=False)
                        completion_tokens = (
                            actual_completion
                            if actual_completion is not None
                            else estimate_tokens(completion_source)
                        )
                        estimated = True
                    else:
                        prompt_tokens = actual_prompt
                        completion_tokens = actual_completion
                        estimated = usage_estimated if usage else False
                    await self._finish_attempt(
                        attempt_id,
                        status="ok",
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        usage_estimated=estimated,
                        error=None,
                        duration_ms=int((time.perf_counter() - t0) * 1000),
                    )
                    finished = True
                    yield {"type": "message_end", "content": content, "tool_calls": tool_calls}
                    return
            if not finished:
                raise ModelServiceError("本地推理流意外结束，回复未完成")
        except asyncio.CancelledError:
            await self._finish_attempt(
                attempt_id,
                status="cancelled",
                prompt_tokens=prompt_estimate,
                completion_tokens=estimate_tokens("".join(content_parts)),
                usage_estimated=True,
                error="本地推理被取消（结果未知）",
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            finished = True
            raise
        except Exception as exc:  # noqa: BLE001
            mapped = self._map_inference_error(exc)
            await self._finish_attempt(
                attempt_id,
                status="failed",
                prompt_tokens=prompt_estimate,
                completion_tokens=0,
                usage_estimated=True,
                error=mapped.message + (f"（{mapped.detail}）" if mapped.detail else ""),
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            finished = True
            raise mapped from exc
        finally:
            if not finished:
                try:
                    await self._finish_attempt(
                        attempt_id,
                        status="cancelled",
                        prompt_tokens=prompt_estimate,
                        completion_tokens=estimate_tokens("".join(content_parts)),
                        usage_estimated=True,
                        error="本地推理流提前关闭（结果未知）",
                        duration_ms=int((time.perf_counter() - t0) * 1000),
                    )
                except Exception:  # noqa: BLE001
                    pass

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        temperature: Optional[float] = 0.7,
        max_tokens: Optional[int] = None,
    ):
        """流式调用（支持原生 Tool Calling），每个上游请求独立记录 attempt。"""
        route = self._resolve_route()
        if route == "local":
            async for ev in self._stream_local(
                messages,
                tools=tools,
                tool_choice=tool_choice,
                temperature=temperature,
                max_tokens=max_tokens,
            ):
                yield ev
            return
        base_payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": list(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if temperature is not None:
            base_payload["temperature"] = temperature
        if max_tokens is not None:
            base_payload["max_tokens"] = max_tokens
        if tools:
            base_payload["tools"] = tools
            if tool_choice is not None:
                base_payload["tool_choice"] = tool_choice

        prompt_estimate = estimate_prompt_tokens(messages)
        payload = dict(base_payload)
        fallbacks = 0
        while True:
            emitted = False
            try:
                async for ev in self._stream_upstream(payload, prompt_estimate):
                    if ev.get("type") == "delta":
                        emitted = True
                    yield ev
                return
            except ModelServiceError as exc:
                if emitted or fallbacks >= 2:
                    raise
                detail = ((exc.detail or "") + " " + str(exc)).lower()
                if "stream_options" in detail and "stream_options" in payload:
                    payload.pop("stream_options", None)
                    fallbacks += 1
                    continue
                if "tool_choice" in detail and "tool_choice" in payload:
                    payload.pop("tool_choice", None)
                    fallbacks += 1
                    continue
                has_tool_history = any(
                    isinstance(m, dict) and m.get("role") == "tool"
                    for m in payload.get("messages") or []
                )
                if "tools" in detail and "tools" in payload and not has_tool_history:
                    payload.pop("tools", None)
                    fallbacks += 1
                    continue
                raise

    async def call_json(
        self,
        messages: list[dict[str, Any]],
        validator: Callable[[Any], T],
        *,
        max_retries: int = 2,
        temperature: Optional[float] = 0.2,
    ) -> T:
        """请求 JSON 并用 validator 校验；失败按桌面口径重试（每次调用独立 attempt）。"""
        prompt = list(messages)
        last_err: Optional[Exception] = None
        last_raw = ""
        for attempt in range(max_retries + 1):
            extra: list[dict[str, Any]] = []
            if attempt > 0:
                snippet = last_raw.strip()[:500]
                extra = [
                    {
                        "role": "user",
                        "content": (
                            f"上一次输出无法解析（{last_err}）。输出片段：{snippet}\n"
                            "请严格只输出符合要求的 JSON，不要包含任何其他文字或代码块标记。"
                        ),
                    }
                ]
            try:
                raw = await self.call(
                    prompt + extra,
                    json_mode=True,
                    temperature=temperature,
                )
            except ModelServiceError as exc:
                # 某些兼容端点不支持 response_format：去掉后作为一次新的上游调用重试
                if (
                    "response_format" in (exc.detail or "").lower()
                    or "response_format" in str(exc).lower()
                ):
                    raw = await self.call(
                        prompt + extra,
                        json_mode=False,
                        temperature=temperature,
                    )
                else:
                    raise
            last_raw = raw
            try:
                return validator(extract_json(raw))
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        raise ModelParseError(
            "模型输出无法解析为结构化数据，已重试仍失败，请重试一次。",
            str(last_err) if last_err else "",
        )


__all__ = [
    "ModelAuthError",
    "ModelCaller",
    "ModelConnectionError",
    "ModelError",
    "ModelParseError",
    "ModelRateLimitError",
    "ModelServiceError",
    "set_model_transport",
]
