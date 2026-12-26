"""服务端内置轻量 OpenAI 兼容大模型客户端与统一 AI 调度器。

支持功能：
1. 轻量异步 HTTPX 客户端，兼容所有 OpenAI 规范大模型接口（DeepSeek, Qwen, Moonshot, OpenAI, Ollama, vLLM 等）。
2. 支持打字机 SSE 流式调用与普通请求。
3. 统一调度器 dispatch_ai_request：
   - cloud 模式：直接在服务端调用配置的云端大模型，流式下发打字机数据；
   - local 模式：通过反向隧道穿透到本地电脑的 Ollama/沙箱/本地模型执行；
   - auto 模式：本地在线优先跑本地，本地离线平滑自动切换到云端模型，保障随时随地可用！
"""
import asyncio
import ipaddress
import json
import logging
import socket
from collections.abc import AsyncIterator
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from server.config import settings
from server.tenancy import get_current_llm_config, record_current_ai_usage
from server.tunnel import WorkerOfflineError, WorkerRequestTimeoutError, tunnel_manager

logger = logging.getLogger("server.llm")


def _estimate_prompt_tokens(system_prompt: str, messages: list[dict[str, str]]) -> int:
    chars = len(system_prompt or "")
    for m in messages or []:
        if isinstance(m, dict):
            chars += len(str(m.get("content") or ""))
    return max(1, chars // 4)

_BLOCKED_HOSTNAMES = frozenset({"localhost", "watchtower", "metadata.google.internal"})


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_llm_base_url(base_url: str, *, resolve_dns: bool = False) -> str:
    """校验服务端 LLM Base URL，阻断非 HTTP(S) 协议与内网/元数据 SSRF 目标。"""
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        raise ValueError("Base URL 不能为空")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("Base URL 必须为合法的 http 或 https 地址")
    if parsed.username or parsed.password:
        raise ValueError("Base URL 不允许包含内嵌认证信息")

    host = parsed.hostname.lower().rstrip(".")
    if not settings.allow_private_llm_url:
        if host in _BLOCKED_HOSTNAMES or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError("出于安全策略，禁止将云端 LLM Base URL 指向内网或保留域名")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if _is_disallowed_ip(host):
                raise ValueError("出于安全策略，禁止将云端 LLM Base URL 指向内网/回环/链路本地 IP")

        if resolve_dns:
            try:
                infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            except socket.gaierror as exc:
                raise ValueError("无法解析 Base URL 主机名") from exc
            for info in infos:
                addr = info[4][0]
                if _is_disallowed_ip(addr):
                    raise ValueError("Base URL 解析到内网或保留 IP，已被安全策略拦截")
    return cleaned


class ServerLLMService:
    """服务端内置大模型服务。"""

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    async def test_connection(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
    ) -> dict[str, Any]:
        """在线测试指定（或当前用户已保存）大模型配置连通性与往返延迟。"""
        import time

        cfg = get_current_llm_config()
        target_base_url = (base_url or cfg["base_url"] or settings.server_llm_base_url).rstrip("/")
        target_api_key = api_key if api_key is not None else cfg["api_key"]
        target_model = (model or cfg["model"] or settings.server_llm_model).strip()

        if not target_base_url:
            return {"ok": False, "message": "Base URL 不能为空"}
        if not target_model:
            return {"ok": False, "message": "Model 名称不能为空"}
        try:
            target_base_url = await asyncio.to_thread(
                validate_llm_base_url, target_base_url, resolve_dns=True
            )
        except ValueError as e:
            return {"ok": False, "message": str(e)}

        url = f"{target_base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if target_api_key:
            headers["Authorization"] = f"Bearer {target_api_key}"

        payload = {
            "model": target_model,
            "messages": [{"role": "user", "content": "Hello! Reply with 'OK'."}],
            "max_tokens": 10,
        }

        start_time = time.time()
        client = self._get_client()
        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=15.0)
            latency_ms = int((time.time() - start_time) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                reply = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip() or "OK"
                return {
                    "ok": True,
                    "message": f"连接正常 · 模型回复「{reply}」· 延迟 {latency_ms}ms",
                    "latency_ms": latency_ms,
                    "model_reply": reply,
                }
            else:
                logger.warning("LLM 连通性测试上游返回 HTTP %s: %s", resp.status_code, resp.text[:200])
                return {
                    "ok": False,
                    "message": f"上游接口返回 HTTP {resp.status_code}",
                    "latency_ms": latency_ms,
                }
        except httpx.TimeoutException:
            return {"ok": False, "message": "连接超时（15 秒未响应），请检查 Base URL 是否可达"}
        except Exception as e:
            logger.warning("LLM 连通性测试异常: %s", e)
            return {"ok": False, "message": "请求失败，请检查 Base URL 与网络连通性"}

    async def stream_chat(
        self,
        messages: list[dict[str, str]],
        system_prompt: str = "你是一个专业、耐心的 AI 助教与智能导师 LearnFlow Tutor，回答生动、清晰、循序渐进。",
        model: Optional[str] = None,
        temperature: float = 0.7,
        scene: str = "",
    ) -> AsyncIterator[str]:
        """向当前账号配置的 OpenAI 兼容接口发起流式对话，并记录用户私有 AI 用量。"""
        cfg = get_current_llm_config()
        base_url = await asyncio.to_thread(
            validate_llm_base_url, cfg["base_url"], resolve_dns=True
        )
        api_key = cfg["api_key"]
        target_model = model or cfg["model"] or settings.server_llm_model
        url = f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload_messages = []
        if system_prompt:
            payload_messages.append({"role": "system", "content": system_prompt})
        payload_messages.extend(messages)

        prompt_estimate = _estimate_prompt_tokens(system_prompt, messages)
        usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        completion_chars = 0
        response_ok = False
        recorded = False

        def _finalize_usage() -> None:
            nonlocal recorded
            if recorded:
                return
            recorded = True
            pt = int(usage.get("prompt_tokens") or prompt_estimate)
            ct = int(
                usage.get("completion_tokens")
                or ((completion_chars + 3) // 4 if completion_chars else 0)
            )
            record_current_ai_usage(scene=scene, model=target_model, prompt_tokens=pt, completion_tokens=ct)

        client = self._get_client()
        try:
            for attempt in range(2):
                include_usage = attempt == 0
                payload = {
                    "model": target_model,
                    "messages": payload_messages,
                    "stream": True,
                    "temperature": temperature,
                }
                if include_usage:
                    payload["stream_options"] = {"include_usage": True}
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    if response.status_code == 400 and include_usage:
                        err_body = await response.aread()
                        if b"stream_options" in err_body.lower() or b"stream_option" in err_body.lower():
                            continue
                        logger.warning(
                            "上游 LLM 返回错误 HTTP 400: %s",
                            err_body.decode("utf-8", errors="ignore")[:300],
                        )
                        raise RuntimeError("上游 LLM 返回错误 HTTP 400")
                    if response.status_code != 200:
                        err_body = await response.aread()
                        logger.warning(
                            "上游 LLM 返回错误 HTTP %s: %s",
                            response.status_code,
                            err_body.decode("utf-8", errors="ignore")[:300],
                        )
                        raise RuntimeError(f"上游 LLM 返回错误 HTTP {response.status_code}")

                    response_ok = True
                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line:
                            continue
                        if line.startswith("data:"):
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                data_json = json.loads(data_str)
                                u = data_json.get("usage")
                                if isinstance(u, dict):
                                    usage["prompt_tokens"] = int(u.get("prompt_tokens") or usage.get("prompt_tokens") or 0)
                                    usage["completion_tokens"] = int(u.get("completion_tokens") or usage.get("completion_tokens") or 0)
                                choices = data_json.get("choices") or []
                                if choices:
                                    delta = choices[0].get("delta", {}) or {}
                                    content = delta.get("content", "")
                                    if content:
                                        completion_chars += len(content)
                                        yield content
                            except Exception:
                                continue
                    _finalize_usage()
                    return
            raise RuntimeError("上游 LLM 返回 HTTP 400（stream_options 不兼容）")
        except Exception as e:
            logger.error("云端服务端大模型请求异常: %s", e)
            raise e
        finally:
            if response_ok and not recorded:
                _finalize_usage()

    def extract_prompt_from_request(self, path: str, body: Any) -> tuple[str, list[dict[str, str]]]:
        """根据不同的前端请求路径解析用户提问与上下文。"""
        data = {}
        if isinstance(body, (bytes, bytearray)):
            try:
                data = json.loads(body.decode("utf-8"))
            except Exception:
                data = {}
        elif isinstance(body, str):
            try:
                data = json.loads(body)
            except Exception:
                data = {"message": body}
        elif isinstance(body, dict):
            data = body

        system_prompt = "你是 LearnFlow 智能学习导师。用生动通俗的语言讲解，支持 LaTeX 格式公式与 Markdown 排版。"

        # 注入云端存储的学习者认知画像（因材施教与薄弱点针对性引导）
        try:
            from server.db import relay_db
            profile = relay_db.get_learner_profile_sync()
            bg = profile.get("background_summary", "")
            if bg:
                system_prompt += f"\n[学习者认知背景]：{bg}"
            misconceptions = [
                m.get("topic")
                for m in profile.get("misconceptions", [])
                if m.get("status", "active") == "active" and m.get("topic")
            ]
            if misconceptions:
                system_prompt += f"\n[近期认知薄弱点]：{', '.join(misconceptions[:5])}（请在讲解中针对性巩固）。"
            if profile.get("socratic_mode", True) and any(kw in path for kw in ("ask", "chat", "tutor")):
                system_prompt += "\n[导学模式]：苏格拉底式启发引导为主，优先反问引导思考，避免直接抛出完整答案。"
        except Exception:
            pass
        messages = []

        # 1. 助教答疑 /api/courses/{id}/ask 或 /api/tutor/chat
        if "ask" in path or "chat" in path or "tutor" in path:
            question = data.get("question") or data.get("message") or data.get("content") or ""
            history = data.get("history") or []
            for h in history:
                if isinstance(h, dict) and "role" in h and "content" in h:
                    messages.append({"role": h["role"], "content": str(h["content"])})
            if question:
                messages.append({"role": "user", "content": str(question)})
            if not messages:
                messages.append({"role": "user", "content": "你好，请作为助教为我讲解当前知识点。"})

        # 2. 大纲生成 /api/courses/generate-outline 或 /api/courses/{id}/generate
        elif "generate" in path or "outline" in path:
            topic = data.get("topic") or "计算机与编程基础"
            level = data.get("level") or "初学者"
            chapter_count = data.get("chapter_count") or 5
            system_prompt = "你是一个资深教育专家与课程架构师，善于将复杂的知识体系拆解为层层递进、逻辑清晰的教学大纲。"
            messages.append({
                "role": "user",
                "content": f"请为主题为「{topic}」、面向难度「{level}」的学习者规划一门包含约 {chapter_count} 个章节的系统课程大纲，要求结构严密、通俗易懂。",
            })

        # 3. 错题解析 / 拍照答疑 /api/solve/snap 或 /api/banks/questions/{id}/ai-explain
        elif "solve" in path or "explain" in path:
            title = data.get("title") or data.get("question") or data.get("hint") or ""
            picked = data.get("picked") or []
            system_prompt = "你是一位擅长归纳总结解题技巧的特级名师，对各类经典考题提供循循善诱、直击要害的深度解析与思路拆解。"
            # A4（v0.5.10 体检）：题面为空且无选项时不产出消息——dispatch 层守卫
            # 据此拒绝喂模型（旧实现拼出「题目内容：\n…[]」静态串绕过守卫）
            if not str(title).strip() and not picked:
                return system_prompt, []
            messages.append({
                "role": "user",
                "content": f"题目内容：{title}\n用户所选选项或疑问：{picked}\n请给出详尽透彻的题目剖析、正确答案推导过程与核心考点巩固。",
            })

        # 4. 思维导图 Agent / 章节修订
        elif "agent" in path or "revise" in path:
            instruction = data.get("instruction") or data.get("message") or "请根据上下文润色和补充内容。"
            content = data.get("content") or ""
            messages.append({
                "role": "user",
                "content": f"需要修改/扩充的内容：\n{content}\n\n修改要求：{instruction}",
            })

        else:
            # A4：无真实提问内容时不产出消息（旧实现把空 body 序列化成 "{}" 喂模型），
            # 交给 stream_sse_response 的空消息守卫拒绝调用
            msg_str = str(data.get("message") or data.get("content") or "")
            if not msg_str.strip():
                return system_prompt, []
            messages.append({"role": "user", "content": msg_str})

        return system_prompt, messages

    async def stream_sse_response(self, path: str, body: Any) -> AsyncIterator[bytes]:
        """将云端大模型生成的流式内容包装为前端可直接消费的 LearnFlow 标准 SSE 格式。"""
        system_prompt, messages = self.extract_prompt_from_request(path, body)

        # P2-1：无有效提问绝不喂模型——旧 extract 兜底会把空 body 序列化成
        # "{}" 当作问题发给大模型白烧 token
        if not messages or not str(messages[-1].get("content") or "").strip():
            yield (
                "data: "
                + json.dumps(
                    {"type": "error", "detail": "请求缺少有效的提问内容，已拒绝调用大模型。"},
                    ensure_ascii=False,
                )
                + "\n\n"
            ).encode("utf-8")
            return

        try:
            async for delta_text in self.stream_chat(messages, system_prompt=system_prompt, scene=path):
                sse_frame = f"data: {json.dumps({'type': 'delta', 'text': delta_text}, ensure_ascii=False)}\n\n"
                yield sse_frame.encode("utf-8")

            # 正常完成帧
            yield b"data: {\"type\": \"done\"}\n\n"
        except Exception as e:
            err_msg = "云端大模型服务调用失败，请检查模型配置或稍后重试"
            logger.error("云端大模型服务调用失败: %s", e)
            err_frame = f"data: {json.dumps({'type': 'error', 'detail': err_msg}, ensure_ascii=False)}\n\n"
            yield err_frame.encode("utf-8")


server_llm_service = ServerLLMService()


def resolve_effective_ai_mode(cfg: dict[str, Any], worker_online: Optional[bool] = None) -> dict[str, Any]:
    """issue 25：状态接口与 dispatch_ai_request 共用的生效模式判定。

    返回 {"effective_ai_mode": "cloud"|"local"|"unavailable",
          "available": bool, "reason": Optional[str]}。

    - cloud：配置了云端大模型 → cloud，否则 unavailable（未配置云端模型）；
    - local：节点在线 → local，节点离线 → unavailable（原因：本地节点未连接）；
    - auto ：节点在线 → local；节点离线且云端已配置 → cloud；否则 unavailable。
    """
    mode = (cfg.get("ai_mode") or "auto").lower()
    configured = bool(cfg.get("configured"))
    online = tunnel_manager.is_worker_online() if worker_online is None else bool(worker_online)

    if mode == "cloud":
        if configured:
            return {
                "effective_ai_mode": "cloud",
                "available": True,
                "reason": None,
            }
        return {
            "effective_ai_mode": "unavailable",
            "available": False,
            "reason": "当前设置为「云端 AI 模式」，但当前账号尚未配置云端大模型（请填写 Base URL / API Key / Model）。",
        }
    if mode == "local":
        if online:
            return {
                "effective_ai_mode": "local",
                "available": True,
                "reason": None,
            }
        return {
            "effective_ai_mode": "unavailable",
            "available": False,
            "reason": "本地 AI 节点未连接，当前设置为「强制本地模式 (local)」，请启动本地客户端。",
        }
    # auto
    if online:
        return {"effective_ai_mode": "local", "available": True, "reason": None}
    if configured:
        return {"effective_ai_mode": "cloud", "available": True, "reason": None}
    return {
        "effective_ai_mode": "unavailable",
        "available": False,
        "reason": "本地 AI 节点未连接，且当前账号未配置云端大模型。请启动本地客户端，或在设置中配置云端大模型 API。",
    }


async def dispatch_ai_request(
    method: str,
    path: str,
    headers: Optional[dict[str, str]] = None,
    query_params: Optional[dict[str, Any]] = None,
    body: Any = None,
    timeout: float = 180.0,
) -> AsyncIterator[bytes]:
    """统一 AI 请求调度器。

    根据 settings.ai_mode（"cloud" | "local" | "auto"）进行智能分流：
    1. cloud 模式：直接在服务端调用服务端大模型流式直出；
    2. local 模式：通过反向隧道穿透到本地电脑执行；
    3. auto 模式：
       - 若本地 Worker 在线，优先反向代理至本地（保护隐私与离线算力）；
       - 若本地 Worker 离线，自动无缝平滑回退至云端服务端大模型！
    """
    cfg = get_current_llm_config()
    mode = (cfg.get("ai_mode") or "auto").lower()
    configured = bool(cfg.get("configured"))
    decision = resolve_effective_ai_mode(cfg)

    # 1. 强制走云端模式
    if mode == "cloud":
        if not configured:
            err = decision.get("reason") or "当前设置为「云端 AI 模式」，但当前账号尚未配置云端大模型（请在设置中填写自己的 Base URL / API Key / Model）。"
            yield f"data: {json.dumps({'type': 'error', 'detail': err}, ensure_ascii=False)}\n\n".encode("utf-8")
            return

        logger.info("[AI Dispatch] 使用云端内置 LLM 模式执行: %s", path)
        async for chunk in server_llm_service.stream_sse_response(path, body):
            yield chunk
        return

    # 2. 强制走本地模式
    elif mode == "local":
        if decision["effective_ai_mode"] != "local":
            err = decision.get("reason") or "本地 AI 节点未连接，当前设置为「强制本地模式 (local)」，请启动本地客户端。"
            yield f"data: {json.dumps({'type': 'error', 'detail': err}, ensure_ascii=False)}\n\n".encode("utf-8")
            return
        logger.info("[AI Dispatch] 强制使用本地 Worker 反向隧道执行: %s", path)
        try:
            async for chunk in tunnel_manager.dispatch_request(
                method=method, path=path, headers=headers, query_params=query_params, body=body, timeout=timeout
            ):
                yield chunk
        except (WorkerOfflineError, WorkerRequestTimeoutError) as e:
            yield (
                "data: "
                + json.dumps({"type": "error", "detail": str(e)}, ensure_ascii=False)
                + "\n\n"
            ).encode("utf-8")
        return

    # 3. 自动模式 (auto)
    else:
        if tunnel_manager.is_worker_online():
            logger.info("[AI Dispatch] [Auto] 本地 Worker 在线，优先派发到本地: %s", path)
            try:
                emitted = False
                async for chunk in tunnel_manager.dispatch_request(
                    method=method, path=path, headers=headers, query_params=query_params, body=body, timeout=timeout
                ):
                    emitted = True
                    yield chunk
                return
            except (WorkerOfflineError, WorkerRequestTimeoutError) as e:
                logger.warning("[AI Dispatch] 本地 Worker 派发异常 (%s)", e)
                if emitted:
                    # P2-5（v0.5.8 全量体检）：已向客户端下发过本地半截回答——
                    # 再回退云端重发完整回答会拼成「半截本地 + 完整云端」重复内容。
                    # 终止并如实告知，而不是静默二次拼接
                    yield (
                        "data: "
                        + json.dumps(
                            {"type": "error", "detail": "本地节点流式中途中断，本次回答不完整，请重试。"},
                            ensure_ascii=False,
                        )
                        + "\n\n"
                    ).encode("utf-8")
                    return
                # 未产出任何内容，才平滑回退到云端

        # 本地离线或异常，回退至云端
        if configured:
            logger.info("[AI Dispatch] [Auto] 本地离线，自动无缝回退到云端内置 LLM 驱动: %s", path)
            async for chunk in server_llm_service.stream_sse_response(path, body):
                yield chunk
        else:
            err = "本地 AI 节点未连接，且当前账号未配置云端大模型。请启动本地客户端，或在设置中配置当前账号的云端大模型 API。"
            yield f"data: {json.dumps({'type': 'error', 'detail': err}, ensure_ascii=False)}\n\n".encode("utf-8")
