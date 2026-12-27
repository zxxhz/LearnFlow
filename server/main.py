"""FastAPI 入口主应用。

包含：
1. 静态文件托管（前端构建产物 / SPA 回退路由）。
2. Token 鉴权中间件（RelayAuthMiddleware）。
3. 反向隧道长连接端点 /ws/relay。
4. 数据同步端点 /api/relay/...。
5. 智能路由策略：
   - 数据读取类请求（课程、文档讲义、题库、错题、导图）：优先从云端 SQLite 读取，本地离线也能查看；
   - AI 与大模型请求：接入 dispatch_ai_request 统一调度（支持 cloud 云端直出、local 本地隧道与 auto 平滑降级）；
   - 普通非 AI 请求：本地在线时反向代理，本地离线时友好提示。
"""
import contextlib
import html
import json
import logging
import mimetypes
import re
import secrets
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Body, FastAPI, HTTPException, Request, Response, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from server.admin_api import router as admin_router
from server.admin_auth import ensure_setup_token, is_https_request
from server.admin_db import admin_db
from server.api_sync import router as sync_router
from server.api_system import router as system_router
from server.auth import (
    RelayAuthMiddleware,
    auth_rate_limiter,
    extract_client_ip,
    extract_token_from_scope,
    render_token_entry_html,
)
from server.config import settings
from server.db import AttemptConflictError, question_content_digest, relay_db
from server.llm import dispatch_ai_request, server_llm_service
from server.prompt import DEFAULT_BANK_AI_PROMPT, build_server_explain_messages, judge_answer
from server.tenancy import (
    get_current_ai_usage_summary,
    get_current_llm_config,
    is_current_llm_configured,
)
from server.tunnel import (
    WorkerOfflineError,
    WorkerRequestTimeoutError,
    handle_relay_websocket,
    tunnel_manager,
)

ADMIN_UI_DIR = (Path(__file__).resolve().parent / "admin_ui").resolve()

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}


class BankRoundRequest(BaseModel):
    mode: str = "all"
    size: int = 20


class BankAttemptRequest(BaseModel):
    question_id: str
    content: list[str] = Field(default_factory=list)
    is_doubtful: bool = False
    # 主观题（essay）自查：None=仅返回参考答案不落库（grade_pending）；True/False=按自评落库
    self_passed: bool | None = None
    # issue 07：请求/备份/重试贯穿同一作答 ID（可选；缺省由服务端生成）
    attempt_id: str | None = Field(default=None, max_length=64)


class BankExplainRequest(BaseModel):
    picked: list[str] = Field(default_factory=list)

logger = logging.getLogger("server.main")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


class _TokenLogFilter(logging.Filter):
    """访问日志 token 脱敏（v0.5.8 全量体检 P1-2）：对齐本地后端 _TokenLogFilter。

    旧客户端兼容路径仍接受 ?token=...，该共享令牌此前会完整落 uvicorn access log /
    反代 / Docker 日志——任何能读到日志的一方即获得云端全部读写权。"""
    _TOKEN_RE = re.compile(r"([?&])token=[^&\s]+")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if "token=" in msg:
                record.msg = self._TOKEN_RE.sub(r"\1token=***", msg)
                record.args = None
        except Exception:  # noqa: BLE001
            pass
        return True


logging.getLogger("uvicorn.access").addFilter(_TokenLogFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """服务端生命周期管理。"""
    logger.info("LearnFlow 云端中转服务端正在启动...")
    logger.info("配置端口: %s", settings.port)
    logger.info("静态资源目录: %s", settings.static_dir)
    logger.info("数据存储目录: %s", settings.data_dir)

    # 初始化管理端数据库与每用户租户数据目录
    admin_db.init_db_sync()
    if not admin_db.has_admin():
        token = ensure_setup_token()
        logger.warning(
            "尚未初始化管理员：请访问 /admin，使用一次性初始化码完成建号与 2FA 绑定。"
            "初始化码: %s（仅本次启动日志中可见，不会写入磁盘；如需固定，可设置环境变量 ADMIN_SETUP_TOKEN）",
            token,
        )
    else:
        logger.info("管理后台已就绪: /admin（用户访问入口: /app，公开首页: /）")

    yield

    logger.info("LearnFlow 云端中转服务端正在关闭...")


app = FastAPI(
    title="LearnFlow Relay Server",
    description="LearnFlow 独立的自建云端中转服务端（Web静态托管、Token鉴权、WebSocket反向隧道、云端AI模式与数据中转）",
    version="1.1.0",
    lifespan=lifespan,
)

# 挂载 CORS 中间件（v0.5.8 全量体检 P3-1）：allow_origins=['*'] 与
# allow_credentials=True 组合是反模式——cookie 一旦调整为 SameSite=None 或关闭
# 鉴权，任意网页即可携带凭据跨源读写全部 API。本服务只被自家 SPA 同源访问，
# 默认不放开任何跨源；确有需要经 CORS_ORIGINS 环境变量显式白名单
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=bool(settings.cors_origins),
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["x-server-token", "x-access-token", "content-type"],
)

# 挂载 Token 鉴权中间件
app.add_middleware(RelayAuthMiddleware)


class SecurityHeadersMiddleware:
    """安全响应头（v0.5.8 全量体检 P3-2）：对齐本地后端 _SecurityHeaders 基线。

    SPA 为 Vite 产物（无内联脚本），script-src 'self' 收紧；auth 录入页含内联
    JS 且自行携带宽松 CSP，此处对已有 CSP 的响应不覆盖。最后 add（最外层），
    使鉴权页短路响应同样经过这里。"""

    _CSP = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Any):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}

                def _add(name: bytes, value: bytes) -> None:
                    if name not in existing:
                        headers.append((name, value))

                _add(b"x-content-type-options", b"nosniff")
                _add(b"referrer-policy", b"no-referrer")
                _add(b"x-frame-options", b"DENY")
                content_type = next(
                    (v for k, v in headers if k.lower() == b"content-type"), b""
                )
                if b"text/html" in content_type.lower():
                    _add(b"content-security-policy", self._CSP.encode("latin-1"))
                    _add(b"permissions-policy", b"camera=(), microphone=(), geolocation=()")
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


# 最后挂载 = 最外层：鉴权页 / SPA / API 全部响应都带上安全头
app.add_middleware(SecurityHeadersMiddleware)

# 挂载数据同步、状态 API 与管理后台路由
app.include_router(admin_router)
app.include_router(sync_router)
app.include_router(system_router)


# ----------------------------------------------------
# 1. 反向隧道 WebSocket 接入端点
# ----------------------------------------------------
@app.websocket("/ws/relay")
async def websocket_relay_endpoint(websocket: WebSocket):
    """本地客户端 Worker 反向连接接入点。"""
    await handle_relay_websocket(websocket)


# ----------------------------------------------------
# 2. 探针与基础状态端点
# ----------------------------------------------------
@app.get("/health")
async def health_check():
    """轻量级探针检测（公开，供 Docker / 反代健康检查）。"""
    return {
        "status": "ok",
        "service": "LearnFlow-Relay-Server",
        "worker_online": tunnel_manager.is_worker_online(),
        "auth_enabled": True,
    }


@app.post("/auth/verify")
async def auth_verify(request: Request):
    """SPA 密钥录入页校验成功后下发 HttpOnly Cookie（仅用户 API key）。"""
    client_ip = extract_client_ip(request.scope)
    if auth_rate_limiter.is_blocked(client_ip):
        raise HTTPException(status_code=429, detail="尝试次数过多，请稍后再试")
    token, _source = extract_token_from_scope(request.scope)
    user = admin_db.get_api_user_by_key(token) if token else None
    if not user or not user.get("enabled"):
        auth_rate_limiter.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="访问密钥错误或已失效")
    auth_rate_limiter.reset(client_ip)
    admin_db.touch_api_user_last_used(str(user["id"]), ip=client_ip, force=True)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        "lf_server_token",
        token,
        max_age=2592000,
        path="/",
        samesite="lax",
        httponly=True,
        secure=is_https_request(request),
    )
    return resp


# ----------------------------------------------------
# 3. 智能路由：数据优先从云端 SQLite 查询
# ----------------------------------------------------
@app.get("/api/courses")
async def get_courses_list():
    """获取课程列表：优先从云端 SQLite 返回，若为空且本地在线则穿透向本地拉取。"""
    courses = await relay_db.list_courses()
    if courses:
        return courses
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", "/api/courses")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    return []


@app.get("/api/courses/{course_id}")
async def get_course_detail(course_id: str):
    """获取课程详情与大纲章节。"""
    course = await relay_db.get_course(course_id)
    if course:
        return course
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", f"/api/courses/{course_id}")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    raise HTTPException(status_code=404, detail="课程未在云端找到，且本地节点未在线")


@app.get("/api/documents/{doc_id}/content")
async def get_document_content(doc_id: str):
    """获取文档正文讲义内容。

    返回结构与桌面端 DocumentContentOut 严格对齐：
    { document: {...}, markdown: str, blocks: [] }，
    否则纯 Web 阅读器读 document.* / blocks.length 会直接崩溃。
    """
    doc = await relay_db.get_document(doc_id)
    if doc and doc.get("content"):
        return {
            "document": {
                "id": doc["id"],
                "course_id": doc.get("course_id", ""),
                "chapter_index": doc.get("chapter_index", 0),
                "title": doc.get("title", ""),
                "version": doc.get("version", 1),
                "status": doc.get("status", "done"),
                "source": doc.get("source", "generated"),
                "summary": doc.get("summary"),
                "updated_at": doc.get("updated_at", ""),
            },
            "markdown": doc["content"],
            "blocks": [],  # 云端未存逐段索引，阅读器按整篇 markdown 渲染
        }
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", f"/api/documents/{doc_id}/content")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    raise HTTPException(status_code=404, detail="章节文档内容不存在")


@app.get("/api/banks")
async def get_banks_list(request: Request):
    """获取题库列表；?document_id= 过滤挂靠该章节的题库（与桌面端同口径）。"""
    document_id = request.query_params.get("document_id")
    banks = await relay_db.list_banks(document_id)
    if banks:
        return banks
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", "/api/banks")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    return []


@app.get("/api/banks/chapter-options")
async def get_bank_chapter_options():
    """可挂靠章节列表（须先于 /api/banks/{bank_id} 静态注册防路由截断）。"""
    options = await relay_db.list_chapter_options()
    if options:
        return options
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full(
                "GET", "/api/banks/chapter-options"
            )
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    return []


@app.get("/api/banks/default-prompt")
async def get_default_bank_prompt():
    """获取系统默认的错题答疑 AI 提示词（须先于 /api/banks/{bank_id} 静态注册防路由截断）。"""
    return {"default_prompt": DEFAULT_BANK_AI_PROMPT}


async def _read_json_dict(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="请求体必须为合法 JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="请求体必须为 JSON 对象")
    return data


async def _read_limited_body(request: Request, max_bytes: int) -> bytes:
    cl = request.headers.get("content-length")
    if cl:
        try:
            if int(cl) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"请求体超过上限 ({max_bytes} 字节)",
                )
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"请求体超过上限 ({max_bytes} 字节)",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/banks/polish-prompt")
async def polish_bank_prompt(request: Request):
    """润色题库 AI 提示词。"""
    body = await _read_json_dict(request)
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "POST", "/api/banks/polish-prompt", body=json.dumps(body).encode("utf-8")
            )
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception as e:
            # P1-1：吞异常会让「隧道转发本地」分支静默失效且无任何告警，必须留痕
            logger.warning("polish-prompt 隧道转发本地失败，回退云端: %s", e)

    if not is_current_llm_configured():
        raise HTTPException(status_code=400, detail="当前账号尚未配置云端大模型，请在设置中配置自己的 SERVER_LLM_API_KEY")

    prompt = (body.get("prompt") or "").strip() or DEFAULT_BANK_AI_PROMPT
    bank_name = (body.get("bank_name") or "").strip()
    system_prompt = "你是一位精通教学大纲与试题解析的资深教研专家，擅长优化大模型题库解析提示词。"
    user_msg = f"题库名称：{bank_name or '综合题库'}\n\n待润色的原提示词：\n{prompt}\n\n请输出一段结构严密、去AI腔且富含针对性教学引导规则的高质量题库解析系统提示词。"
    accumulated = []
    async for delta in server_llm_service.stream_chat(
        [{"role": "user", "content": user_msg}],
        system_prompt=system_prompt,
        scene="/api/banks/polish-prompt",
    ):
        accumulated.append(delta)
    return {"polished_prompt": "".join(accumulated).strip()}


@app.post("/api/banks/attempts")
async def submit_bank_attempt(body: BankAttemptRequest):
    """提交作答并即时判分（服务端独立运行直接判题落库，离线与多端同步全闭环）。"""
    def _conflict_response(
        conflict: Optional[dict[str, Any]],
        source: str,
        detail: str = "该作答已按原自评结果落库，如需改评请重新提交",
    ) -> JSONResponse:
        """409 显式携带判冲突端记录及来源，避免客户端改查另一端时掩盖双端评分差异。"""
        content: dict[str, Any] = {
            "detail": detail,
            "conflict_source": source,
        }
        if isinstance(conflict, dict) and conflict:
            content["conflict"] = conflict
        return JSONResponse(status_code=409, content=content)

    # 转发本地前先查云端同 attempt_id 记录：跨端同 ID 已按相反自评落库时直接报 409，
    # 避免本地按新结果写入后才在备份阶段被云端静默保留旧结果。
    if body.attempt_id and body.self_passed is not None:
        try:
            existing = await relay_db.get_bank_attempt(body.attempt_id.strip(), body.question_id)
        except AttemptConflictError as e:
            return _conflict_response(None, "cloud", str(e))
        except LookupError:
            existing = None
        if existing is not None:
            q = await relay_db.get_question_by_id(body.question_id)
            if (
                q is not None
                and str(q.get("qtype") or "") == "essay"
                and bool(existing.get("passed")) != bool(body.self_passed)
            ):
                return _conflict_response(existing, "cloud")

    # 云端原生（本地节点离线）：按同一 attempt_id 幂等落库；判分以云端结果为准
    def _submit_cloud() -> dict[str, Any]:
        return relay_db.submit_bank_attempt(
            body.question_id,
            body.content,
            body.is_doubtful,
            attempt_id=body.attempt_id,
            created_at=None,
            self_passed=body.self_passed,
        )

    if tunnel_manager.is_worker_online():
        try:
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "POST", "/api/banks/attempts", body=json.dumps(body.model_dump()).encode("utf-8")
            )
            # 仅本地成功时云端备份落库（保证离线与双向同步数据一致）
            if 200 <= status_code < 300:
                try:
                    # issue 07：贯穿同一作答 ID，并保存本地权威判分结果（不重新判分）
                    await _backup_attempt_to_cloud(body, resp_body, status_code)
                except AttemptConflictError as e:
                    conflict = None
                    try:
                        conflict = await relay_db.get_bank_attempt(
                            str(body.attempt_id or "").strip(), body.question_id
                        )
                    except Exception:
                        pass
                    return _conflict_response(conflict, "cloud", str(e))
                except Exception as e:
                    logger.warning("作答云端备份落库失败（不影响本地结果）: %s", e)
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("作答隧道转发本地失败，回退云端判分: %s", e)

    try:
        result = await _submit_cloud()
        return result
    except AttemptConflictError as e:
        conflict = None
        try:
            conflict = await relay_db.get_bank_attempt(
                str(body.attempt_id or "").strip(), body.question_id
            )
        except Exception:
            pass
        return _conflict_response(conflict, "cloud", str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/banks/attempts/{attempt_id}")
async def get_bank_attempt(attempt_id: str, request: Request):
    """按 attempt_id 查询已落库作答（供客户端在改评前确认原结果）；不存在 404。"""
    question_id = (request.query_params.get("question_id") or "").strip()
    if tunnel_manager.is_worker_online():
        try:
            qs = f"?question_id={urllib.parse.quote(question_id)}" if question_id else ""
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "GET", f"/api/banks/attempts/{attempt_id}{qs}"
            )
            if status_code != 404:
                return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception as e:
            logger.warning("查询作答隧道转发本地失败，回退云端: %s", e)
    try:
        return await relay_db.get_bank_attempt(attempt_id, question_id=question_id or None)
    except AttemptConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


async def _backup_attempt_to_cloud(body: BankAttemptRequest, resp_body: bytes, status_code: int) -> None:
    """issue 07：把本地权威作答结果按同一 ID 备份到云端（不重新判分）。"""
    if not (200 <= status_code < 300):
        return
    try:
        local_res = json.loads(resp_body.decode("utf-8") or "{}")
    except Exception:
        local_res = {}
    if not isinstance(local_res, dict):
        local_res = {}
    attempt_id = str(local_res.get("attempt_id") or body.attempt_id or "").strip() or None
    passed = local_res.get("passed")
    if local_res.get("grade_pending") and body.self_passed is None:
        # 主观题仅核对参考答案、学员尚未自评：不落库
        return
    if passed is None:
        # 本地结果缺判分时再按当前题目判一次，仍保证同一 ID 与撤回口径
        q = await relay_db.get_question_by_id(body.question_id)
        passed = judge_answer(
            str((q or {}).get("qtype") or "single"),
            str((q or {}).get("answer") or ""),
            body.content,
        )
    created_at = local_res.get("created_at") or local_res.get("answered_at") or None
    await relay_db.submit_bank_attempt(
        body.question_id,
        body.content,
        body.is_doubtful,
        attempt_id=attempt_id,
        passed=bool(passed),
        created_at=created_at if isinstance(created_at, str) and created_at else None,
        force_local_result=True,
        # 主观题备份同样把最终评分作为自评结果校验：云端同 ID 已是相反结果时抛
        # AttemptConflictError，避免备份静默返回旧结果、双端评分分裂。
        self_passed=bool(passed),
    )


@app.post("/api/banks/attempts/{attempt_id}/revoke")
async def revoke_bank_attempt(attempt_id: str):
    """issue 07：撤回答作（贯穿同一 attempt_id；本地在线优先本地执行再备份云端）。"""
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "POST", f"/api/banks/attempts/{attempt_id}/revoke"
            )
            if 200 <= status_code < 300:
                try:
                    await relay_db.revoke_bank_attempt(attempt_id)
                except LookupError:
                    pass  # 本地已撤回/云端无此记录，保持与本地一致的响应
                except Exception as e:
                    logger.warning("撤回云端备份失败（不影响本地结果）: %s", e)
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception as e:
            logger.warning("撤回隧道转发本地失败，回退云端撤回: %s", e)
    try:
        return await relay_db.revoke_bank_attempt(attempt_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))


@app.get("/api/banks/{bank_id}")
async def get_bank_detail(bank_id: str):
    """获取单个题库信息。"""
    bank = await relay_db.get_bank(bank_id)
    if bank:
        return bank
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", f"/api/banks/{bank_id}")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    raise HTTPException(status_code=404, detail="题库不存在")


@app.get("/api/banks/{bank_id}/wrong")
async def get_bank_wrong(bank_id: str):
    """获取题库错题列表。"""
    wrongs = await relay_db.get_bank_wrong_questions(bank_id)
    if wrongs:
        return wrongs
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", f"/api/banks/{bank_id}/wrong")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    return []


@app.get("/api/banks/{bank_id}/stats")
async def get_bank_stats(bank_id: str):
    """获取单个题库做题统计数据。"""
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "GET", f"/api/banks/{bank_id}/stats"
            )
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception:
            pass

    stats = await relay_db.get_bank_stats(bank_id)
    if stats is not None:
        return stats
    raise HTTPException(status_code=404, detail="题库不存在")


@app.post("/api/banks/{bank_id}/question-images")
async def question_images(
    bank_id: str,
    question_ids: list[str] = Body(embed=True, min_length=1, max_length=50),
):
    if tunnel_manager.is_worker_online():
        try:
            code, _, data = await tunnel_manager.dispatch_full(
                "POST", f"/api/banks/{urllib.parse.quote(bank_id, safe='')}/question-images",
                body=json.dumps({"question_ids": question_ids}).encode("utf-8"),
            )
            if code not in (404, 405):
                return Response(content=data, status_code=code, media_type="application/json")
        except Exception as e:
            logger.warning("模考配图转发失败，回退云端: %s", e)
    return {"images": await relay_db.get_bank_images(bank_id, question_ids)}


@app.post("/api/banks/{bank_id}/round")
async def draw_bank_round(bank_id: str, body: BankRoundRequest):
    """题库抽题组轮（支持做新题、做题、错题重刷、随机模式；服务端独立运行可直接开刷）。"""
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "POST", f"/api/banks/{bank_id}/round", body=json.dumps(body.model_dump()).encode("utf-8")
            )
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception as e:
            logger.warning("抽题轮隧道转发本地失败，回退云端原生抽题: %s", e)

    questions, pool_size, bank = await relay_db.draw_bank_round(bank_id, body.mode, body.size)
    if not bank:
        raise HTTPException(status_code=404, detail="题库不存在")
    if not questions:
        if body.mode == "wrong":
            detail = f"错题池为空（共 {bank.get('question_count', 0)} 题）"
        elif body.mode == "today_wrong":
            detail = "今日错题为空，去刷题或重刷历史错题吧"
        elif body.mode == "new":
            detail = f"新题已全部刷完（题库共 {bank.get('question_count', 0)} 题均已作答过，可选择【做题模式】综合复习）"
        elif body.mode == "essay":
            detail = "该题库暂无简答/主观题"
        else:
            detail = "题库为空"
        raise HTTPException(status_code=400, detail=detail)

    return {
        "bank_id": bank_id,
        "mode": body.mode,
        "questions": questions,
        "wrong_pool_size": pool_size,
    }


@app.post("/api/banks/questions/{question_id}/ai-explain")
async def ai_explain_bank_question(question_id: str, body: BankExplainRequest, request: Request):
    """刷题错题 AI 流式深度解答（服务端独立运行时利用服务端配置的 LLM 直出）。"""
    cfg = get_current_llm_config()
    mode = (cfg.get("ai_mode") or "auto").lower()
    body_bytes = json.dumps(body.model_dump()).encode("utf-8")

    if mode == "local" and not tunnel_manager.is_worker_online():
        raise HTTPException(status_code=503, detail="本地 AI 节点未连接，当前设置为「强制本地模式 (local)」")

    if mode in ("local", "auto") and tunnel_manager.is_worker_online():
        async def _worker_explain_gen():
            emitted = False
            try:
                async for chunk in tunnel_manager.dispatch_request(
                    method="POST",
                    path=f"/api/banks/questions/{question_id}/ai-explain",
                    headers=dict(request.headers),
                    body=body_bytes,
                ):
                    emitted = True
                    yield chunk
                return
            except (WorkerOfflineError, WorkerRequestTimeoutError) as e:
                logger.warning("ai-explain 本地 Worker 异常: %s", e)
                if emitted or mode == "local" or not cfg.get("configured"):
                    err_detail = "本地节点流式中途中断，本次解析不完整，请重试。" if emitted else "本地节点调用失败，请稍后重试。"
                    yield f"data: {json.dumps({'type': 'error', 'detail': err_detail}, ensure_ascii=False)}\n\n".encode("utf-8")
                    return

            # 未下发过本地分片且 auto 模式云端已配置：平滑回退云端解析
            q_fb = await relay_db.get_question_by_id(question_id)
            if not q_fb:
                yield f"data: {json.dumps({'type': 'error', 'detail': '题目不存在'}, ensure_ascii=False)}\n\n".encode("utf-8")
                return
            # issue 23：生成前记录题目内容摘要，回写前比对，变化则丢弃旧结果
            q_digest_fb = question_content_digest(q_fb)
            bank_fb = await relay_db.get_bank(q_fb["bank_id"]) or {}
            sys_p, msgs = build_server_explain_messages(bank_fb, q_fb, body.picked)
            acc: list[str] = []
            try:
                async for delta in server_llm_service.stream_chat(
                    msgs, system_prompt=sys_p, scene=f"/api/banks/questions/{question_id}/ai-explain"
                ):
                    acc.append(delta)
                    yield f"data: {json.dumps({'type': 'delta', 'text': delta}, ensure_ascii=False)}\n\n".encode("utf-8")
            except Exception as exc:
                logger.error("云端回退解析异常: %s", exc)
                yield f"data: {json.dumps({'type': 'error', 'detail': '云端解析服务调用失败'}, ensure_ascii=False)}\n\n".encode("utf-8")
                return
            full = "".join(acc).strip()
            if full:
                try:
                    await relay_db.save_question_ai_explanation(question_id, full, expected_digest=q_digest_fb)
                except Exception as save_err:
                    logger.warning("缓存云端 AI 解析失败: %s", save_err)
            yield b'data: {"type": "done"}\n\n'

        return StreamingResponse(
            _worker_explain_gen(),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )

    if not cfg.get("configured"):
        raise HTTPException(status_code=400, detail="当前账号尚未配置云端大模型，请在设置中配置自己的 SERVER_LLM_API_KEY")

    q = await relay_db.get_question_by_id(question_id)
    if not q:
        raise HTTPException(status_code=404, detail="题目不存在")
    # issue 23：生成前保存题目内容版本摘要，回写前比对（变化则丢弃旧解析）
    q_digest = question_content_digest(q)
    bank = await relay_db.get_bank(q["bank_id"]) or {}

    sys_prompt, messages = build_server_explain_messages(bank, q, body.picked)
    accumulated: list[str] = []

    async def gen():
        try:
            async for delta in server_llm_service.stream_chat(
                messages, system_prompt=sys_prompt, scene=f"/api/banks/questions/{question_id}/ai-explain"
            ):
                accumulated.append(delta)
                yield f"data: {json.dumps({'type': 'delta', 'text': delta}, ensure_ascii=False)}\n\n"
        except Exception as exc:
            logger.error("云端 AI 解析流异常: %s", exc)
            yield f"data: {json.dumps({'type': 'error', 'detail': '云端解析服务调用失败'}, ensure_ascii=False)}\n\n"
            return

        full_text = "".join(accumulated).strip()
        if full_text:
            try:
                await relay_db.save_question_ai_explanation(
                    question_id, full_text, expected_digest=q_digest
                )
            except Exception as e:
                logger.warning("缓存云端 AI 解析失败: %s", e)

        yield "data: {\"type\": \"done\"}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@app.patch("/api/banks/questions/{question_id}")
async def update_bank_question(question_id: str, request: Request):
    """更新题目内容或答案（纠错改题）。"""
    body = await _read_json_dict(request)
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "PATCH", f"/api/banks/questions/{question_id}", body=json.dumps(body).encode("utf-8")
            )
            if 200 <= status_code < 300:
                try:
                    await relay_db.update_bank_question(question_id, body)
                except Exception as e:
                    logger.warning("改题云端备份失败（不影响本地结果）: %s", e)
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception as e:
            logger.warning("改题隧道转发本地失败，回退云端原生改题: %s", e)

    try:
        return await relay_db.update_bank_question(question_id, body)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/api/banks/{bank_id}")
async def update_bank(bank_id: str, request: Request):
    """更新题库名称或自定义 AI 提示词（issue 20：元数据变更刷新云端版本号）。"""
    body = await _read_json_dict(request)
    if "document_id" in body and body.get("document_id"):
        binding_err = await relay_db.bank_document_binding_error(str(body.get("document_id")))
        if binding_err:
            raise HTTPException(status_code=409, detail=binding_err)
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "PATCH", f"/api/banks/{bank_id}", body=json.dumps(body).encode("utf-8")
            )
            if 200 <= status_code < 300 and any(k in body for k in ("ai_prompt", "name", "document_id")):
                try:
                    await relay_db.update_bank_metadata(
                        bank_id,
                        name=body.get("name") if "name" in body else None,
                        ai_prompt=body.get("ai_prompt") if "ai_prompt" in body else None,
                        question_count=body.get("question_count") if "question_count" in body else None,
                        document_id=body.get("document_id") if "document_id" in body else None,
                    )
                except Exception as e:
                    logger.warning("题库元数据云端备份失败（不影响本地结果）: %s", e)
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception as e:
            logger.warning("题库更新隧道转发本地失败，回退云端: %s", e)

    if "ai_prompt" in body or "name" in body or "document_id" in body or "question_count" in body:
        try:
            ok = await relay_db.update_bank_metadata(
                bank_id,
                name=body.get("name") if "name" in body else None,
                ai_prompt=body.get("ai_prompt") if "ai_prompt" in body else None,
                question_count=body.get("question_count") if "question_count" in body else None,
                document_id=body.get("document_id") if "document_id" in body else None,
            )
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=404, detail="题库不存在")
    bank = await relay_db.get_bank(bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="题库不存在")
    return bank


@app.post("/api/study/ping")
async def study_ping(request: Request):
    """记录学习打点时长（在线/离线通用）。"""
    try:
        body = await request.json()
        sec = int(body.get("seconds", 30))
        if 0 < sec <= 300:
            await relay_db.record_study_ping(sec)
    except Exception:
        pass
    if tunnel_manager.is_worker_online():
        try:
            await tunnel_manager.dispatch_full("POST", "/api/study/ping", body=await request.body())
        except Exception:
            pass
    return {"ok": True}


@app.get("/api/mindmaps")
async def get_mindmaps_list():
    """获取思维导图列表。"""
    mindmaps = await relay_db.list_mindmaps()
    if mindmaps:
        return mindmaps
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", "/api/mindmaps")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass
    return []


@app.get("/api/mindmaps/{mindmap_id}")
async def get_mindmap_detail(mindmap_id: str):
    """获取思维导图详情（issue 08：统一 MindMapDetail 结构）。

    - 云端命中且能恢复出完整树（raw_json.root 优先，兼容旧 nodes）→ 直接返回云端统一结构；
    - 云端命中但该旧记录没有任何树数据（has_tree=False），或云端未命中 → 本地 Worker 在线时
      回退代理本地（本地未找到/出错再回落云端结果，最后 404）。
    """
    mm = await relay_db.get_mindmap(mindmap_id)
    cloud_has_tree = bool(mm and mm.get("has_tree"))
    if mm and cloud_has_tree:
        return mm

    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full(
                "GET", f"/api/mindmaps/{mindmap_id}"
            )
            if 200 <= status_code < 300:
                try:
                    local_mm = json.loads(body.decode("utf-8"))
                except Exception:
                    local_mm = None
                # 本地详情与云端统一结构对齐：补 settings 默认 dict 等
                if isinstance(local_mm, dict):
                    return local_mm
                return Response(content=body, status_code=status_code, media_type="application/json")
            if mm:
                return mm
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass

    if mm:
        return mm
    raise HTTPException(status_code=404, detail="思维导图不存在")


@app.get("/api/settings")
async def get_server_settings():
    """获取系统设置。

    若本地 Worker 在线优先代理获取；
    若本地 Worker 离线，安全降级返回云端服务端当前配置，避免纯 Web 模式下设置页 503 报错。
    """
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", "/api/settings")
            if status_code < 400:
                return Response(content=body, status_code=status_code, media_type="application/json")
            logger.debug("GET /api/settings 隧道返回 %s，降级返回云端配置", status_code)
        except Exception:
            pass

    cfg = get_current_llm_config()
    return {
        "llm": {
            "base_url": cfg["base_url"],
            "model": cfg["model"],
        },
        "scenes": {},
        "preferences": {
            "chapter_length": 3000,
            "exercises_per_kp": 3,
            "highlight_colors": {},
            "auto_highlight": False,
            "adhd_mode": "off",
        },
    }


# ----------------------------------------------------
# 3.1 学习者认知画像与学情中枢（支持云端 SQLite 离线直读与双向同步）
# ----------------------------------------------------
@app.get("/api/study/profile")
async def get_study_profile():
    """获取学习者认知画像与认知盲区。

    若本地 Worker 在线优先代理获取最新数据；
    若 Worker 离线，直接从云端 SQLite 读取已同步的画像与盲区，避免纯 Web 模式下 503 报错。
    """
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", "/api/study/profile")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass

    return await relay_db.get_learner_profile()


@app.put("/api/study/profile")
async def update_study_profile(request: Request):
    """更新学习者画像（背景描述与苏格拉底模式）。"""
    try:
        data = await request.json()
    except Exception as e:
        logger.warning("解析画像请求体异常: %s", e)
        data = {}

    bg = data.get("background_summary")
    sm = data.get("socratic_mode")

    if tunnel_manager.is_worker_online():
        try:
            body_bytes = json.dumps(data).encode("utf-8")
            status_code, _, resp_body = await tunnel_manager.dispatch_full(
                "PUT", "/api/study/profile", body=body_bytes
            )
            # 仅本地更新成功后才同步更新云端数据库
            if 200 <= status_code < 300:
                try:
                    await relay_db.update_learner_profile(background_summary=bg, socratic_mode=sm)
                except Exception as backup_err:
                    logger.warning("画像云端备份落库失败（不影响本地结果）: %s", backup_err)
            return Response(content=resp_body, status_code=status_code, media_type="application/json")
        except Exception as e:
            logger.warning("画像更新隧道转发本地失败，回退云端独立执行: %s", e)

    # 云端独立执行
    return await relay_db.update_learner_profile(background_summary=bg, socratic_mode=sm)


@app.post("/api/study/profile/reset")
@app.delete("/api/study/profile/reset")
async def reset_study_profile():
    """重置学习者画像与认知盲区。"""
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("POST", "/api/study/profile/reset")
            if 200 <= status_code < 300:
                try:
                    await relay_db.reset_learner_profile()
                except Exception as backup_err:
                    logger.warning("重置画像云端备份失败（不影响本地结果）: %s", backup_err)
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass

    return await relay_db.reset_learner_profile()


@app.delete("/api/study/profile/misconceptions/{misconception_id}")
async def delete_study_misconception(misconception_id: str):
    """移除单个认知盲区。"""
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full(
                "DELETE", f"/api/study/profile/misconceptions/{misconception_id}"
            )
            if 200 <= status_code < 300:
                try:
                    await relay_db.delete_misconception(misconception_id)
                except Exception as backup_err:
                    logger.warning("删除盲区云端备份失败（不影响本地结果）: %s", backup_err)
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass

    await relay_db.delete_misconception(misconception_id)
    return {"ok": True}


@app.get("/api/study/today")
async def get_study_today():
    """获取今日学情行动中枢数据。"""
    if tunnel_manager.is_worker_online():
        try:
            status_code, _, body = await tunnel_manager.dispatch_full("GET", "/api/study/today")
            return Response(content=body, status_code=status_code, media_type="application/json")
        except Exception:
            pass

    # 云端独立模式下的学情中枢
    profile = await relay_db.get_learner_profile()
    misconceptions = profile.get("misconceptions", [])
    active_mis = [
        {"id": m.get("id", ""), "topic": m.get("topic", ""), "tag": m.get("tag")}
        for m in misconceptions
        if m.get("status", "active") == "active"
    ][:5]

    courses = await relay_db.list_courses()
    last_read = None
    if courses:
        c = courses[0]
        docs = c.get("documents", [])
        if docs:
            d = docs[0]
            last_read = {
                "course_id": c["id"],
                "course_title": c["title"],
                "document_id": d.get("id") or d.get("document_id", ""),
                "chapter_index": d.get("chapter_index", 0),
                "chapter_title": d.get("title", ""),
            }

    # 错题数与错题池同口径现算（v0.5.3 体检 P3）：mistakes 表从不清理且 exercise
    # 来源塌缩为 None_None，行数不代表真实错题量
    bank_wrong_count = await relay_db.count_bank_wrong_questions()
    return {
        "last_read": last_read,
        "hard_bones": [],
        "bank_wrong_count": bank_wrong_count,
        "active_misconceptions": active_mis,
    }


# ----------------------------------------------------
# 4. 智能路由：AI 生成、助教与沙箱执行（接入 dispatch_ai_request 统一调度）
# ----------------------------------------------------
# 真 LLM 问答端点白名单（v0.5.8 全量体检 P2-1）：此前按 ask/chat/conversations/
# executions/stream 等关键词子串判定「AI 路径」，Worker 离线且云端配了 LLM 时，
# GET /api/conversations/{id}/messages、开会话等普通 JSON 接口全被劫持为伪造
# SSE 问答流（extract_prompt 兜底甚至把空 body 序列化成 "{}" 喂模型）。
# 白名单只收「确由 LLM 流式生成回答」的端点；其余请求一律走普通反向代理
_LLM_QA_PATH_RE = re.compile(r"^/api/conversations/[^/]+/messages$")
_LLM_QA_SUFFIXES = ("ask", "agent", "photo", "qa", "detail", "diagnose", "tutor", "chat")


@app.api_route(
    "/api/{full_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
)
async def proxy_api_catch_all(request: Request, full_path: str):
    """通用 API 路由穿透转发。

    根据请求性质智能分发：
    1. 真 LLM 问答/生成的 POST 流式请求（P2-1 白名单口径）：
       进入 dispatch_ai_request 统一调度器（按 cloud/local/auto 模式流式直出或隧道转发）；
    2. GET 的 SSE 读流（如章节生成进度）：仅本地隧道透传，离线 503；
    3. 普通非 AI 请求：
       若本地 Worker 在线，通过 tunnel_manager.dispatch_full 反向代理；
       若本地 Worker 离线，返回 503 明确提示。
    """
    path = f"/api/{full_path}"
    accept_header = request.headers.get("accept", "")
    is_stream_expected = "text/event-stream" in accept_header

    body = await _read_limited_body(request, settings.max_proxy_body_bytes)
    query_params = dict(request.query_params)
    headers = dict(request.headers)

    # 0. GET 的 SSE 读流（如 /progress）：仅本地隧道透传——Worker 离线时应 503，
    #    绝不被云端 LLM 伪造流（P2-1）；旧逻辑经 AI 调度透传，这里直连隧道等价
    if request.method == "GET" and is_stream_expected:
        if not tunnel_manager.is_worker_online():
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "本地客户端未连接，无法读取该实时流", "worker_online": False},
            )
        async def _sse_read_gen():
            try:
                async for chunk in tunnel_manager.dispatch_request(
                    method=request.method,
                    path=path,
                    headers=headers,
                    query_params=query_params,
                    body=b"",
                ):
                    yield chunk
            except (WorkerOfflineError, WorkerRequestTimeoutError) as e:
                logger.warning("SSE 读流隧道透传中断: %s", e)
                yield (
                    "data: "
                    + json.dumps({"type": "error", "detail": str(e)}, ensure_ascii=False)
                    + "\n\n"
                ).encode("utf-8")
            except Exception as e:
                logger.error("SSE 读流隧道透传异常: %s", e)
                yield (
                    "data: "
                    + json.dumps({"type": "error", "detail": "实时流传透异常"}, ensure_ascii=False)
                    + "\n\n"
                ).encode("utf-8")

        return StreamingResponse(
            _sse_read_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # 1. 真 LLM 问答/生成的流式请求：统一进入 dispatch_ai_request
    is_llm_qa = request.method == "POST" and (
        is_stream_expected
        or _LLM_QA_PATH_RE.match(path) is not None
        or path.endswith(_LLM_QA_SUFFIXES)
    )
    if is_llm_qa:
        cfg = get_current_llm_config()
        if (cfg.get("ai_mode") or "auto").lower() == "local" and not tunnel_manager.is_worker_online():
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "本地 AI 节点未连接，当前设置为「强制本地模式 (local)」，请启动本地客户端。", "worker_online": False},
            )
        try:
            stream_iter = dispatch_ai_request(
                method=request.method,
                path=path,
                headers=headers,
                query_params=query_params,
                body=body,
            )
            return StreamingResponse(
                stream_iter,
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
        except Exception as e:
            logger.error("AI 调度转发异常: %s", e)
            return JSONResponse(status_code=500, content={"detail": "AI 调度转发异常"})

    # 2. 普通 REST 请求
    if not tunnel_manager.is_worker_online():
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "本地客户端未连接，无法执行此非云端原生操作", "worker_online": False},
        )

    try:
        status_code, resp_headers, resp_body = await tunnel_manager.dispatch_full(
            method=request.method,
            path=path,
            headers=headers,
            query_params=query_params,
            body=body,
        )
        return Response(
            content=resp_body,
            status_code=status_code,
            media_type=resp_headers.get("content-type", "application/json"),
        )
    except WorkerOfflineError:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "本地 AI 节点已断开连接", "worker_online": False},
        )
    except WorkerRequestTimeoutError:
        return JSONResponse(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            content={"detail": "转发本地节点处理超时"},
        )
    except Exception as e:
        logger.error("反向代理通用请求异常: %s", e)
        return JSONResponse(status_code=500, content={"detail": "中转转发请求异常"})


# ----------------------------------------------------
# 5. 公开首页、管理后台静态页与 /app 前端 SPA 托管
# ----------------------------------------------------
_HOME_PAGE_SCRIPT = """(function () {
    var frame = document.querySelector('.lf-stage');
    if (!frame) return;
    var card = frame.firstElementChild;
    var buffer = 84, limit = 8;
    var x = 0, y = 0, tx = 0, ty = 0, id = 0, last = 0;
    var bounds, radius;

    function animate(now) {
        var dt = Math.max(0, Math.min(now - last, 64));
        last = now;
        // 与帧率无关的指数阻尼：离开时回位更慢，靠近时跟随更紧
        var alpha = 1 - Math.exp(-dt / (tx || ty ? 68 : 124));
        x += (tx - x) * alpha;
        y += (ty - y) * alpha;
        var done = Math.hypot(tx - x, ty - y) < 0.003;
        if (done) { x = tx; y = ty; }
        var angle = Math.hypot(x, y);
        card.style.transform = angle
            ? 'perspective(640px) rotate3d(' + x + ',' + y + ',0,' + angle + 'deg)'
            : '';
        id = done ? 0 : requestAnimationFrame(animate);
    }

    function aim(a, b) {
        tx = a; ty = b;
        if (!id && (x !== tx || y !== ty)) {
            last = performance.now();
            id = requestAnimationFrame(animate);
        }
    }

    function measure() {
        bounds = frame.getBoundingClientRect();
        radius = Math.min(parseFloat(getComputedStyle(frame).borderTopLeftRadius), bounds.height / 2);
        aim(0, 0);
    }

    function follow(event) {
        if (event.pointerType && event.pointerType !== 'mouse') return;
        if (event.sourceCapabilities && event.sourceCapabilities.firesTouchEvents) return;
        // 始终以静止外框为基准，沿圆角轮廓计算缓冲带距离；鼠标在卡片哪侧，卡片就朝相反方向倾斜躲开
        var w = bounds.width / 2, h = bounds.height / 2;
        var dx = event.clientX - bounds.left - w;
        var dy = event.clientY - bounds.top - h;
        var d = Math.hypot(
            Math.max(0, Math.abs(dx) - w + radius),
            Math.max(0, Math.abs(dy) - h + radius)
        ) - radius;
        if (d >= buffer) return center();
        var t = Math.max(0, d) / buffer;
        var u = dx / w, v = dy / h;
        var r = Math.hypot(u, v);
        if (!r) return center();
        var angle = limit * Math.sin(Math.min(1, r) * Math.PI / 2);
        var gain = angle * (1 - t * t * (3 - 2 * t)) / r;
        aim(-v * gain, u * gain);
    }

    function center() { aim(0, 0); }

    function reset() {
        cancelAnimationFrame(id);
        id = 0; x = y = tx = ty = 0;
        card.style.transform = '';
    }

    measure();
    window.addEventListener('pointerdown', function (event) {
        if (event.pointerType === 'touch') reset();
    }, { passive: true });
    window.addEventListener('resize', measure);
    var pointers = 'PointerEvent' in window;
    window.addEventListener(pointers ? 'pointermove' : 'mousemove', follow, { passive: true });
    document.documentElement.addEventListener(pointers ? 'pointerleave' : 'mouseleave', center);
    window.addEventListener('pointercancel', center);
    window.addEventListener('blur', center);
    document.addEventListener('visibilitychange', reset);
})();"""


def _render_blank_homepage(nonce: str = "") -> str:
    """对外公开首页：白色背景上的 LearnFlow 悬浮卡片（指针连续跟随、阻尼回弹），底部固定备案号与链接。"""
    site = admin_db.get_site_settings()

    def _filing_link(number: str, url: str) -> str:
        num = (number or "").strip()
        if not num:
            return ""
        safe_num = html.escape(num)
        link = (url or "").strip()
        if link:
            try:
                parsed = urllib.parse.urlsplit(link)
                if parsed.scheme.lower() in ("http", "https") and parsed.netloc and not parsed.username:
                    return (
                        f'<a href="{html.escape(link, quote=True)}" target="_blank" '
                        f'rel="noopener noreferrer">{safe_num}</a>'
                    )
            except Exception:  # noqa: BLE001
                pass
        return f"<span>{safe_num}</span>"

    items = [
        _filing_link(site.get("icp_number", ""), site.get("icp_url", "")),
        _filing_link(site.get("police_number", ""), site.get("police_url", "")),
    ]
    links = [x for x in items if x]
    footer = (
        '<footer class="filing">' + '<span class="sep">·</span>'.join(links) + "</footer>"
        if links
        else ""
    )
    script_tag = f'<script nonce="{nonce}">{_HOME_PAGE_SCRIPT}</script>'
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="robots" content="noindex,nofollow">
    <title>LearnFlow</title>
    <style>
        :root {{ color-scheme: light; }}
        * {{ box-sizing: border-box; }}
        html, body {{ margin: 0; padding: 0; }}
        body {{
            min-height: 100vh;
            min-height: 100dvh;
            display: grid;
            place-items: center;
            padding-bottom: 72px;
            overflow: hidden;
            background: radial-gradient(ellipse 52% 48% at 50% 53%, #f1f7ff, white);
            color: #0f172a;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, "PingFang SC", "Microsoft YaHei", sans-serif;
        }}
        .lf-stage {{
            width: min(480px, 86vw, 135vh);
            aspect-ratio: 1.92;
            position: relative;
            isolation: isolate;
            container-type: inline-size;
            border-radius: clamp(16px, 6vw, 34px);
        }}
        .lf-stage::after {{
            content: "";
            position: absolute;
            inset: 10% 5% 2%;
            background: rgba(37, 78, 140, .12);
            filter: blur(14px);
            pointer-events: none;
            border-radius: inherit;
            z-index: -1;
            box-shadow: 0 12px 24px #20497d17, 0 24px 48px #2854a321,
                        0 42px 85px #568eff24;
        }}
        .lf-stage::before {{
            content: "";
            position: absolute;
            inset: 110% 10% -19%;
            border-radius: 50%;
            background: #21458152;
            filter: blur(17px);
            z-index: -1;
        }}
        .lf-card {{
            margin: 0;
            position: absolute;
            inset: 0;
            display: grid;
            place-items: center;
            border: 1px solid #dfe6ef;
            border-radius: inherit;
            background: linear-gradient(145deg, #fff 12%, #f9fbff 56%, #edf5ff);
            transform-origin: 50% 50%;
            box-shadow: inset 0 2px 2px white, inset 0 -3px 5px #b6cced30;
            font: 800 min(62px, 11vw, 17vh)/1.2 "Segoe UI", system-ui, sans-serif;
            font-size: 13cqw;
            letter-spacing: -.055em;
        }}
        .lf-title {{
            margin: 0;
            padding-inline: .06em;
            background: linear-gradient(105deg, #247bf8 4%, #495ff5 50%, #8044ed 98%);
            background-clip: text;
            -webkit-background-clip: text;
            color: transparent;
            -webkit-text-fill-color: transparent;
        }}
        @media (forced-colors: active) {{
            .lf-title {{ color: CanvasText; -webkit-text-fill-color: CanvasText; }}
        }}
        .filing {{
            position: fixed;
            left: 0;
            right: 0;
            bottom: 0;
            width: 100%;
            padding: 12px 14px calc(12px + env(safe-area-inset-bottom, 0px));
            text-align: center;
            color: #64748b;
            font-size: 12px;
            line-height: 1.8;
            overflow-wrap: anywhere;
            z-index: 3;
        }}
        .filing a {{
            color: #475569;
            text-decoration: none;
            margin: 0 4px;
            display: inline-block;
        }}
        .filing a:hover {{ color: #1d4ed8; text-decoration: underline; }}
        .filing .sep {{ margin: 0 8px; color: #94a3b8; }}
        @media (max-width: 420px) {{
            body {{ padding-bottom: 76px; }}
            .lf-stage {{ width: min(86vw, 135vh); }}
        }}
    </style>
</head>
<body>
<main class="lf-stage"><h1 class="lf-card"><span class="lf-title">LearnFlow</span></h1></main>
{footer}
{script_tag}
</body>
</html>"""


def _homepage_csp(nonce: str) -> str:
    """公开首页内联脚本使用单次 nonce 放行，其余保持默认安全基线。"""
    return (
        "default-src 'self'; "
        f"script-src 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )


def _render_app_unavailable_page() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>LearnFlow</title></head>
<body style="font-family: sans-serif; padding: 32px;">前端页面尚未构建，请重新构建服务端镜像后访问 /app/。</body></html>"""


# issue 26：从构建产物 index.html 推断 Vite base（"/app/" 或 "/"），
# 兼容根路径部署与 /app/ 子路径部署（Docker 以 VITE_BASE=/app/ 构建）。
_SPA_BASE_RE = re.compile(
    r"""(?:src|href)\s*=\s*["']([^"']*?)(?:assets/|manifest\.webmanifest|favicon\.ico|favicon\.svg|icons/)""",
    re.IGNORECASE,
)


def _detect_spa_base(static_root: Path) -> Optional[str]:
    """从构建产物 index.html 推断 Vite 基路径："/"、"/app/" 等；无法判断返回 None。"""
    index_html = static_root / "index.html"
    try:
        head = index_html.read_text(encoding="utf-8", errors="ignore")[:20000]
    except Exception:
        return None
    m = _SPA_BASE_RE.search(head)
    if m:
        prefix = m.group(1) or "/"
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        base = "/" + prefix.strip("/")
        return base if base == "/" else base + "/"
    return None


def _spa_file_response(target: Path, static_root: Path, url_path: str) -> Optional[FileResponse]:
    """在 static_root 内安全定位静态文件并返回响应（越界 403，缺失 None）。"""
    try:
        resolved = target.resolve()
        resolved.relative_to(static_root)
    except ValueError:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not resolved.is_file():
        return None
    media_type, _ = mimetypes.guess_type(str(resolved))
    name = resolved.name.lower()
    headers: dict[str, str] = {}
    if name == "sw.js":
        media_type = "application/javascript"
        headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        headers["Service-Worker-Allowed"] = url_path.rsplit("/", 1)[0] + "/"
    elif name == "manifest.webmanifest":
        media_type = "application/manifest+json"
        headers["Cache-Control"] = "no-cache"
    return FileResponse(resolved, media_type=media_type, headers=headers)


@app.get("/", include_in_schema=False)
async def serve_public_homepage():
    """公开首页：白色背景 LearnFlow 悬浮卡片 + 底部备案号（登录后的 /app 与管理后台不显示备案信息）。

    issue 26：若前端构建基路径为 "/"（根路径部署），根路径直接返回 SPA index；
    只有 /app/ 基路径构建（默认 Docker 部署）时 "/" 才是公开白色备案页。
    """
    try:
        static_root = settings.static_dir.resolve()
        index_html = static_root / "index.html"
        if _detect_spa_base(static_root) == "/" and index_html.is_file():
            return FileResponse(
                index_html, media_type="text/html", headers={"Cache-Control": "no-cache"}
            )
    except HTTPException:
        raise
    except Exception:
        pass
    nonce = secrets.token_urlsafe(16)
    return HTMLResponse(
        content=_render_blank_homepage(nonce),
        headers={
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
            "Content-Security-Policy": _homepage_csp(nonce),
        },
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_empty():
    """issue 26：根路径构建时优先返回静态目录的 favicon.ico，缺失再 204。"""
    try:
        static_root = settings.static_dir.resolve()
        icon = static_root / "favicon.ico"
        if (
            _detect_spa_base(static_root) == "/"
            and icon.is_file()
            and icon.resolve().is_relative_to(static_root)
        ):
            return FileResponse(icon, media_type="image/x-icon")
    except Exception:
        pass
    return Response(status_code=204)


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    return Response(content="User-agent: *\nDisallow: /\n", media_type="text/plain")


@app.get("/admin", include_in_schema=False)
@app.get("/admin/", include_in_schema=False)
@app.get("/admin/{rest:path}", include_in_schema=False)
async def serve_admin_ui(rest: str = ""):
    """管理后台独立静态界面（/admin 与 /admin/assets/*）。"""
    index_html = ADMIN_UI_DIR / "index.html"
    if rest:
        target = (ADMIN_UI_DIR / rest.lstrip("/")).resolve()
        try:
            target.relative_to(ADMIN_UI_DIR)
        except ValueError:
            raise HTTPException(status_code=403, detail="Forbidden")
        if target.is_file():
            media_type, _ = mimetypes.guess_type(str(target))
            return FileResponse(
                target,
                media_type=media_type,
                headers={"Cache-Control": "no-store"},
            )
    if not index_html.is_file():
        raise HTTPException(status_code=404, detail="Admin UI not found")
    return FileResponse(
        index_html, media_type="text/html", headers={"Cache-Control": "no-store"}
    )


@app.get("/app", include_in_schema=False)
@app.get("/app/", include_in_schema=False)
@app.get("/app/{static_file:path}", include_in_schema=False)
async def serve_app_spa(static_file: str = ""):
    """LearnFlow 网页 SPA（挂载在 /app/，由 API key 鉴权进入）。

    issue 26：无论构建基路径是 / 还是 /app/，都以静态目录中 index.html 引用的
    基路径为准；/app/* 始终可访问静态资源与 SPA 回退（/app/ 子路径部署）。
    """
    static_root = settings.static_dir.resolve()
    if static_file:
        target_path = (static_root / static_file).resolve()
        try:
            target_path.relative_to(static_root)
        except ValueError:
            raise HTTPException(status_code=403, detail="Forbidden")
        if target_path.is_file():
            resp = _spa_file_response(target_path, static_root, "/app/" + static_file)
            if resp is not None:
                return resp
        if static_file.startswith(("assets/", "icons/")):
            raise HTTPException(status_code=404, detail="Not Found")

    index_html = static_root / "index.html"
    if index_html.is_file():
        return FileResponse(
            index_html, media_type="text/html", headers={"Cache-Control": "no-cache"}
        )
    return HTMLResponse(content=_render_app_unavailable_page(), status_code=503)


@app.get("/{full_path:path}", include_in_schema=False)
async def serve_root_spa_fallback(full_path: str = ""):
    """根路径构建（VITE_BASE=/）时的静态资源与 SPA 兜底（issue 26）。

    - 构建基路径为 /app/ 时：根路径不提供 SPA，未匹配路由 404（/ 仍是公开空白首页）；
    - 构建基路径为 / 时：静态资源按静态目录返回（越界 403、assets 缺失 404），
      其余前端路由回退 index.html。API 与管理后台路径不走此兜底。
    """
    if full_path == "api" or full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not Found")
    if full_path == "admin" or full_path.startswith("admin/"):
        raise HTTPException(status_code=404, detail="Not Found")
    if full_path.startswith("ws/"):
        raise HTTPException(status_code=404, detail="Not Found")

    static_root = settings.static_dir.resolve()
    if _detect_spa_base(static_root) != "/":
        raise HTTPException(status_code=404, detail="Not Found")

    if full_path:
        candidate = static_root / full_path
        try:
            resp = _spa_file_response(candidate, static_root, "/" + full_path)
        except HTTPException:
            raise
        if resp is not None:
            return resp
        if full_path.startswith(("assets/", "icons/")):
            raise HTTPException(status_code=404, detail="Not Found")
    index_html = static_root / "index.html"
    if index_html.is_file():
        return FileResponse(
            index_html, media_type="text/html", headers={"Cache-Control": "no-cache"}
        )
    raise HTTPException(status_code=404, detail="Not Found")


def run():
    """CLI 启动命令入口。"""
    import uvicorn

    uvicorn.run(
        "server.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
    )


if __name__ == "__main__":
    run()
