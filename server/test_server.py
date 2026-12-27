"""针对 server 服务端各模块的完整自动化测试套件。"""
import asyncio
import gc
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

# 确保项目根目录在 sys.path 中
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from starlette.testclient import TestClient

# 1. 测试 DB 模块
def test_database():
    print(">>> 正在测试 server.db 模块...")
    from server.db import RelayDatabase

    test_db_path = Path("server/data/test_run_relay.db").resolve()
    if test_db_path.exists():
        test_db_path.unlink()

    try:
        db = RelayDatabase(db_path=test_db_path)
        db.init_db_sync()

        # 测试批量同步数据
        mock_payload = {
            "courses": [
                {
                    "id": "c1",
                    "title": "测试 Python 进阶课程",
                    "topic": "Python 高级语法",
                    "level": "中级",
                    "outline": [{"index": 1, "title": "异步编程与协程"}],
                    "status": "ready",
                }
            ],
            "documents": [
                {
                    "id": "d1",
                    "course_id": "c1",
                    "chapter_index": 1,
                    "title": "第一章：asyncio 原理",
                    "version": 1,
                    "content": "# 协程原理\n\n通过事件循环调度...",
                    "summary": "asyncio 核心事件循环",
                }
            ],
            "banks": [
                {
                    "id": "b1",
                    "name": "Python 基础知识试卷",
                    "question_count": 1,
                }
            ],
            "bank_questions": [
                {
                    "id": "q1",
                    "bank_id": "b1",
                    "seq": 1,
                    "qtype": "single",
                    "title": "Python 中哪个关键字用于定义协程函数？",
                    "options": ["A. async def", "B. def", "C. coroutine", "D. thread"],
                    "answer": "A",
                    "analysis": "async def 用于声明协程函数",
                }
            ],
            "mistakes": [
                {
                    "id": "m1",
                    "bank_id": "b1",
                    "question_id": "q1",
                    "wrong_count": 2,
                }
            ],
            "mindmaps": [
                {
                    "id": "mm1",
                    "title": "Python 知识大纲",
                    "topic": "Python",
                    "nodes": [{"id": "n1", "text": "基础语法"}],
                }
            ],
            "learner_profile": {
                "preferred_style": "实战驱动",
            },
        }

        res = db.save_sync_payload_sync(mock_payload)
        assert res["ok"] is True
        assert res["counts"]["courses"] == 1
        assert res["counts"]["documents"] == 1
        assert res["counts"]["banks"] == 1
        assert res["counts"]["bank_questions"] == 1
        assert res["counts"]["mistakes"] == 1
        assert res["counts"]["mindmaps"] == 1

        # 测试业务查询
        courses = db.list_courses_sync()
        assert len(courses) == 1
        assert courses[0]["id"] == "c1"

        course_detail = db.get_course_sync("c1")
        assert course_detail is not None
        assert len(course_detail["documents"]) == 1

        doc = db.get_document_sync("d1")
        assert doc is not None
        assert "协程原理" in doc["content"]

        banks = db.list_banks_sync()
        assert len(banks) == 1
        questions = db.get_bank_questions_sync("b1")
        assert len(questions) == 1
        assert questions[0]["answer"] == "A"

        wrongs = db.get_bank_wrong_questions_sync("b1")
        assert len(wrongs) == 1
        assert wrongs[0]["wrong_count"] == 2

        mindmaps = db.list_mindmaps_sync()
        assert len(mindmaps) == 1
        mm = db.get_mindmap_sync("mm1")
        assert mm is not None
        assert len(mm["nodes"]) == 1

        stats = db.get_db_stats_sync()
        assert stats["courses"] == 1
        assert stats["documents"] == 1

        pull_data = db.get_sync_payload_sync()
        assert len(pull_data["courses"]) == 1
        assert pull_data["learner_profile"]["preferred_style"] == "实战驱动"
    finally:
        for p in (test_db_path, Path(str(test_db_path) + "-wal"), Path(str(test_db_path) + "-shm")):
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass

    print("✅ server.db 模块测试全部通过！")


# 2. 测试 Auth 与 HTTP API 模块（新：公开首页 + 用户 API key 鉴权）
def test_auth_and_api():
    print(">>> 正在测试 server.auth 与 API 路由模块...")
    from server.auth import auth_rate_limiter
    from server.main import app
    from server._test_support import IsolatedEnv
    from starlette.testclient import TestClient

    env = IsolatedEnv().start()
    try:
        # 隔离前端静态目录：默认 backend/app/static 可能是根路径构建（issue 26 下 / 会返回 SPA），
        # 本测试固定校验 /app 基构建（或未构建）时 / 为空白备案页、/app/ 未鉴权 401。
        from server.config import settings

        settings.static_dir = env.tmp_dir / "static"
        client = TestClient(app)

        # 公开探针与公开首页（白色背景 LearnFlow 悬浮卡片）
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

        r_home = client.get("/", headers={"accept": "text/html"})
        assert r_home.status_code == 200
        assert "LearnFlow" in r_home.text
        assert "<title>LearnFlow</title>" in r_home.text
        assert "#15171c" not in r_home.text.lower()
        assert "color-scheme: light" in r_home.text
        assert 'class="lf-card"' in r_home.text
        assert "rotate3d(" in r_home.text and "Math.exp(" in r_home.text
        assert "requestAnimationFrame" in r_home.text
        assert "event.pointerType && event.pointerType !== 'mouse'" in r_home.text
        assert "'PointerEvent' in window" in r_home.text and "mousemove" in r_home.text
        assert "nonce-" in r_home.headers.get("content-security-policy", "")

        # 未携带 key 访问受保护 API -> 401 JSON
        r = client.get("/api/relay/status")
        assert r.status_code == 401

        # 未携带 key 访问 /app 网页 -> 401 并包含友好密钥录入页
        r = client.get("/app/", headers={"accept": "text/html"})
        assert r.status_code == 401
        assert "中转服务访问验证" in r.text
        assert "token-input" in r.text

        # 创建独立测试环境与用户 key
        user, key = env.create_user(name="鉴权测试用户")
        headers = {"x-server-token": key}

        r = client.get("/api/relay/status", headers=headers)
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "running"
        assert data["auth"]["enabled"] is True

        # 兼容 x-access-token / query / Cookie
        assert client.get("/api/relay/status", headers={"x-access-token": key}).status_code == 200
        assert client.get(f"/api/relay/status?token={key}").status_code == 200
        assert client.get("/api/relay/status", cookies={"lf_server_token": key}).status_code == 200
        assert client.get("/api/relay/status", cookies={"lf_token": key}).status_code == 200

        # 错误 key -> 401
        assert client.get("/api/relay/status", headers={"x-server-token": "wrong-key"}).status_code == 401

        # 普通用户 key 不能访问管理端 API
        assert client.get("/api/admin/users", headers=headers).status_code == 401

        # 最后使用时间被刷新
        from server.admin_db import admin_db
        listed = admin_db.get_api_user_by_id(user["id"])
        assert listed is not None and listed["last_used_at"]

        # 禁用后立即 401
        admin_db.update_api_user(user["id"], enabled=False)
        assert client.get("/api/relay/status", headers=headers).status_code == 401
    finally:
        env.stop()

    print("✅ server.auth 与 API 鉴权测试全部通过！")


# 3. 测试 WebSocket 反向隧道与流式转发
def test_tunnel():
    print(">>> 正在测试 server.tunnel 反向隧道与流式调度...")
    from server.tunnel import (
        WorkerOfflineError,
        WorkerRequestTimeoutError,
        tunnel_manager,
    )

    class MockWebSocket:
        def __init__(self):
            self.sent_messages = []
            self.closed = False
            self.close_code = None

        async def send_text(self, text: str):
            self.sent_messages.append(text)

        async def close(self, code: int = 1000, reason: str = ""):
            self.closed = True
            self.close_code = code

    async def async_tunnel_tests():
        # 1. 测试 Worker 离线状态感知
        assert tunnel_manager.is_worker_online() is False

        # 离线时调用 dispatch_request 应抛出 WorkerOfflineError
        try:
            async for _ in tunnel_manager.dispatch_request("POST", "/api/test"):
                pass
            assert False, "离线时应抛出 WorkerOfflineError"
        except WorkerOfflineError:
            pass

        # 2. 模拟本地 Worker 注册
        mock_ws = MockWebSocket()
        worker = await tunnel_manager.register(
            mock_ws,
            {"client_id": "local-node-1", "client_name": "本地测试 Worker", "version": "1.0.0"},
        )
        assert tunnel_manager.is_worker_online() is True
        active_w = tunnel_manager.get_active_worker()
        assert active_w is not None
        assert active_w.worker_id == worker.worker_id

        # 3. 心跳检测测试
        await tunnel_manager.handle_message(worker, json.dumps({"type": "ping"}))
        assert len(mock_ws.sent_messages) > 0
        pong_frame = json.loads(mock_ws.sent_messages[-1])
        assert pong_frame["type"] == "pong"

        # 4. 请求派发与流式 Chunk 回传测试
        chunks_collected = []

        async def do_client_dispatch():
            async for chunk in tunnel_manager.dispatch_request(
                method="POST",
                path="/api/tutor/chat",
                headers={"content-type": "application/json"},
                query_params={"mode": "socratic"},
                body={"message": "请解释什么是递归"},
                timeout=5.0,
            ):
                chunks_collected.append(chunk.decode("utf-8"))

        dispatch_task = asyncio.create_task(do_client_dispatch())
        await asyncio.sleep(0.02)

        # 检验下发给 Worker 的 RPC 帧
        last_sent = json.loads(mock_ws.sent_messages[-1])
        assert last_sent["type"] == "request"
        assert last_sent["path"] == "/api/tutor/chat"
        assert last_sent["method"] == "POST"
        assert last_sent["query_params"]["mode"] == "socratic"
        req_id = last_sent["request_id"]

        # Worker 模拟回写流式 Chunk 和 End 帧
        await tunnel_manager.handle_message(
            worker,
            json.dumps({"type": "chunk", "request_id": req_id, "data": "data: 递归是指"}),
        )
        await tunnel_manager.handle_message(
            worker,
            json.dumps({"type": "chunk", "request_id": req_id, "data": "函数调用自身的过程。\n\n"}),
        )
        await tunnel_manager.handle_message(
            worker,
            json.dumps({"type": "end", "request_id": req_id, "status_code": 200}),
        )

        await dispatch_task
        full_res = "".join(chunks_collected)
        assert "递归是指函数调用自身的过程" in full_res

        # 5. Worker 注销测试
        await tunnel_manager.unregister(worker.worker_id)
        assert tunnel_manager.is_worker_online() is False

    asyncio.run(async_tunnel_tests())
    print("✅ server.tunnel 反向隧道与流式转发测试全部通过！")


# 3.5 隧道状态码透传与 forwarded 头剥离回归（修复纯 Web 经云端转发必崩问题）
def test_tunnel_status_and_forwarded_headers():
    print(">>> 正在测试 dispatch_full 状态码透传与 forwarded 头剥离...")
    from server.tunnel import tunnel_manager

    class MockWebSocket:
        def __init__(self):
            self.sent_messages = []
            self.closed = False
            self.close_code = None

        async def send_text(self, text: str):
            self.sent_messages.append(text)

        async def close(self, code: int = 1000, reason: str = ""):
            self.closed = True
            self.close_code = code

    async def async_status_tests():
        mock_ws = MockWebSocket()
        worker = await tunnel_manager.register(mock_ws, {"client_id": "local-node-2"})

        # A. dispatch_request 必须剥离 forwarded 头族（VPS 前置注入的 XFF 透传会让
        #    本地 _AccessGuard 把回环 worker 误判为局域网设备而 403）
        chunks: list[bytes] = []

        async def do_dispatch():
            async for chunk in tunnel_manager.dispatch_request(
                method="GET",
                path="/api/study/today",
                headers={
                    "x-forwarded-for": "203.0.113.9",
                    "x-real-ip": "203.0.113.9",
                    "forwarded": "for=203.0.113.9",
                    "x-access-token": "business-token",
                    "content-type": "application/json",
                },
                timeout=5.0,
            ):
                chunks.append(chunk)

        task = asyncio.create_task(do_dispatch())
        await asyncio.sleep(0.02)
        frame = json.loads(mock_ws.sent_messages[-1])
        assert frame["type"] == "request"
        hdrs = {k.lower(): v for k, v in frame["headers"].items()}
        assert "x-forwarded-for" not in hdrs, f"XFF 泄漏: {hdrs}"
        assert "x-real-ip" not in hdrs
        assert "forwarded" not in hdrs
        assert hdrs.get("x-access-token") == "business-token"  # 业务头保留
        req_id = frame["request_id"]
        # 本地 403 错误体回传
        await tunnel_manager.handle_message(
            worker,
            json.dumps({"type": "chunk", "request_id": req_id, "data": json.dumps({"detail": "局域网访问已在设置中关闭"}, ensure_ascii=False)}),
        )
        await tunnel_manager.handle_message(
            worker,
            json.dumps({"type": "end", "request_id": req_id, "status_code": 403, "headers": {"content-type": "application/json"}}),
        )
        await task
        assert "局域网访问" in b"".join(chunks).decode("utf-8", errors="replace")

        # B. dispatch_full 必须还原本地真实状态码（此前硬编码 200，403 错误体被 200 包裹）
        async def do_full():
            return await tunnel_manager.dispatch_full(
                method="GET",
                path="/api/dashboard/summary",
                headers={"x-forwarded-for": "198.51.100.7"},
                timeout=5.0,
            )

        task2 = asyncio.create_task(do_full())
        await asyncio.sleep(0.02)
        frame2 = json.loads(mock_ws.sent_messages[-1])
        hdrs2 = {k.lower(): v for k, v in frame2["headers"].items()}
        assert "x-forwarded-for" not in hdrs2, f"XFF 泄漏: {hdrs2}"
        rid = frame2["request_id"]
        await tunnel_manager.handle_message(
            worker,
            json.dumps({"type": "chunk", "request_id": rid, "data": "部分数据"}),
        )
        await tunnel_manager.handle_message(
            worker,
            json.dumps({
                "type": "end",
                "request_id": rid,
                "status_code": 403,
                "headers": {"content-type": "application/json", "transfer-encoding": "chunked"},
            }),
        )
        status, resp_headers, body = await task2
        assert status == 403, f"应透传本地 403，实际 {status}"
        assert body.decode("utf-8") == "部分数据"
        assert "transfer-encoding" not in {k.lower() for k in resp_headers}
        assert resp_headers.get("content-type") == "application/json"

        await tunnel_manager.unregister(worker.worker_id)
        assert tunnel_manager.is_worker_online() is False

    asyncio.run(async_status_tests())
    print("✅ 隧道状态码透传与 forwarded 头剥离测试全部通过！")


# 3.6 云端直答题库 stats 聚合回归（此前缺 stats 致题库页 reading 'question_count' 崩溃）
def test_database_banks_stats():
    print(">>> 正在测试云端题库 stats 聚合...")
    import sqlite3

    from server.db import RelayDatabase

    tmp_dir = tempfile.mkdtemp(prefix="lf-stats-test-", dir=Path(__file__).resolve().parent / "data")
    db = RelayDatabase(db_path=Path(tmp_dir) / "relay.db")
    db.init_db_sync()
    try:
        with sqlite3.connect(str(db.db_path)) as conn:
            conn.execute(
                "INSERT INTO question_banks (id, name, question_count) VALUES ('b1', '测试库', 4)"
            )
            # 4 题：q1 单选（最新一次对但存疑→计错题池）、q2 单选（最新一次错）、
            # q3 判断（未作答）、q4 单选（与 q2 指纹相同，验证 new_count 去重口径）
            conn.executemany(
                "INSERT INTO bank_questions (id, bank_id, seq, qtype, title, options, answer) VALUES (?,?,?,?,?,?,?)",
                [
                    ("q1", "b1", 1, "single", "1+1=?", '["1","2","3","4"]', "2"),
                    ("q2", "b1", 2, "single", "2+2=?", '["3","4","5","6"]', "4"),
                    ("q3", "b1", 3, "judge", "对吗", "[]", "对"),
                    ("q4", "b1", 4, "single", " 2+2=? ", '["3"," 4 ","5","6"]', " 4 "),
                ],
            )
            conn.executemany(
                "INSERT INTO bank_attempts (id, bank_id, question_id, is_correct, is_doubtful, created_at) VALUES (?,?,?,?,?,?)",
                [
                    ("a1", "b1", "q1", 0, 0, "2026-01-01T00:00:00"),
                    ("a2", "b1", "q1", 1, 0, "2026-01-02T00:00:00"),
                    ("a3", "b1", "q2", 0, 0, "2026-01-03T00:00:00"),
                    ("a4", "b1", "q1", 1, 1, "2026-01-04T00:00:00"),
                ],
            )

        banks = db.list_banks_sync()
        assert len(banks) == 1
        stats = banks[0]["stats"]
        assert stats["question_count"] == 4
        assert stats["answered"] == 2  # 仅 q1/q2 有作答
        assert stats["wrong_count"] == 2  # q1 存疑 + q2 错
        assert stats["correct"] == 0  # 最近一次无"对且不存疑"
        assert stats["attempts"] == 4
        assert stats["accuracy"] == 50.0  # 全量 4 次作答 2 次正确
        assert stats["new_count"] == 1  # 仅 q3（q4 与 q2 指纹同道且已答）
        assert stats["by_type"]["single"] == {"total": 3, "wrong": 2}
        assert stats["by_type"]["judge"] == {"total": 1, "wrong": 0}

        detail = db.get_bank_sync("b1")
        assert detail is not None
        assert detail["stats"]["question_count"] == 4
        assert detail["stats"]["new_count"] == 1
    finally:
        del db
        gc.collect()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print("✅ 云端题库 stats 聚合测试全部通过！")


# 4. 测试云端大模型模式与完整数据拉取 (task-4)
def test_cloud_ai_and_sync():
    print(">>> 正在测试云端 AI 模式调度与全量数据 Pull...")
    from server.db import relay_db
    from server.llm import server_llm_service
    from server.main import app
    from server._test_support import IsolatedEnv
    from starlette.testclient import TestClient

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        relay_db.init_db_sync()  # 兼容兜底库初始化（HTTP 请求使用租户库）
        user, key = env.create_user(name="云端测试用户")
        headers = {"x-server-token": key}

        # 1. 当前账号 AI 模式查询与私有配置保存
        r = client.get("/api/relay/ai-mode", headers=headers)
        assert r.status_code == 200
        initial = r.json()
        assert "ai_mode" in initial
        assert initial["server_llm_configured"] is False
        assert initial["ai_usage"]["today"]["calls"] == 0

        r = client.post(
            "/api/relay/ai-mode",
            headers=headers,
            json={
                "ai_mode": "cloud",
                "server_llm_model": "test-cloud-model",
                "server_llm_api_key": "sk-mock-key-123",
                "server_llm_base_url": "https://api.test-llm.com/v1",
            },
        )
        assert r.status_code == 200, r.text
        saved = r.json()
        assert saved["ai_mode"] == "cloud"
        assert saved["server_llm_configured"] is True
        assert saved["server_llm_model"] == "test-cloud-model"
        assert saved["server_llm_api_key_masked"] != "sk-mock-key-123"
        assert "sk-mock-key-123" not in r.text

        # 另一用户看不到该 LLM 配置
        _, key2 = env.create_user(name="另一用户")
        r_other = client.get("/api/relay/ai-mode", headers={"x-server-token": key2})
        assert r_other.status_code == 200
        assert r_other.json()["server_llm_configured"] is False
        assert r_other.json()["server_llm_api_key_masked"] == ""

        # 2. Mock 云端大模型流式生成
        original_stream_chat = server_llm_service.stream_chat

        async def mock_stream_chat(messages, system_prompt="", model=None, temperature=0.7, scene=""):
            yield "云端导师："
            yield "这是服务端直出的流式回答。"

        server_llm_service.stream_chat = mock_stream_chat

        try:
            # 发起 AI 助教请求（云端直出）
            r_ai = client.post(
                "/api/tutor/chat",
                json={"message": "云端模式测试问题"},
                headers={**headers, "accept": "text/event-stream"},
            )
            assert r_ai.status_code == 200
            assert "text/event-stream" in r_ai.headers["content-type"]
            body_text = r_ai.text
            assert '{"type": "delta", "text": "云端导师："}' in body_text
            assert '{"type": "delta", "text": "这是服务端直出的流式回答。"}' in body_text
            assert '{"type": "done"}' in body_text

            # 3. 测试数据全量 Pull 端点（租户隔离）
            push_res = client.post(
                "/api/relay/sync/push",
                headers=headers,
                json={
                    "courses": [{"id": "course-pull-1", "title": "云端 Pull 测试课程"}],
                    "documents": [{"id": "doc-pull-1", "course_id": "course-pull-1", "chapter_index": 1, "title": "第一节", "content": "# 讲义正文"}],
                    "banks": [{"id": "bank-pull-1", "name": "云端题库"}],
                    "bank_questions": [{"id": "bq-pull-1", "bank_id": "bank-pull-1", "title": "题目1", "answer": "B"}],
                    "bank_attempts": [{"id": "att-1", "bank_id": "bank-pull-1", "question_id": "bq-pull-1", "user_answer": "B", "is_correct": 1}],
                    "mistakes": [{"id": "mistake-pull-1", "bank_id": "bank-pull-1", "question_id": "bq-pull-1", "wrong_count": 1}],
                    "mindmaps": [{"id": "mm-pull-1", "title": "导图1"}],
                    "learner_profile": {"level": "advanced"},
                },
            )
            assert push_res.status_code == 200, push_res.text
            assert push_res.json()["ok"] is True

            pull_res = client.get("/api/relay/sync/pull", headers=headers)
            assert pull_res.status_code == 200
            pull_data = pull_res.json()
            assert pull_data["ok"] is True
            assert any(c["id"] == "course-pull-1" for c in pull_data["courses"])
            assert any(d["id"] == "doc-pull-1" and d["content"] == "# 讲义正文" for d in pull_data["documents"])
            assert any(b["id"] == "bank-pull-1" for b in pull_data["banks"])
            assert any(q["id"] == "bq-pull-1" for q in pull_data["bank_questions"])
            assert any(a["id"] == "att-1" for a in pull_data["bank_attempts"])
            assert any(m["id"] == "mistake-pull-1" for m in pull_data["mistakes"])
            assert any(mm["id"] == "mm-pull-1" for mm in pull_data["mindmaps"])
            assert pull_data["learner_profile"]["level"] == "advanced"

            # 另一用户拉取不到上述数据
            pull_other = client.get("/api/relay/sync/pull", headers={"x-server-token": key2})
            assert pull_other.status_code == 200
            assert not any(c["id"] == "course-pull-1" for c in pull_other.json()["courses"])

            # 4. 测试 /api/study/profile 离线读取与修改
            r_prof = client.get("/api/study/profile", headers=headers)
            assert r_prof.status_code == 200
            prof_data = r_prof.json()
            assert prof_data["id"] == "local"
            assert "background_summary" in prof_data

            r_update_prof = client.put(
                "/api/study/profile",
                headers={**headers, "content-type": "application/json"},
                json={"background_summary": "测试云端画像修改", "socratic_mode": False},
            )
            assert r_update_prof.status_code == 200, r_update_prof.text
            assert r_update_prof.json()["background_summary"] == "测试云端画像修改"
            assert r_update_prof.json()["socratic_mode"] is False

            r_today = client.get("/api/study/today", headers=headers)
            assert r_today.status_code == 200
            today_data = r_today.json()
            assert "active_misconceptions" in today_data
        finally:
            server_llm_service.stream_chat = original_stream_chat
    finally:
        env.stop()

    print("✅ 云端 AI 模式与全量数据 Pull 测试全部通过！")


# 5. 测试系统版本检测与在线更新接口（公开版本检查 + 管理会话保护更新）
def test_system_version_and_update():
    print(">>> 正在测试 server.api_system 模块...")
    from server.main import app
    from server._test_support import IsolatedEnv
    from starlette.testclient import TestClient

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        user, key = env.create_user(name="系统测试用户")
        headers = {"x-server-token": key}

        # 1. 版本查询公开可访问
        r = client.get("/api/relay/system/version")
        assert r.status_code == 200
        data = r.json()
        assert "current_version" in data
        assert "latest_version" in data
        assert "in_container" in data
        assert "can_auto_update" in data
        assert "update_driver" in data

        # 2. 普通用户 key 不能触发服务端在线更新（需管理员会话）
        r_unauth = client.post("/api/admin/system/update")
        assert r_unauth.status_code == 401
        r_key = client.post("/api/admin/system/update", headers=headers)
        assert r_key.status_code == 401
        r_legacy = client.post("/api/relay/system/update", headers=headers)
        assert r_legacy.status_code in (401, 403)

        # 3. 当前账号大模型连通性测试（未鉴权 401，带 key 有效）
        r_need_auth = client.post("/api/relay/ai-mode/test", json={})
        assert r_need_auth.status_code == 401
        r_test = client.post(
            "/api/relay/ai-mode/test",
            headers=headers,
            json={
                "server_llm_base_url": "http://invalid-test-url.local",
                "server_llm_api_key": "sk-test",
                "server_llm_model": "test-model",
            },
        )
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is False  # invalid url 应优雅返回 ok: False 而不是 500
    finally:
        env.stop()

    print("✅ server.api_system 系统版本与在线更新测试全部通过！")


# 8. 测试服务端独立模式题库刷题完整链路 (draw_round, submit_attempt, wrong, stats, etc.)
def test_standalone_bank_drilling():
    print(">>> 正在测试服务端独立运行时的题库刷题链路 (无本地 Worker)...")
    from server.main import app
    from server._test_support import IsolatedEnv
    from starlette.testclient import TestClient

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        user, key = env.create_user(name="刷题测试用户")
        headers = {"x-server-token": key}

        mock_bank_payload = {
            "banks": [
                {
                    "id": "drill_b1",
                    "name": "离线刷题测试题库",
                    "question_count": 3,
                }
            ],
            "bank_questions": [
                {
                    "id": "dq1",
                    "bank_id": "drill_b1",
                    "seq": 1,
                    "qtype": "single",
                    "title": "单选题：1+1 等于几？",
                    "options": ["A. 1", "B. 2", "C. 3", "D. 4"],
                    "answer": "B",
                    "analysis": "1+1=2 是基础算术",
                },
                {
                    "id": "dq2",
                    "bank_id": "drill_b1",
                    "seq": 2,
                    "qtype": "multi",
                    "title": "多选题：哪些是偶数？",
                    "options": ["A. 2", "B. 3", "C. 4", "D. 5"],
                    "answer": "A,C",
                    "analysis": "2 和 4 是偶数",
                },
                {
                    "id": "dq3",
                    "bank_id": "drill_b1",
                    "seq": 3,
                    "qtype": "judge",
                    "title": "判断题：地球是平的。",
                    "options": [],
                    "answer": "B",
                    "analysis": "地球是近似球体",
                },
            ],
        }
        r_seed = client.post("/api/relay/sync/push", json=mock_bank_payload, headers=headers)
        assert r_seed.status_code == 200, r_seed.text

        # 1. 查询题库统计 (GET /api/banks/{id}/stats)
        r_stats = client.get("/api/banks/drill_b1/stats", headers=headers)
        assert r_stats.status_code == 200, r_stats.text
        s_data = r_stats.json()
        assert s_data["question_count"] == 3
        assert s_data["answered"] == 0
        assert s_data["wrong_count"] == 0

        # 2. 抽题组轮 (POST /api/banks/{id}/round)
        r_round = client.post("/api/banks/drill_b1/round", json={"mode": "all", "size": 10}, headers=headers)
        assert r_round.status_code == 200, r_round.text
        rnd = r_round.json()
        assert rnd["bank_id"] == "drill_b1"
        assert len(rnd["questions"]) == 3
        # 确保题干中未泄露 answer 与 explanation
        for q in rnd["questions"]:
            assert "answer" not in q
            assert "explanation" not in q

        # 3. 提交单选题正确作答 (POST /api/banks/attempts)
        r_att1 = client.post(
            "/api/banks/attempts",
            headers=headers,
            json={"question_id": "dq1", "content": ["B"], "is_doubtful": False},
        )
        assert r_att1.status_code == 200, r_att1.text
        res1 = r_att1.json()
        assert res1["passed"] is True
        assert res1["correct_answer"] == "B"

        # 4. 提交多选题错误作答 (少选)
        r_att2 = client.post(
            "/api/banks/attempts",
            headers=headers,
            json={"question_id": "dq2", "content": ["A"], "is_doubtful": False},
        )
        assert r_att2.status_code == 200, r_att2.text
        res2 = r_att2.json()
        assert res2["passed"] is False
        assert "A、C" in res2["correct_answer"]

        # 5. 校验做题后统计数据实时刷新
        r_stats2 = client.get("/api/banks/drill_b1/stats", headers=headers)
        s2 = r_stats2.json()
        assert s2["answered"] == 2
        assert s2["wrong_count"] == 1
        assert s2["correct"] == 1

        # 6. 错题模式抽轮 (mode="wrong")
        r_wrong_rnd = client.post("/api/banks/drill_b1/round", json={"mode": "wrong", "size": 10}, headers=headers)
        assert r_wrong_rnd.status_code == 200, r_wrong_rnd.text
        w_rnd = r_wrong_rnd.json()
        assert len(w_rnd["questions"]) == 1
        assert w_rnd["questions"][0]["id"] == "dq2"

        # 7. 做新题模式抽轮 (mode="new")
        r_new_rnd = client.post("/api/banks/drill_b1/round", json={"mode": "new", "size": 10}, headers=headers)
        assert r_new_rnd.status_code == 200, r_new_rnd.text
        n_rnd = r_new_rnd.json()
        assert len(n_rnd["questions"]) == 1
        assert n_rnd["questions"][0]["id"] == "dq3"

        # 8. 查询错题池 (GET /api/banks/{id}/wrong)
        r_wb = client.get("/api/banks/drill_b1/wrong", headers=headers)
        assert r_wb.status_code == 200
        wb_list = r_wb.json()
        assert len(wb_list) == 1
        assert wb_list[0]["id"] == "dq2"
        assert wb_list[0]["answer"] == "A,C"
        assert wb_list[0]["explanation"] == "2 和 4 是偶数"

        # 9. 题目纠错 (PATCH /api/banks/questions/{id})
        r_patch = client.patch(
            "/api/banks/questions/dq2",
            headers=headers,
            json={"answer": "A", "explanation": "修正为只有2是偶数"},
        )
        assert r_patch.status_code == 200, r_patch.text
        patch_res = r_patch.json()
        assert patch_res["question"]["answer"] == "A"
        # 验证纠错后对历史作答自动重判并出池
        assert patch_res["recalibrated_result"]["passed"] is True

        # 再次查看错题池：重判改对后错题池应已出池变为空
        r_wb2 = client.get("/api/banks/drill_b1/wrong", headers=headers)
        assert len(r_wb2.json()) == 0

        # 10. 默认提示词与学习打点
        r_dp = client.get("/api/banks/default-prompt", headers=headers)
        assert r_dp.status_code == 200
        assert "核心考点" in r_dp.json()["default_prompt"]

    # 10. 纯 Web（VPS 无本地 Worker）：章节刷题接口
        # 10.1 章节选项（静态路由须先于 /api/banks/{bank_id}；空列表=云端无章节时回退本地 worker/空）
        r_ch = client.get("/api/banks/chapter-options", headers=headers)
        assert r_ch.status_code == 200, r_ch.text
        ch_data = r_ch.json()
        assert isinstance(ch_data, list), ch_data

        # 10.2 云端题库带挂靠章节：列表/筛选/详情展示 chapter_label；主观题自评不落库→自评落库
        r_seed2 = client.post(
            "/api/relay/sync/push",
            headers=headers,
            json={
                "courses": [{"id": "ch_course", "title": "章节课程", "status": "ready"}],
                "documents": [
                    {"id": "ch_doc", "course_id": "ch_course", "chapter_index": 8, "title": "第八章 多态"}
                ],
                "banks": [
                    {
                        "id": "ch_bank",
                        "name": "第八章章节作业",
                        "question_count": 1,
                        "document_id": "ch_doc",
                    }
                ],
                "bank_questions": [
                    {
                        "id": "ch_q1",
                        "bank_id": "ch_bank",
                        "seq": 1,
                        "qtype": "essay",
                        "title": "解释封装",
                        "options": [],
                        "answer": "封装是隐藏内部细节并仅暴露有限接口。",
                        "analysis": "",
                    }
                ],
            },
        )
        assert r_seed2.status_code == 200, r_seed2.text
        r_ch2 = client.get("/api/banks/chapter-options", headers=headers)
        assert any(
            o["document_id"] == "ch_doc" and o["course_id"] == "ch_course" and o["chapter_index"] == 8
            for o in r_ch2.json()
        ), r_ch2.text
        r_bl = client.get("/api/banks?document_id=ch_doc", headers=headers)
        assert r_bl.status_code == 200
        bl = r_bl.json()
        assert len(bl) == 1 and bl[0]["id"] == "ch_bank"
        assert bl[0]["document_id"] == "ch_doc" and bl[0]["chapter_label"].startswith("第 8 章"), bl
        assert bl[0]["course_title"] == "章节课程"
        r_all = client.get("/api/banks", headers=headers).json()
        assert any(b["id"] == "ch_bank" and b.get("chapter_label") for b in r_all)
        r_det = client.get("/api/banks/ch_bank", headers=headers)
        assert r_det.status_code == 200 and r_det.json().get("chapter_label", "").startswith("第 8 章")

        r_er = client.post("/api/banks/ch_bank/round", json={"mode": "essay", "size": 5}, headers=headers)
        assert r_er.status_code == 200, r_er.text
        eqs = r_er.json()["questions"]
        assert len(eqs) == 1 and eqs[0]["qtype"] == "essay" and "answer" not in eqs[0]
        r_pend = client.post(
            "/api/banks/attempts",
            headers=headers,
            json={"question_id": "ch_q1", "content": ["我的作答"]},
        )
        assert r_pend.status_code == 200, r_pend.text
        assert r_pend.json().get("grade_pending") is True
        assert "封装" in r_pend.json()["correct_answer"]
        r_st = client.get("/api/banks/ch_bank/stats", headers=headers).json()
        assert r_st["answered"] == 0, r_st
        r_fail = client.post(
            "/api/banks/attempts",
            headers=headers,
            json={"question_id": "ch_q1", "content": ["我的作答"], "self_passed": False},
        )
        assert r_fail.status_code == 200 and r_fail.json()["passed"] is False
        r_wb = client.get("/api/banks/ch_bank/wrong", headers=headers).json()
        assert len(r_wb) == 1 and r_wb[0]["id"] == "ch_q1"
        r_ok = client.post(
            "/api/banks/attempts",
            headers=headers,
            json={"question_id": "ch_q1", "content": ["我的作答"], "self_passed": True},
        )
        assert r_ok.status_code == 200 and r_ok.json()["passed"] is True
        assert client.get("/api/banks/ch_bank/wrong", headers=headers).json() == []

        # 10.3 文档墓碑删除后云端解除题库挂靠
        r_tomb = client.post(
            "/api/relay/sync/push",
            headers=headers,
            json={"tombstones": [{"object_id": "ch_doc", "kind": "document", "deleted_at": "2026-12-27T00:00:00"}]},
        )
        assert r_tomb.status_code == 200, r_tomb.text
        r_det2 = client.get("/api/banks/ch_bank", headers=headers).json()
        assert r_det2["document_id"] == "" and r_det2.get("chapter_label", "") == ""
        assert client.get("/api/banks?document_id=ch_doc", headers=headers).json() == []

        r_ping = client.post("/api/study/ping", json={"seconds": 30}, headers=headers)
        assert r_ping.status_code == 200
        assert r_ping.json()["ok"] is True
    finally:
        env.stop()

    print("✅ 服务端独立模式题库刷题完整链路测试通过！")


if __name__ == "__main__":
    test_database()
    test_database_banks_stats()
    test_auth_and_api()
    test_tunnel()
    test_tunnel_status_and_forwarded_headers()
    test_cloud_ai_and_sync()
    test_system_version_and_update()
    test_standalone_bank_drilling()
    print("\n🎉🎉🎉 全部模块自动化测试验证成功！")
