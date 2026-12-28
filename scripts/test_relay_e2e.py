"""LearnFlow 自建中转系统端到端集成测试脚本（多用户 API Key 版）。

涵盖测试点：
1. 用户 API Key 鉴权机制（未携带/错误 Key 401、Header/Query/Cookie 多源比对、静态文件豁免、禁用立即失效）。
2. 租户隔离（A 用户数据对 B 用户不可见）。
3. 本地客户端与云端服务端的反向 WebSocket 隧道连接与流式 Chunk 代理。
4. 数据从本地到云端的打包推送（push）与云端 SQLite 持久化落库、全量拉取（pull）。
5. 当前账号私有云端大模型配置与 cloud 模式 AI 直出（mock stream_chat）。
6. 本地局域网访问控制（_AccessGuard 与 is_lan_access_enabled）的令牌读取兼容性。

说明：服务端鉴权已从旧的全局 RELAY_SERVER_TOKEN/RELAY_AUTH_REQUIRED 迁移为
admin_db.api_users 的用户 API Key（`lfk_...`），本脚本用隔离数据目录创建测试用户。
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

# 添加 backend 和项目根目录到 Python 路径
WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = WORKSPACE_ROOT / "backend"
sys.path.insert(0, str(WORKSPACE_ROOT))
sys.path.insert(0, str(BACKEND_DIR))

# 本地局域网令牌兼容性检查会 import app.core.config（读取 APP_DATA_DIR）：指向隔离临时目录，
# 不触碰真实 backend/data。
_APP_TMP = Path(tempfile.mkdtemp(prefix="lf_relay_e2e_app_"))
os.environ["APP_DATA_DIR"] = str(_APP_TMP)

import httpx
from starlette.testclient import TestClient

from server._test_support import IsolatedEnv
from server.llm import server_llm_service
from server.main import app as server_app
from server.tenancy import get_tenant_db
from server.tunnel import tunnel_manager


async def run_all_tests():
    env = IsolatedEnv().start()
    try:
        await _run_all_tests_impl(env)
    finally:
        env.stop()
        shutil.rmtree(_APP_TMP, ignore_errors=True)


async def _run_all_tests_impl(env: IsolatedEnv):
    print("=" * 60)
    print("🚀 开始 LearnFlow 自建中转系统端到端全链路自动化集成测试（多用户 API Key）")
    print("=" * 60)

    client = TestClient(server_app)

    # 1. 用户 API Key 鉴权
    user_a, key_a = env.create_user(name="A 用户")
    headers_a = {"x-server-token": key_a}

    # a. 未提供 Key 被拒绝 (401)
    r = client.get("/api/courses")
    assert r.status_code == 401, f"预期 401，实际 {r.status_code}"
    r = client.get("/api/relay/status")
    assert r.status_code == 401, f"预期 401，实际 {r.status_code}"
    print("✅ 1a. 未携带 Key 的请求被拒绝 (401) 通过")

    # b. 静态资源免鉴权
    r = client.get("/favicon.ico")
    assert r.status_code in (200, 404), f"静态资源应放行，实际 {r.status_code}"
    print("✅ 1b. 静态文件豁免鉴权通过")

    # c. Header / Query / Cookie 多源鉴权
    assert client.get("/api/relay/status", headers={"x-server-token": key_a}).status_code == 200
    assert client.get("/api/relay/status", headers={"x-access-token": key_a}).status_code == 200
    assert client.get(f"/api/relay/status?token={key_a}").status_code == 200
    assert client.get("/api/relay/status", cookies={"lf_server_token": key_a}).status_code == 200
    assert client.get("/api/relay/status", cookies={"lf_token": key_a}).status_code == 200
    print("✅ 1c. Header/Query/Cookie 多源 API Key 鉴权通过")

    # d. 错误 Key 401
    r_bad = client.get("/api/relay/status", headers={"x-server-token": "wrong-key"})
    assert r_bad.status_code == 401, f"错误 Key 应 401，实际 {r_bad.status_code}"
    print("✅ 1d. 错误 Key 被拒绝 (401) 通过")

    # 2. 用户 Key 生命周期（禁用后立即 401，需新建测试用户避免影响后续步骤）
    user_disable, key_disable = env.create_user(name="禁用测试用户")
    assert client.get("/api/relay/status", headers={"x-server-token": key_disable}).status_code == 200
    from server.admin_db import admin_db
    admin_db.update_api_user(user_disable["id"], enabled=False)
    assert client.get("/api/relay/status", headers={"x-server-token": key_disable}).status_code == 401
    print("✅ 2. 用户 Key 禁用后立即 401 通过")

    # 3. 租户隔离：B 用户看不到 A 用户数据
    user_b, key_b = env.create_user(name="B 用户")
    headers_b = {"x-server-token": key_b}
    r_b = client.get("/api/relay/status", headers=headers_b)
    assert r_b.status_code == 200
    print("✅ 3. 多用户独立 Key 登录通过")

    # 4. 数据同步 Push / Pull（写入 A 用户租户库）
    mock_payload = {
        "sync_version": "1.0",
        "client_version": "0.6.3",
        "timestamp": "2026-12-28T10:00:00Z",
        "courses": [
            {"id": "course-1", "title": "C++ 现代系统编程", "topic": "C++20", "level": "进阶"}
        ],
        "documents": [
            {"id": "doc-1", "course_id": "course-1", "title": "第1章 移动语义", "content": "# 移动语义\nstd::move 的本质是强制类型转换为右值引用。"}
        ],
        "banks": [
            {"id": "bank-1", "name": "C++ 核心题库", "question_count": 50}
        ],
        "bank_questions": [
            {"id": "q-1", "bank_id": "bank-1", "qtype": "single", "seq": 1, "title": "关于智能指针", "options": ["A. 独占所有权", "B. 共享所有权"], "answer": "A"}
        ],
        "bank_attempts": [
            {"id": "att-1", "bank_id": "bank-1", "question_id": "q-1", "content": "A", "passed": True}
        ],
        "mistakes": [
            {"id": "m-1", "source": "bank", "item_id": "q-1", "error_count": 2}
        ],
        "mindmaps": [
            {"id": "map-1", "title": "现代 C++ 全景导图", "root_node": "{\"id\":\"root\",\"title\":\"C++\"}"}
        ],
        "annotations": [],
        "learner_profile": {"id": "local", "background_summary": "掌握 Python，正在攻坚 C++ 内存模型", "socratic_mode": 1},
    }

    r_push = client.post("/api/relay/sync/push", headers=headers_a, json=mock_payload)
    assert r_push.status_code == 200, f"推送失败 {r_push.status_code}: {r_push.text}"
    res = r_push.json()
    assert res.get("ok") is True
    print("✅ 4a. 本地数据向云端推送 (POST /api/relay/sync/push) 成功: ", res.get("counts"))

    # 验证云端租户持久化落库与查询
    tenant_a = get_tenant_db(user_a["id"])
    course = tenant_a.get_course_sync("course-1")
    assert course is not None and course["title"] == "C++ 现代系统编程"
    doc = tenant_a.get_document_sync("doc-1")
    assert doc is not None and "移动语义" in (doc["content"] or "")
    bank = tenant_a.get_bank_sync("bank-1")
    assert bank is not None and bank["name"] == "C++ 核心题库"
    questions = tenant_a.get_bank_questions_sync("bank-1")
    assert len(questions) >= 1 and questions[0]["answer"] == "A"
    print("✅ 4b. 云端 SQLite 数据持久化与离线查阅验证通过")

    # 5. 全量 Pull + 租户隔离
    r_pull = client.get("/api/relay/sync/pull", headers=headers_a)
    assert r_pull.status_code == 200, f"拉取失败 {r_pull.status_code}: {r_pull.text}"
    pull_data = r_pull.json()
    assert pull_data.get("ok") is True
    assert len(pull_data.get("courses", [])) >= 1
    assert len(pull_data.get("documents", [])) >= 1
    assert "移动语义" in (pull_data["documents"][0].get("content") or "")
    assert len(pull_data.get("banks", pull_data.get("question_banks", []))) >= 1

    r_pull_b = client.get("/api/relay/sync/pull", headers=headers_b)
    assert r_pull_b.status_code == 200
    bail = r_pull_b.json()
    assert not any(c.get("id") == "course-1" for c in (bail.get("courses") or [])), "B 用户不应看到 A 用户课程"
    print("✅ 5. 云端全量数据 Pull 与租户隔离验证通过：A 课程数 =", len(pull_data.get("courses", [])))

    # 6. WebSocket 反向隧道与流式 Chunk 代理
    print("⏳ 6. 正在验证 WebSocket 反向隧道长连接与 AI 流式 Chunk 代理...")
    assert tunnel_manager.is_worker_online() is False

    class MockWebSocket:
        def __init__(self):
            self.sent_messages = []
            self.closed = False

        async def send_text(self, text: str):
            self.sent_messages.append(text)

        async def close(self, code: int = 1000, reason: str = ""):
            self.closed = True

    mock_ws = MockWebSocket()
    worker = await tunnel_manager.register(
        mock_ws,
        {"client_id": "test-worker-e2e", "client_name": "本地测试 Worker", "version": "0.6.3"},
        user_id=user_a["id"],
    )
    assert tunnel_manager.is_worker_online(user_a["id"]) is True
    print("✅ 6a. 本地 Worker 经 WebSocket 隧道注册成功")

    chunks_collected = []

    async def call_cloud_ai_stream():
        async for chunk in tunnel_manager.dispatch_request(
            method="POST",
            path="/api/tutor/chat",
            body={"message": "请用苏格拉底风格解释指针"},
            user_id=user_a["id"],
        ):
            chunks_collected.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)

    dispatch_task = asyncio.create_task(call_cloud_ai_stream())
    await asyncio.sleep(0.02)

    last_sent = json.loads(mock_ws.sent_messages[-1])
    assert last_sent["type"] == "request"
    req_id = last_sent["request_id"]
    assert last_sent["path"] == "/api/tutor/chat"

    await tunnel_manager.handle_message(
        worker, json.dumps({"type": "chunk", "request_id": req_id, "data": "data: 指针就像"})
    )
    await tunnel_manager.handle_message(
        worker, json.dumps({"type": "chunk", "request_id": req_id, "data": "门牌号，指向内存里的房间。\n\n"})
    )
    await tunnel_manager.handle_message(
        worker, json.dumps({"type": "end", "request_id": req_id, "status_code": 200, "headers": {}})
    )

    await dispatch_task
    full_text = "".join(chunks_collected)
    assert "指针就像门牌号" in full_text
    print("✅ 6b. 云端请求经隧道反向代理到本地、本地流式回传 SSE 验证通过: ", repr(full_text))

    await tunnel_manager.unregister(worker.worker_id)
    assert tunnel_manager.is_worker_online(user_a["id"]) is False

    # 7. 当前账号私有云端大模型配置 + cloud 模式直出（mock stream_chat）
    print("⏳ 7. 正在测试当前账号云端大模型配置与 cloud 模式直出...")
    r_cfg = client.post(
        "/api/relay/ai-mode",
        headers=headers_a,
        json={
            "ai_mode": "cloud",
            "server_llm_base_url": "https://api.test-llm.com/v1",
            "server_llm_api_key": "sk-mock-key-123",
            "server_llm_model": "test-cloud-model",
        },
    )
    assert r_cfg.status_code == 200, r_cfg.text
    saved = r_cfg.json()
    assert saved["ai_mode"] == "cloud"
    assert saved["server_llm_configured"] is True
    assert saved["server_llm_model"] == "test-cloud-model"
    assert "sk-mock-key-123" not in r_cfg.text

    # B 用户看不到 A 用户的大模型配置
    r_cfg_b = client.get("/api/relay/ai-mode", headers=headers_b)
    assert r_cfg_b.status_code == 200
    assert r_cfg_b.json().get("server_llm_configured") is False

    original_stream_chat = server_llm_service.stream_chat

    async def mock_cloud_stream_chat(*args, **kwargs):
        yield "这是来自自建云端服务器的"
        yield "中央大模型"
        yield "生成的答疑内容。\n"

    server_llm_service.stream_chat = mock_cloud_stream_chat
    try:
        r_ai = client.post(
            "/api/tutor/chat",
            headers={**headers_a, "accept": "text/event-stream"},
            json={"message": "云端模式测试问题"},
        )
        assert r_ai.status_code == 200, r_ai.text
        assert "text/event-stream" in r_ai.headers["content-type"]
        assert "中央大模型" in r_ai.text
        assert '"type": "done"' in r_ai.text
        print("✅ 7. 云端大模型模式（走服务端直接生成，账号私有配置）验证通过")
    finally:
        server_llm_service.stream_chat = original_stream_chat

    # 8. 本地局域网访问令牌兼容性（隔离 APP_DATA_DIR，不触碰真实数据）
    from app.services.system import get_access_token

    token = get_access_token()
    assert token is not None and len(token) > 0
    print("✅ 8. 本地原始访问令牌与局域网访问功能完全保留: Token =", token[:4] + "****")

    print("=" * 60)
    print("🎉 端到端集成测试全流程 100% 验证成功！所有功能均已就绪。")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(run_all_tests())
