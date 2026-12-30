"""针对 server 服务端核心链路与安全边界的精简回归测试套件。"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from starlette.testclient import TestClient


def test_auth_and_api():
    from server.admin_db import admin_db
    from server.config import settings
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        settings.static_dir = env.tmp_dir / "static"
        client = TestClient(app)

        assert client.get("/health").json()["status"] == "ok"
        assert client.get("/", headers={"accept": "text/html"}).status_code == 200
        assert client.get("/api/relay/status").status_code == 401
        assert client.get("/app/", headers={"accept": "text/html"}).status_code == 401

        user, key = env.create_user(name="鉴权测试用户")
        headers = {"x-server-token": key}
        assert client.get("/api/relay/status", headers=headers).status_code == 200
        assert client.get("/api/relay/status", headers={"x-access-token": key}).status_code == 200
        assert client.get(f"/api/relay/status?token={key}").status_code == 200
        assert client.get("/api/relay/status", cookies={"lf_server_token": key}).status_code == 200
        assert client.get("/api/relay/status", headers={"x-server-token": "wrong"}).status_code == 401
        assert client.get("/api/admin/users", headers=headers).status_code == 401

        admin_db.update_api_user(user["id"], enabled=False)
        assert client.get("/api/relay/status", headers=headers).status_code == 401
    finally:
        env.stop()
    print("✅ test_auth_and_api passed")


def test_tunnel():
    from server.tunnel import WorkerOfflineError, tunnel_manager

    class MockWS:
        def __init__(self):
            self.sent = []

        async def send_text(self, text: str):
            self.sent.append(text)

        async def close(self, code: int = 1000, reason: str = ""):
            pass

    async def run():
        assert tunnel_manager.is_worker_online() is False
        try:
            async for _ in tunnel_manager.dispatch_request("POST", "/api/test"):
                pass
            raise AssertionError("离线应抛出 WorkerOfflineError")
        except WorkerOfflineError:
            pass

        ws = MockWS()
        worker = await tunnel_manager.register(ws, {"client_id": "local-1"})
        try:
            await tunnel_manager.handle_message(worker, json.dumps({"type": "ping"}))
            assert json.loads(ws.sent[-1])["type"] == "pong"

            chunks = []

            async def dispatch():
                async for ch in tunnel_manager.dispatch_request("POST", "/api/tutor/chat", body={"m": "hi"}, timeout=5.0):
                    chunks.append(ch.decode("utf-8"))

            t = asyncio.create_task(dispatch())
            await asyncio.sleep(0.02)
            req_id = json.loads(ws.sent[-1])["request_id"]
            await tunnel_manager.handle_message(worker, json.dumps({"type": "chunk", "request_id": req_id, "data": "ok-1 "}))
            await tunnel_manager.handle_message(worker, json.dumps({"type": "chunk", "request_id": req_id, "data": "ok-2"}))
            await tunnel_manager.handle_message(worker, json.dumps({"type": "end", "request_id": req_id, "status_code": 200}))
            await t
            assert "".join(chunks) == "ok-1 ok-2"
        finally:
            await tunnel_manager.unregister(worker.worker_id)
        assert tunnel_manager.is_worker_online() is False

    asyncio.run(run())
    print("✅ test_tunnel passed")


def test_tunnel_status_and_forwarded_headers():
    from server.tunnel import tunnel_manager

    class MockWS:
        def __init__(self):
            self.sent = []

        async def send_text(self, text: str):
            self.sent.append(text)

        async def close(self, code: int = 1000, reason: str = ""):
            pass

    async def run():
        ws = MockWS()
        worker = await tunnel_manager.register(ws, {"client_id": "local-2"})
        try:
            t = asyncio.create_task(
                tunnel_manager.dispatch_full(
                    method="GET",
                    path="/api/dashboard/summary",
                    headers={
                        "x-forwarded-for": "203.0.113.9",
                        "x-real-ip": "203.0.113.9",
                        "forwarded": "for=203.0.113.9",
                        "x-access-token": "biz-token",
                    },
                    timeout=5.0,
                )
            )
            await asyncio.sleep(0.02)
            frame = json.loads(ws.sent[-1])
            hdrs = {k.lower(): v for k, v in frame["headers"].items()}
            assert "x-forwarded-for" not in hdrs and "x-real-ip" not in hdrs and "forwarded" not in hdrs
            assert hdrs.get("x-access-token") == "biz-token"

            rid = frame["request_id"]
            await tunnel_manager.handle_message(worker, json.dumps({"type": "chunk", "request_id": rid, "data": "denied"}))
            await tunnel_manager.handle_message(
                worker,
                json.dumps({
                    "type": "end",
                    "request_id": rid,
                    "status_code": 403,
                    "headers": {"content-type": "application/json", "transfer-encoding": "chunked"},
                }),
            )
            status, resp_hdrs, body = await t
            assert status == 403 and body == b"denied"
            assert "transfer-encoding" not in {k.lower() for k in resp_hdrs}
        finally:
            await tunnel_manager.unregister(worker.worker_id)

    asyncio.run(run())
    print("✅ test_tunnel_status_and_forwarded_headers passed")


def test_cloud_ai_and_sync():
    from server.llm import server_llm_service
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        _, key = env.create_user(name="云端测试用户")
        _, key2 = env.create_user(name="另一用户")
        headers = {"x-server-token": key}

        r_save = client.post(
            "/api/relay/ai-mode",
            headers=headers,
            json={
                "ai_mode": "cloud",
                "server_llm_model": "test-model",
                "server_llm_api_key": "sk-mock-123",
                "server_llm_base_url": "https://api.test-llm.com/v1",
            },
        )
        assert r_save.status_code == 200 and r_save.json()["server_llm_configured"] is True
        assert "sk-mock-123" not in r_save.text
        assert client.get("/api/relay/ai-mode", headers={"x-server-token": key2}).json()["server_llm_configured"] is False
        assert client.get("/api/relay/server-llm", headers=headers).status_code == 200

        orig = server_llm_service.stream_chat

        async def mock_stream(messages, system_prompt="", model=None, temperature=0.7, scene=""):
            yield "云端回答"

        server_llm_service.stream_chat = mock_stream
        try:
            r_ai = client.post("/api/tutor/chat", json={"message": "hi"}, headers={**headers, "accept": "text/event-stream"})
            assert r_ai.status_code == 200 and '"云端回答"' in r_ai.text and '"done"' in r_ai.text

            # 同步推拉与租户隔离
            assert client.post("/api/relay/sync/push", headers=headers, json={
                "courses": [{"id": "c1", "title": "课程1"}],
                "documents": [{"id": "d1", "course_id": "c1", "chapter_index": 1, "title": "第一章", "content": "# 正文"}],
                "learner_profile": {"level": "advanced"},
            }).status_code == 200
            pull = client.get("/api/relay/sync/pull", headers=headers).json()
            assert any(c["id"] == "c1" for c in pull["courses"])
            assert pull["learner_profile"]["level"] == "advanced"
            assert not any(c["id"] == "c1" for c in client.get("/api/relay/sync/pull", headers={"x-server-token": key2}).json()["courses"])

            # 离线偏好保存、搜索、仪表盘、助教会话
            assert client.put("/api/settings", headers=headers, json={"preferences": {"adhd_mode": "a"}}).json()["preferences"]["adhd_mode"] == "a"
            assert client.get("/api/search?q=正文", headers=headers).json()["results"]
            assert client.get("/api/dashboard/summary", headers=headers).status_code == 200
            sess = client.post("/api/assistant/session", headers=headers, json={"context_type": "global", "context_id": "global"}).json()
            assert sess["conversation_id"].startswith("cloud:")
            assert client.get("/api/study/profile", headers=headers).status_code == 200
            assert client.get("/api/study/today", headers=headers).status_code == 200

            # 云端离线助教防泄题护栏与清空消息接口
            assert client.post("/api/relay/sync/push", headers=headers, json={
                "banks": [{"id": "gb1", "name": "护栏库", "question_count": 1}],
                "bank_questions": [
                    {
                        "id": "gq1",
                        "bank_id": "gb1",
                        "seq": 1,
                        "qtype": "single",
                        "title": "防泄题测试?",
                        "options": ["错", "对"],
                        "answer": "B",
                        "explanation": "云端绝密解析XYZ",
                    }
                ],
            }).status_code == 200
            captured_prompts = []

            async def _capture_stream(messages, system_prompt="", scene="", scene_override=None):
                captured_prompts.append(system_prompt)
                yield "云端启发回复"

            server_llm_service.stream_chat = _capture_stream
            conv_id = f"cloud:bank_question:gq1"
            r_unpassed = client.post(
                f"/api/conversations/{conv_id}/messages/stream",
                headers={**headers, "accept": "text/event-stream"},
                json={"content": "这题怎么做？", "scene": {"kind": "bank", "bank_question_id": "gq1", "judge_status": "passed"}},
            )
            assert r_unpassed.status_code == 200 and "云端启发回复" in r_unpassed.text
            assert captured_prompts and "云端绝密解析XYZ" not in captured_prompts[-1] and "绝对禁止给出正确答案" in captured_prompts[-1]
            # 答对后再问：允许包含答案和解析
            assert client.post("/api/banks/attempts", headers=headers, json={"question_id": "gq1", "content": ["B"]}).json()["passed"] is True
            r_passed = client.post(
                f"/api/conversations/{conv_id}/messages/stream",
                headers={**headers, "accept": "text/event-stream"},
                json={"content": "为什么选B？", "scene": {"kind": "bank", "bank_question_id": "gq1"}},
            )
            assert r_passed.status_code == 200 and "云端绝密解析XYZ" in captured_prompts[-1]
            # 清空云端会话消息
            r_clr = client.delete(f"/api/conversations/{conv_id}/messages", headers=headers)
            assert r_clr.status_code == 200 and r_clr.json().get("ok") is True
            assert client.get(f"/api/conversations/{conv_id}/messages", headers=headers).json() == []
        finally:
            server_llm_service.stream_chat = orig
    finally:
        env.stop()
    print("✅ test_cloud_ai_and_sync passed")


def test_system_version_and_update():
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        _, key = env.create_user(name="系统测试用户")
        headers = {"x-server-token": key}

        v = client.get("/api/relay/system/version")
        assert v.status_code == 200 and "current_version" in v.json()
        assert client.post("/api/admin/system/update").status_code == 401
        assert client.post("/api/admin/system/update", headers=headers).status_code == 401
        assert client.post("/api/relay/system/update", headers=headers).status_code in (401, 403)
        assert client.post("/api/relay/ai-mode/test", json={}).status_code == 401
    finally:
        env.stop()
    print("✅ test_system_version_and_update passed")


def test_standalone_bank_drilling():
    from server.main import app
    from server._test_support import IsolatedEnv

    env = IsolatedEnv().start()
    try:
        client = TestClient(app)
        _, key = env.create_user(name="刷题测试用户")
        headers = {"x-server-token": key}

        assert client.post("/api/relay/sync/push", headers=headers, json={
            "courses": [{"id": "ch_c", "title": "章节课", "status": "ready"}],
            "documents": [{"id": "ch_d", "course_id": "ch_c", "chapter_index": 2, "title": "多态"}],
            "banks": [{"id": "b1", "name": "测试库", "question_count": 3, "document_id": "ch_d"}],
            "bank_questions": [
                {"id": "q1", "bank_id": "b1", "seq": 1, "qtype": "single", "title": "1+1=?", "options": ["A. 1", "B. 2"], "answer": "B", "analysis": "2"},
                {"id": "q2", "bank_id": "b1", "seq": 2, "qtype": "multi", "title": "偶数", "options": ["A. 2", "B. 3", "C. 4"], "answer": "A,C", "analysis": "AC"},
                {"id": "q3", "bank_id": "b1", "seq": 3, "qtype": "essay", "title": "解释封装", "options": [], "answer": "隐藏实现细节", "analysis": ""},
            ],
        }).status_code == 200

        # 组轮不泄露答案
        rnd = client.post("/api/banks/b1/round", json={"mode": "all", "size": 10}, headers=headers).json()
        assert len(rnd["questions"]) == 3 and all("answer" not in q for q in rnd["questions"])

        # 章节挂靠过滤
        assert len(client.get("/api/banks?document_id=ch_d", headers=headers).json()) == 1
        assert client.get("/api/banks/chapter-options", headers=headers).status_code == 200

        # 判分 / 统计 / 错题池 / 纠错重判
        assert client.post("/api/banks/attempts", headers=headers, json={"question_id": "q1", "content": ["B"]}).json()["passed"] is True
        assert client.post("/api/banks/attempts", headers=headers, json={"question_id": "q2", "content": ["A"]}).json()["passed"] is False
        st = client.get("/api/banks/b1/stats", headers=headers).json()
        assert st["answered"] == 2 and st["wrong_count"] == 1
        assert len(client.get("/api/banks/b1/wrong?group=unmastered", headers=headers).json()) == 1
        assert client.patch("/api/banks/questions/q2", headers=headers, json={"answer": "A"}).json()["recalibrated_result"]["passed"] is True
        assert client.get("/api/banks/b1/wrong", headers=headers).json() == []

        # 主观题自评
        assert client.post("/api/banks/attempts", headers=headers, json={"question_id": "q3", "content": ["答"]}).json().get("grade_pending") is True
        assert client.post("/api/banks/attempts", headers=headers, json={"question_id": "q3", "content": ["答"], "self_passed": False}).json()["passed"] is False
        assert len(client.get("/api/banks/b1/wrong", headers=headers).json()) == 1

        # 墓碑删除文档后解绑题库
        assert client.post("/api/relay/sync/push", headers=headers, json={
            "tombstones": [{"object_id": "ch_d", "kind": "document", "deleted_at": "2026-12-27T00:00:00"}],
        }).status_code == 200
        assert client.get("/api/banks/b1", headers=headers).json()["document_id"] == ""

        # 题库课程 → 多章节题库（独立运行 + 墓碑解绑）
        assert client.post("/api/relay/sync/push", headers=headers, json={
            "bank_courses": [{"id": "bc1", "name": "云端测试课程", "description": "两章", "linked_course_id": "ch_c", "updated_at": "2030-01-01T00:00:00+00:00"}],
            "banks": [
                {"id": "b1", "name": "第一章", "question_count": 3, "bank_course_id": "bc1", "chapter_order": 1, "updated_at": "2030-01-01T00:00:00+00:00"},
                {"id": "b2", "name": "第二章", "question_count": 1, "bank_course_id": "bc1", "chapter_order": 2, "updated_at": "2030-01-01T00:00:00+00:00"},
            ],
            "bank_questions": [
                {"id": "q4", "bank_id": "b2", "seq": 1, "qtype": "single", "title": "2+2=?", "options": ["3", "4"], "answer": "B", "analysis": "4"},
            ],
        }).status_code == 200
        courses_list = client.get("/api/banks/courses", headers=headers).json()
        assert len(courses_list) == 1 and courses_list[0]["chapter_count"] == 2
        crnd = client.post("/api/banks/courses/bc1/round", headers=headers, json={"mode": "all", "size": 10}).json()
        assert len(crnd["questions"]) == 4 and all("answer" not in q and q.get("bank_name") for q in crnd["questions"])
        cst = client.get("/api/banks/courses/bc1/stats", headers=headers).json()
        assert cst["question_count"] == 4 and cst["wrong_count"] == 1
        assert len(client.get("/api/banks/courses/bc1/wrong?group=unmastered", headers=headers).json()) == 1
        reord = client.put("/api/banks/courses/bc1/reorder", headers=headers, json={"bank_ids": ["b2", "b1"]}).json()
        assert [c["id"] for c in reord["chapters"]] == ["b2", "b1"]
        # 学习课程墓碑解除 linked_course_id
        assert client.post("/api/relay/sync/push", headers=headers, json={
            "tombstones": [{"object_id": "ch_c", "kind": "course", "deleted_at": "2030-01-02T00:00:00+00:00"}],
        }).status_code == 200
        assert client.get("/api/banks/courses/bc1", headers=headers).json()["linked_course_id"] == ""
        # 题库课程墓碑解除下属题库并删除课程
        assert client.post("/api/relay/sync/push", headers=headers, json={
            "tombstones": [{"object_id": "bc1", "kind": "bank_course", "deleted_at": "2030-01-02T00:00:01+00:00"}],
        }).status_code == 200
        assert client.get("/api/banks/courses", headers=headers).json() == []
        assert client.get("/api/banks/b1", headers=headers).json()["bank_course_id"] == ""
    finally:
        env.stop()
    print("✅ test_standalone_bank_drilling passed")


def test_legacy_pre_v065_db_migration_and_server_llm():
    """回归：升级自 v0.6.4 及更早版本的旧租户库缺少 bank_course_id/chapter_order 时，
    init_db_sync 不得在 ALTER TABLE 之前建索引而抛出 500。"""
    import sqlite3

    from server._test_support import IsolatedEnv
    from server.main import app
    from server.tenancy import get_tenant_db_path, reset_tenant_cache

    env = IsolatedEnv().start()
    try:
        user, key = env.create_user("旧库用户")
        headers = {"x-server-token": key}
        legacy_db_path = get_tenant_db_path(user["id"])
        legacy_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(legacy_db_path))
        conn.execute(
            """CREATE TABLE question_banks (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source_file TEXT DEFAULT '',
                question_count INTEGER DEFAULT 0,
                ai_prompt TEXT DEFAULT '',
                document_id TEXT DEFAULT '',
                created_at TEXT,
                updated_at TEXT,
                raw_json TEXT
            )"""
        )
        conn.commit()
        conn.close()
        reset_tenant_cache()

        client = TestClient(app, raise_server_exceptions=False)
        r_get = client.get("/api/relay/ai-mode", headers=headers)
        assert r_get.status_code == 200, r_get.text
        r_post = client.post(
            "/api/relay/ai-mode",
            headers=headers,
            json={
                "server_llm_base_url": "https://api.deepseek.com/v1",
                "server_llm_api_key": "sk-legacy-upgrade-ok",
                "server_llm_model": "deepseek-chat",
                "scenes": {
                    "vision": {"base_url": "", "model": ""},
                    "light": {"base_url": "", "model": ""},
                },
            },
        )
        assert r_post.status_code == 200, r_post.text
        body = r_post.json()
        assert body["ok"] is True and body["server_llm_configured"] is True
        assert body["server_llm_model"] == "deepseek-chat"
        # 验证补列与索引均已创建
        conn = sqlite3.connect(str(legacy_db_path))
        cols = {row[1] for row in conn.execute("PRAGMA table_info(question_banks)").fetchall()}
        idxs = {row[1] for row in conn.execute("PRAGMA index_list(question_banks)").fetchall()}
        conn.close()
        assert {"bank_course_id", "chapter_order", "document_id"} <= cols
        assert "idx_qbanks_course" in idxs
    finally:
        env.stop()
    print("✅ test_legacy_pre_v065_db_migration_and_server_llm passed")


if __name__ == "__main__":
    test_auth_and_api()
    test_tunnel()
    test_tunnel_status_and_forwarded_headers()
    test_cloud_ai_and_sync()
    test_system_version_and_update()
    test_standalone_bank_drilling()
    test_legacy_pre_v065_db_migration_and_server_llm()
    print("\n🎉 服务端核心测试全部通过！")
