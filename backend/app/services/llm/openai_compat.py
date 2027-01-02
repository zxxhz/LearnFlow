"""OpenAI 兼容协议适配器：智谱 GLM / DeepSeek / OpenAI / Moonshot 等均可接入。"""
import json
import logging
import time
from typing import AsyncIterator

from openai import (
    APIConnectionError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    RateLimitError,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.settings import AppSetting
from app.services.llm.base import LLMAdapter
from app.services.secretbox import decrypt_llm_config
from app.services.llm.errors import (
    LLMAuthError,
    LLMConnectionError,
    LLMNotConfiguredError,
    LLMRateLimitError,
    LLMServiceError,
)

logger = logging.getLogger(__name__)

# AsyncOpenAI 客户端按 (base_url, api_key, extra_headers) 模块级缓存复用，避免每次调用重建连接池。
# 键含 api_key 与请求头：密钥/设备绑定/场景请求头变化时自然命中新客户端（旧连接由 SDK 侧 GC）。
# 单用户桌面应用键空间极小（主配置 + 场景槽位），无需淘汰策略；
# 仅缓存默认超时的客户端——"测试连接"等短超时请求每次独立新建，避免污染缓存。
_openai_clients: dict[tuple[str, str, tuple[tuple[str, str], ...]], AsyncOpenAI] = {}


def _get_client(
    base_url: str,
    api_key: str,
    request_timeout: float | None,
    extra_headers: dict[str, str] | None = None,
) -> AsyncOpenAI:
    import httpx

    headers_key = tuple(sorted((extra_headers or {}).items()))
    cache_key = (base_url or "", api_key or "EMPTY", headers_key)
    if request_timeout is None:
        cached = _openai_clients.get(cache_key)
        if cached is not None:
            return cached

    total = request_timeout if request_timeout is not None else 180
    client = AsyncOpenAI(
        base_url=base_url or None, api_key=api_key or "EMPTY",
        default_headers=extra_headers or None,
        # 连接超时独立收紧 + SDK 默认重试关掉：黑洞地址否则要挂满 3×180s
        timeout=httpx.Timeout(total, connect=10.0),
        max_retries=1,
    )
    if request_timeout is None:
        _openai_clients[cache_key] = client
    return client


def translate_openai_error(e: Exception) -> Exception:
    if isinstance(e, APIConnectionError):
        return LLMConnectionError(str(e))
    if isinstance(e, AuthenticationError):
        return LLMAuthError(str(e))
    if isinstance(e, RateLimitError):
        return LLMRateLimitError(str(e))
    if isinstance(e, BadRequestError):
        return LLMServiceError(str(e))
    if isinstance(e, LLMServiceError):
        return e
    # 未知错误：repr 只进日志（可能带密钥等内部细节），对外给类型名 + 简述
    logger.error("unrecognized LLM error: %r", e)
    return LLMServiceError(f"{type(e).__name__}: {e}")


def _to_nonneg_int(value) -> int | None:
    """宽松转非负整数；None/布尔/非法值返回 None（避免脏 usage 让记账抛错）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError, OverflowError):
            return None


def _usage_field(container, key: str):
    """安全读取 usage 字段：兼容 dict / SDK 对象 / pydantic model_extra，绝不抛错。"""
    if container is None or isinstance(container, (str, bytes, int, float, bool)):
        return None
    if isinstance(container, dict):
        return container.get(key)
    try:
        value = getattr(container, key, None)
        if value is not None:
            return value
    except Exception:  # noqa: BLE001
        pass
    try:
        extra = getattr(container, "model_extra", None)
        if isinstance(extra, dict) and extra.get(key) is not None:
            return extra.get(key)
    except Exception:  # noqa: BLE001
        pass
    return None


def _extract_cache_hit_tokens(usage, prompt_tokens: int) -> int:
    """从多种 SDK/供应商 usage 形态提取缓存命中输入 tokens，clamp 到 [0, prompt_tokens]。

    支持：
    - OpenAI SDK：usage.prompt_tokens_details.cached_tokens
    - Anthropic 风格网关：usage.input_tokens_details.cached_tokens
    - DeepSeek 等扩展字段：usage.prompt_cache_hit_tokens（对象属性 / model_extra / model_dump）
    - 字典形态：{"prompt_tokens_details": {"cached_tokens": N}} / {"prompt_cache_hit_tokens": N}
    """
    containers: list = [usage]

    # 嵌套 details（对象或字典）单独加入扫描
    for details_key in ("prompt_tokens_details", "input_tokens_details"):
        details = _usage_field(usage, details_key)
        if details is not None and details is not usage:
            containers.append(details)

    # model_extra（OpenAI SDK extra fields）与 model_dump() 兜底
    try:
        extra = getattr(usage, "model_extra", None)
        if isinstance(extra, dict):
            containers.append(extra)
    except Exception:  # noqa: BLE001
        pass
    try:
        dump = getattr(usage, "model_dump", None)
        if callable(dump):
            dumped = dump()
            if isinstance(dumped, dict):
                containers.append(dumped)
                for details_key in ("prompt_tokens_details", "input_tokens_details"):
                    nested = dumped.get(details_key)
                    if isinstance(nested, dict):
                        containers.append(nested)
    except Exception:  # noqa: BLE001
        pass

    candidates: list[int] = []
    for container in containers:
        for key in ("prompt_cache_hit_tokens", "cache_hit_tokens", "cached_tokens"):
            n = _to_nonneg_int(_usage_field(container, key))
            if n is not None:
                candidates.append(n)
        for details_key in ("prompt_tokens_details", "input_tokens_details"):
            details = _usage_field(container, details_key)
            if details is None:
                continue
            n = _to_nonneg_int(_usage_field(details, "cached_tokens"))
            if n is not None:
                candidates.append(n)

    if not candidates:
        return 0
    prompt = max(0, int(prompt_tokens or 0))
    return max(0, min(max(candidates), prompt))


class OpenAICompatAdapter(LLMAdapter):
    def __init__(self, base_url: str, api_key: str, model: str, scene: str = "chat",
                 request_timeout: float | None = None, reasoning_effort: str = "",
                 extra_headers: dict[str, str] | None = None):
        self.client = _get_client(
            base_url, api_key, request_timeout, extra_headers=extra_headers
        )
        self.model = model
        self.scene = scene
        self.reasoning_effort = (reasoning_effort or "").strip().lower()
        self.extra_headers = dict(extra_headers or {})

    def _record(self, usage, duration_ms: int) -> None:
        """成功调用后记 Token 用量（无 usage 字段的端点静默跳过）。"""
        if usage is None:
            return
        from app.services.llm.usage import record_usage

        prompt_tokens = _to_nonneg_int(_usage_field(usage, "prompt_tokens")) or 0
        completion_tokens = _to_nonneg_int(_usage_field(usage, "completion_tokens")) or 0
        cache_hit_tokens = _extract_cache_hit_tokens(usage, prompt_tokens)
        record_usage(
            self.scene,
            self.model,
            prompt_tokens,
            completion_tokens,
            duration_ms,
            cache_hit_tokens=cache_hit_tokens,
        )

    @staticmethod
    def _normalize_messages(messages: list[dict]) -> list[dict]:
        """确保兼容各类 LLM 网关：
        Gemini / Anthropic 等上游网关要求 messages 必须至少包含一条 user 消息。
        若传入的消息列表不含 user 角色，自动追加一条通用触发消息。
        """
        if not messages:
            return [{"role": "user", "content": "Hello"}]
        if not any(m.get("role") == "user" for m in messages):
            return list(messages) + [{"role": "user", "content": "请按照上述指令执行并输出。"}]
        return list(messages)

    async def chat(
        self,
        messages: list[dict],
        *,
        stream: bool = False,
        max_tokens: int | None = None,
        json_mode: bool = False,
        temperature: float | None = None,
        tools: list[dict] | None = None,
    ):
        messages = self._normalize_messages(messages)
        kwargs: dict = {
            "model": self.model,
            "messages": messages,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if temperature is not None:
            kwargs["temperature"] = temperature
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if tools:
            kwargs["tools"] = tools
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort

        try:
            if stream:
                return self._stream(kwargs)
            t0 = time.perf_counter()
            resp = await self.client.chat.completions.create(**kwargs)
            self._record(getattr(resp, "usage", None), int((time.perf_counter() - t0) * 1000))
            return resp.choices[0].message.content or ""
        except (LLMServiceError, LLMConnectionError, LLMAuthError, LLMRateLimitError):
            raise
        except Exception as e:
            # 不支持 response_format / stream_options / reasoning_effort 的端点：剥离后重试一次
            if isinstance(e, BadRequestError):
                err_lower = str(e).lower()
                should_retry = False
                if "reasoning_effort" in kwargs and (
                    "reasoning_effort" in err_lower or json_mode or "stream_options" in kwargs
                ):
                    kwargs.pop("reasoning_effort", None)
                    should_retry = True
                if json_mode or "stream_options" in kwargs:
                    kwargs.pop("response_format", None)
                    kwargs.pop("stream_options", None)
                    should_retry = True
                if should_retry:
                    try:
                        if stream:
                            return self._stream(kwargs)
                        t0 = time.perf_counter()
                        resp = await self.client.chat.completions.create(**kwargs)
                        self._record(getattr(resp, "usage", None), int((time.perf_counter() - t0) * 1000))
                        return resp.choices[0].message.content or ""
                    except Exception as e2:
                        raise translate_openai_error(e2) from e2
            raise translate_openai_error(e) from e

    async def stream_chat_with_tools(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[dict]:
        """原生流式 Tool Calling：同时消费 delta.content 与 delta.tool_calls。

        产出事件：
        - {"type": "delta", "text": str}
        - {"type": "message_end", "content": str, "tool_calls": list[dict]}
        """
        messages = self._normalize_messages(messages)
        kwargs: dict = {
            "model": self.model,
            "messages": messages,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort

        has_tool_history = any(m.get("role") == "tool" for m in messages)
        t0 = time.perf_counter()
        use_include_usage = True
        stream = None

        while stream is None:
            try:
                if use_include_usage:
                    stream = await self.client.chat.completions.create(
                        **kwargs, stream=True, stream_options={"include_usage": True}
                    )
                else:
                    stream = await self.client.chat.completions.create(**kwargs, stream=True)
            except Exception as e:
                if isinstance(e, BadRequestError):
                    err_lower = str(e).lower()
                    if "reasoning_effort" in kwargs and "reasoning_effort" in err_lower:
                        kwargs.pop("reasoning_effort", None)
                        continue
                    if use_include_usage:
                        use_include_usage = False
                        continue
                    if "tool_choice" in kwargs:
                        kwargs.pop("tool_choice", None)
                        continue
                    if "tools" in kwargs and not has_tool_history:
                        kwargs.pop("tools", None)
                        continue
                    if "reasoning_effort" in kwargs:
                        kwargs.pop("reasoning_effort", None)
                        continue
                raise translate_openai_error(e) from e

        last_usage = None
        content_parts: list[str] = []
        tool_calls_map: dict[int, dict] = {}
        try:
            async for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    last_usage = usage
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                if delta is None:
                    continue
                text = getattr(delta, "content", None)
                if text:
                    content_parts.append(text)
                    yield {"type": "delta", "text": text}
                tc_deltas = getattr(delta, "tool_calls", None) or []
                for pos, tc in enumerate(tc_deltas):
                    idx = getattr(tc, "index", None)
                    if idx is None:
                        idx = pos
                    entry = tool_calls_map.setdefault(
                        int(idx),
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    tc_id = getattr(tc, "id", None)
                    if tc_id:
                        entry["id"] = tc_id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        fn_name = getattr(fn, "name", None)
                        if fn_name:
                            entry["function"]["name"] += fn_name
                        fn_args = getattr(fn, "arguments", None)
                        if fn_args:
                            entry["function"]["arguments"] += fn_args
        except Exception as e:
            raise translate_openai_error(e) from e
        finally:
            if last_usage is not None:
                self._record(last_usage, int((time.perf_counter() - t0) * 1000))
            try:
                await stream.close()
            except Exception as close_err:
                logger.debug("stream close exception: %s", close_err)

        tool_calls: list[dict] = []
        for idx in sorted(tool_calls_map.keys()):
            entry = tool_calls_map[idx]
            name = (entry["function"]["name"] or "").strip()
            if not name:
                continue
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
        yield {
            "type": "message_end",
            "content": "".join(content_parts),
            "tool_calls": tool_calls,
        }

    async def chat_raw(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
    ):
        """返回完整的 ChatCompletionMessage 对象，包含 tool_calls 等元数据。"""
        messages = self._normalize_messages(messages)
        kwargs: dict = {
            "model": self.model,
            "messages": messages,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = tools
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort

        try:
            t0 = time.perf_counter()
            resp = await self.client.chat.completions.create(**kwargs)
            self._record(getattr(resp, "usage", None), int((time.perf_counter() - t0) * 1000))
            return resp.choices[0].message
        except Exception as e:
            if isinstance(e, BadRequestError):
                err_lower = str(e).lower()
                should_retry = False
                if "reasoning_effort" in kwargs and (
                    "reasoning_effort" in err_lower or "tools" in kwargs
                ):
                    kwargs.pop("reasoning_effort", None)
                    should_retry = True
                if "tools" in kwargs:
                    kwargs.pop("tools", None)
                    should_retry = True
                if should_retry:
                    try:
                        t0 = time.perf_counter()
                        resp = await self.client.chat.completions.create(**kwargs)
                        self._record(getattr(resp, "usage", None), int((time.perf_counter() - t0) * 1000))
                        return resp.choices[0].message
                    except Exception as e2:
                        raise translate_openai_error(e2) from e2
            raise translate_openai_error(e) from e


    async def _stream(self, kwargs: dict) -> AsyncIterator[str]:
        # 尽力请求用量：兼容端点会在末块带 usage；拒绝该参数的由 BadRequestError 分支降级重试
        t0 = time.perf_counter()
        use_include_usage = True
        stream = None
        for attempt in range(3):
            try:
                if use_include_usage:
                    stream = await self.client.chat.completions.create(
                        **kwargs, stream=True, stream_options={"include_usage": True}
                    )
                else:
                    stream = await self.client.chat.completions.create(**kwargs, stream=True)
                break
            except Exception as e:
                if not isinstance(e, BadRequestError) or attempt >= 2:
                    raise translate_openai_error(e) from e
                err_lower = str(e).lower()
                if "reasoning_effort" in kwargs and "reasoning_effort" in err_lower:
                    kwargs.pop("reasoning_effort", None)
                    continue
                if use_include_usage:
                    # 与非流式 BadRequest 回退对齐：stream_options 与 response_format 都剥掉
                    # （剥掉 stream_options 意味着拿不到 usage，本次调用的用量统计丢失）
                    use_include_usage = False
                    kwargs.pop("stream_options", None)
                    kwargs.pop("response_format", None)
                    continue
                if "reasoning_effort" in kwargs:
                    kwargs.pop("reasoning_effort", None)
                    continue
                raise translate_openai_error(e) from e
        last_usage = None
        try:
            async for chunk in stream:
                # 不合规网关可能每个块都回传 usage：缓存后只在流末记录一次，避免重复计数
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    last_usage = usage
                if chunk.choices:
                    delta = chunk.choices[0].delta.content
                    if delta:
                        yield delta
        except Exception as e:
            raise translate_openai_error(e) from e
        finally:
            # v0.5.8 体检 P3：客户端断连（GeneratorExit）时已消耗的 completion tokens
            # 也要入账——记录原在正常收尾分支，早断连会系统性低估用量；
            # usage 块尚未到达时自然略过（有则记，无则略）
            if last_usage is not None:
                self._record(last_usage, int((time.perf_counter() - t0) * 1000))
            try:
                await stream.close()
            except Exception as close_err:
                logger.debug("stream close exception: %s", close_err)


SCENES = ("generation", "chat", "task", "vision")


def _clean_reasoning_effort(value) -> str:
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in ("", "low", "medium", "high") else ""


async def create_adapter_from_settings(
    db: AsyncSession,
    scene: str | None = None,
    *,
    fallback_scene: str | None = None,
    request_timeout: float | None = None,
) -> OpenAICompatAdapter:
    """从 app_settings / 中转配置读取配置并构建适配器。

    ai_mode == "cloud" 时走已绑定服务端设备代理，不再读取本地模型密钥；
    默认 ai_mode == "local" 时走本机 SQLite 模型配置，场景非空字段覆盖主配置。
    request_timeout：可选的短超时（如设置页"测试连接"传 15s，避免不可达网关卡住几分钟）。
    """
    from app.services.relay.config import get_relay_config, normalize_http_url
    from app.services.relay.device import load_or_create_device_identity
    from app.services.relay.pairing import build_device_headers

    row = await db.get(AppSetting, "local")
    try:
        cfg = json.loads(row.llm) if row and row.llm else {}
        if not isinstance(cfg, dict):
            cfg = {}
    except json.JSONDecodeError:
        # 损坏的设置 JSON 不能让所有 LLM 功能 500 且无法自愈：按未配置处理，设置页保存即覆盖修复
        cfg = {}
    # api_key 落盘为 DPAPI 密文（v0.5.2 体检 P1）：适配层消费前统一解密，兼容明文存量
    cfg = decrypt_llm_config(cfg)
    relay_cfg = get_relay_config()
    scene_name = scene or "chat"

    scene_cfg: dict = {}
    if scene:
        if scene not in SCENES:
            raise LLMServiceError(f"未知场景：{scene}")
        scene_cfg = (cfg.get("scenes") or {}).get(scene) or {}
        if not any(str(scene_cfg.get(k) or "").strip() for k in ("base_url", "api_key", "model")) and fallback_scene:
            scene_cfg = (cfg.get("scenes") or {}).get(fallback_scene) or {}

    main_effort = _clean_reasoning_effort(cfg.get("reasoning_effort"))
    scene_effort = _clean_reasoning_effort(scene_cfg.get("reasoning_effort"))
    reasoning_effort = scene_effort or main_effort

    if relay_cfg.ai_mode == "cloud":
        if not relay_cfg.paired or not str(relay_cfg.server_url or "").strip():
            msg = "当前已选择使用服务端模型，请先在「设置 → 高级与同步设置」绑定云端服务器"
            err = LLMServiceError(msg)
            err.message = msg
            err.args = (msg,)
            raise err
        identity = load_or_create_device_identity()
        headers = {
            **build_device_headers(identity),
            "x-learnflow-scene": scene_name,
        }
        return OpenAICompatAdapter(
            base_url=f"{normalize_http_url(relay_cfg.server_url)}/api/relay/device",
            api_key="device-proxy",
            model="cloud",
            scene=scene_name,
            request_timeout=request_timeout,
            reasoning_effort=reasoning_effort,
            extra_headers=headers,
        )

    merged = {
        "base_url": cfg.get("base_url", ""),
        "api_key": cfg.get("api_key", ""),
        "model": cfg.get("model", ""),
    }
    if scene:
        for k in ("base_url", "api_key", "model"):
            if str(scene_cfg.get(k) or "").strip():
                merged[k] = str(scene_cfg[k]).strip()
    if not merged["api_key"] or not merged["model"]:
        raise LLMNotConfiguredError()
    return OpenAICompatAdapter(
        base_url=merged["base_url"],
        api_key=merged["api_key"],
        model=merged["model"],
        scene=scene_name,
        request_timeout=request_timeout,
        reasoning_effort=reasoning_effort,
    )
