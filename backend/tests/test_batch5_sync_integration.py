"""批次 5 第二轮真实双端回环联调：真实临时库 + 真实 server 进程 + 真实桌面 FastAPI/WS。

覆盖：配对默认关闭、未授权/未配对拒绝、本地建课/正文版本/批注/索引上行、单次操作幂等、
两端非空首同步、单侧编辑双向、冲突保留两份与显式处理、重复同步零新增、删除墓碑不复活、撤销验证、自动入口。
"""
from __future__ import annotations

import atexit
import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="lf-batch5-sync-local-"))
os.environ.setdefault("APP_DATA_DIR", str(_TMP))
os.environ["APP_OPEN_BROWSER"] = "false"
atexit.register(lambda: shutil.rmtree(_TMP, ignore_errors=True))

import httpx  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services import desktop_auth  # noqa: E402
from app.services.desktop_auth import DESKTOP_ADMIN_HEADER, DESKTOP_ADMIN_TOKEN_ENV  # noqa: E402
from app.services.relay.client import relay_client  # noqa: E402

ADMIN_TOKEN = "batch5-sync-admin-token-123456789"
ACCOUNT_KEY = "lfk_batch5_sync_integration_account_key_123456"
ACCOUNT_KEY_B = "lfk_batch5_sync_integration_account_b_key_123456"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class RealServerProcess:
    def __init__(self, data_dir: Path, port: int) -> None:
        self.data_dir = data_dir
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.python = REPO_ROOT / "server" / ".venv" / "Scripts" / "python.exe"
        self.proc: subprocess.Popen | None = None
        self.user_id = ""
        self.user_id_b = ""

    def start(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["DATA_DIR"] = str(self.data_dir)
        env["SERVER_HOST"] = "127.0.0.1"
        env["SERVER_PORT"] = str(self.port)
        env["SERVER_SECRET_KEYS"] = "batch5-sync-key"
        create_code = (
            "import os\n"
            "from pathlib import Path\n"
            "from server.admin_db import admin_db, hash_api_key, make_key_prefix\n"
            "admin_db.db_path = Path(os.environ['DATA_DIR']) / 'admin.db'\n"
            "admin_db.init_db_sync()\n"
            "for key in (os.environ['SYNC_TEST_KEY'], os.environ['SYNC_TEST_KEY_B']):\n"
            "    user = admin_db.create_api_user(name='同步集成用户', note='', "
            "key_hash=hash_api_key(key), key_prefix=make_key_prefix(key))\n"
            "    print(user['id'])\n"
        )
        env_create = {
            **env,
            "SYNC_TEST_KEY": ACCOUNT_KEY,
            "SYNC_TEST_KEY_B": ACCOUNT_KEY_B,
        }
        out = subprocess.run(
            [str(self.python), "-c", create_code],
            cwd=str(REPO_ROOT),
            env=env_create,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if out.returncode != 0:
            raise RuntimeError(f"创建测试用户失败: {out.stderr}\n{out.stdout}")
        lines = [ln.strip() for ln in out.stdout.strip().splitlines() if ln.strip()]
        self.user_id = lines[-2]
        self.user_id_b = lines[-1]
        run_code = (
            "import os, uvicorn\n"
            "from server.main import app\n"
            "uvicorn.run(app, host='127.0.0.1', port=int(os.environ['SERVER_PORT']), "
            "log_level='warning', proxy_headers=False)\n"
        )
        self.log_file = open(self.data_dir / "server.log", "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [str(self.python), "-c", run_code],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=self.log_file,
            stderr=self.log_file,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("真实 server 进程启动失败")
            try:
                r = httpx.get(f"{self.base_url}/health", timeout=1.0, trust_env=False)
                if r.status_code == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.05)
        raise RuntimeError("真实 server 进程未在 20s 内就绪")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        try:
            self.log_file.close()
        except Exception:  # noqa: BLE001
            pass


def _reset_local_state() -> None:
    data_dir = settings.data_dir
    db_path = settings.db_path
    if data_dir.exists():
        for child in data_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            elif child.name not in ("app.db", "app.db-wal", "app.db-shm"):
                try:
                    child.unlink()
                except OSError:
                    pass
    if db_path.exists():
        try:
            with sqlite3.connect(str(db_path)) as conn:
                tables = [
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                ]
                for table in tables:
                    if table.startswith("sqlite_") or table.startswith("fts_sections_"):
                        continue
                    try:
                        conn.execute(f'DELETE FROM "{table}"')
                    except sqlite3.OperationalError:
                        pass
                conn.commit()
        except sqlite3.Error:
            pass
    relay_client.status = "disconnected"
    relay_client.last_error = None
    relay_client.node_protocol = None
    relay_client.sync_protocol = None
    relay_client.negotiated_mode = None
    relay_client.server_grants = {"sync": False, "inference": False}
    relay_client._active_worker_tasks.clear()  # noqa: SLF001
    relay_client._send_queue = asyncio.Queue()  # noqa: SLF001
    relay_client.pending_sync.clear()
    relay_client._auto_sync_started = False  # noqa: SLF001


class RealDualEndSyncIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server_data = Path(tempfile.mkdtemp(prefix="lf-batch5-sync-server-"))
        self.addCleanup(lambda: shutil.rmtree(self.server_data, ignore_errors=True))
        self.port = _free_port()
        self.server = RealServerProcess(self.server_data, self.port)
        self.server.start()
        self.addCleanup(self.server.stop)
        os.environ[DESKTOP_ADMIN_TOKEN_ENV] = ADMIN_TOKEN
        desktop_auth.reset_desktop_sessions()
        _reset_local_state()
        self.addCleanup(_reset_local_state)

    def _wait(self, predicate, timeout: float = 10.0, message: str = "等待条件超时"):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                val = predicate()
                if val:
                    return val
                last = val
            except Exception as exc:  # noqa: BLE001
                last = exc
            time.sleep(0.05)
        raise AssertionError(f"{message}: last={last!r}")

    def _client(self) -> TestClient:
        return TestClient(app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000))

    def test_account_server_switch_scope_binding_auto_block_and_confirm_flow(self) -> None:
        admin_h = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        account_h = {"x-server-token": ACCOUNT_KEY}
        account_h_b = {"x-server-token": ACCOUNT_KEY_B}

        def pair_and_grant(account_headers: dict[str, str], *, auto_sync: bool) -> str:
            local.put("/api/relay/config", headers=admin_h, json={"auto_sync": auto_sync})
            bound = local.post(
                "/api/relay/devices/bind",
                headers=admin_h,
                json={
                    "access_key": account_headers["x-server-token"],
                    "server_url": self.server.base_url,
                },
            )
            self.assertEqual(bound.status_code, 200, bound.text)
            did = bound.json()["device_id"]
            self.assertEqual(bound.json()["grants"], {"sync": True, "inference": False})
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] == "connected"
                and local.get("/api/relay/status", headers=admin_h).json()["sync_protocol"] == "lf-sync/1"
                and local.get("/api/relay/status", headers=admin_h).json()["grants"]["sync"] is True,
                message="设备未完成连接/握手",
            )
            return did

        with httpx.Client(base_url=self.server.base_url, timeout=15.0, trust_env=False) as cloud, self._client() as local:
            for existing_course in local.get("/api/courses").json():
                local.delete(f"/api/courses/{existing_course['id']}")

            # 账号 A 配对、同步并制造一个未处理冲突
            device_a = pair_and_grant(account_h, auto_sync=False)
            created = local.post(
                "/api/courses/manual",
                json={
                    "title": "账号A课程",
                    "topic": "账号隔离",
                    "chapters": [{"title": "章", "markdown": "账号A正文"}],
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            course_id = created.json()["id"]
            doc_id = created.json()["documents"][0]["document_id"]
            self.assertEqual(local.post("/api/relay/sync/now", headers=admin_h).status_code, 200)
            self.assertEqual(
                cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).json()["markdown"],
                "账号A正文",
            )
            self.assertEqual(
                local.put(
                    f"/api/documents/{doc_id}/content",
                    json={"markdown": "A冲突-本地", "base_revision": 1},
                ).status_code,
                200,
            )
            self.assertEqual(
                cloud.put(
                    f"/api/documents/{doc_id}/content",
                    headers=account_h,
                    json={"markdown": "A冲突-云端", "base_revision": 1},
                ).status_code,
                200,
            )
            self.assertEqual(local.post("/api/relay/sync/now", headers=admin_h).status_code, 200)
            conflicts_a = local.get("/api/relay/sync/conflicts", headers=admin_h).json()["conflicts"]
            self.assertEqual(len(conflicts_a), 1)
            old_conflict_id = conflicts_a[0]["id"]

            # 切到账号 B：先撤销 A 设备；自动同步开启也不能把 A 元数据/数据串入 B
            self.assertEqual(
                cloud.post(f"/api/relay/devices/{device_a}/revoke", headers=account_h).status_code, 200
            )
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] != "connected"
            )
            device_b = pair_and_grant(account_h_b, auto_sync=True)
            time.sleep(0.5)
            self.assertEqual(cloud.get("/api/courses", headers=account_h_b).json(), [])

            # 未确认：手动同步、查看/处理旧账号冲突都被拒绝
            blocked = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(blocked.status_code, 409, blocked.text)
            self.assertEqual(blocked.json()["detail"]["code"], "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM")
            list_blocked = local.get("/api/relay/sync/conflicts", headers=admin_h)
            self.assertEqual(list_blocked.status_code, 409, list_blocked.text)
            self.assertEqual(list_blocked.json()["detail"]["code"], "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM")
            resolve_blocked = local.post(
                f"/api/relay/sync/conflicts/{old_conflict_id}/resolve",
                headers=admin_h,
                json={"choice": "local"},
            )
            self.assertEqual(resolve_blocked.status_code, 409, resolve_blocked.text)
            self.assertEqual(resolve_blocked.json()["detail"]["code"], "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM")

            # 旧账号仍有未处理冲突：即使 confirm=true 也拒绝重置
            confirm_blocked = local.post(
                "/api/relay/sync/now?confirm_account_change=true", headers=admin_h
            )
            self.assertEqual(confirm_blocked.status_code, 409, confirm_blocked.text)
            self.assertEqual(confirm_blocked.json()["detail"]["code"], "SYNC_UNRESOLVED_CONFLICTS")
            self.assertEqual(cloud.get("/api/courses", headers=account_h_b).json(), [])

            # 回到账号 A 处理旧冲突
            self.assertEqual(
                cloud.post(f"/api/relay/devices/{device_b}/revoke", headers=account_h_b).status_code, 200
            )
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] != "connected"
            )
            local.put("/api/relay/config", headers=admin_h, json={"auto_sync": False})
            device_a2 = pair_and_grant(account_h, auto_sync=False)
            conflicts_back = local.get("/api/relay/sync/conflicts", headers=admin_h)
            self.assertEqual(conflicts_back.status_code, 200, conflicts_back.text)
            self.assertEqual([c["id"] for c in conflicts_back.json()["conflicts"]], [old_conflict_id])
            merged_payload = dict(conflicts_back.json()["conflicts"][0]["local"]["payload"])
            merged_payload["content"] = "A冲突-已处理"
            resolved_a = local.post(
                f"/api/relay/sync/conflicts/{old_conflict_id}/resolve",
                headers=admin_h,
                json={"choice": "merged", "payload": merged_payload},
            )
            self.assertEqual(resolved_a.status_code, 200, resolved_a.text)
            self.assertEqual(local.post("/api/relay/sync/now", headers=admin_h).status_code, 200)
            self.assertEqual(cloud.get("/api/relay/sync/conflicts", headers=account_h).json()["conflicts"], [])
            self.assertEqual(
                cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).json()["markdown"],
                "A冲突-已处理",
            )

            # 再次切到账号 B：先撤销 A 设备，并制造一条本地旧墓碑用于验证确认时重置
            self.assertEqual(
                cloud.post(f"/api/relay/devices/{device_a2}/revoke", headers=account_h).status_code, 200
            )
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] != "connected"
            )
            device_b2 = pair_and_grant(account_h_b, auto_sync=False)
            temp_course = local.post(
                "/api/courses/manual",
                json={
                    "title": "待删除墓碑课程",
                    "topic": "墓碑",
                    "chapters": [{"title": "章", "markdown": "临时正文"}],
                },
            )
            self.assertEqual(temp_course.status_code, 200, temp_course.text)
            self.assertEqual(local.delete(f"/api/courses/{temp_course.json()['id']}").status_code, 200)
            with sqlite3.connect(str(settings.db_path)) as conn:
                tomb_count = conn.execute("SELECT COUNT(*) FROM sync_tombstones").fetchone()[0]
            self.assertGreater(tomb_count, 0)

            # 未确认仍拒绝
            still_blocked = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(still_blocked.status_code, 409, still_blocked.text)
            self.assertEqual(still_blocked.json()["detail"]["code"], "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM")

            # 本机管理员显式确认：重置旧同步元数据（含旧墓碑），保留学习数据并合入新账号 B
            confirmed = local.post(
                "/api/relay/sync/now?confirm_account_change=true", headers=admin_h
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertTrue(confirmed.json()["ok"])
            cloud_b_courses = cloud.get("/api/courses", headers=account_h_b).json()
            self.assertEqual([c["id"] for c in cloud_b_courses], [course_id])
            cloud_b_doc = cloud.get(f"/api/documents/{doc_id}/content", headers=account_h_b).json()
            self.assertEqual(cloud_b_doc["markdown"], "A冲突-已处理")
            # 本机学习数据保留，旧同步元数据与墓碑已重置，冲突为空且绑定到 B
            self.assertEqual([c["id"] for c in local.get("/api/courses").json()], [course_id])
            self.assertEqual(local.get("/api/relay/sync/conflicts", headers=admin_h).json()["conflicts"], [])
            with sqlite3.connect(str(settings.db_path)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sync_tombstones").fetchone()[0], 0)
                binding = conn.execute(
                    "SELECT server_url, account_id FROM sync_binding WHERE id='local'"
                ).fetchone()
            self.assertEqual(binding, (self.server.base_url, self.server.user_id_b))

            # 服务器地址切换（同账号）同样禁止自动/手动同步，需显式确认
            local.put(
                "/api/relay/config",
                headers=admin_h,
                json={"server_url": "http://127.0.0.1:9"},
            )
            server_changed = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(server_changed.status_code, 409, server_changed.text)
            self.assertEqual(
                server_changed.json()["detail"]["code"], "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM"
            )
            self.assertEqual(device_b2, local.get("/api/relay/status", headers=admin_h).json()["device_id"])

    def test_first_sync_both_nonempty_merges_union_without_overwrite(self) -> None:
        admin_h = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        account_h = {"x-server-token": ACCOUNT_KEY}
        with httpx.Client(base_url=self.server.base_url, timeout=15.0, trust_env=False) as cloud, self._client() as local:
            for existing_course in local.get("/api/courses").json():
                local.delete(f"/api/courses/{existing_course['id']}")
            local.put("/api/relay/config", headers=admin_h, json={"auto_sync": False})
            bound = local.post(
                "/api/relay/devices/bind",
                headers=admin_h,
                json={
                    "access_key": account_h["x-server-token"],
                    "server_url": self.server.base_url,
                },
            )
            self.assertEqual(bound.status_code, 200, bound.text)
            device_id = bound.json()["device_id"]
            self.assertEqual(bound.json()["grants"], {"sync": True, "inference": False})
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] == "connected"
                and local.get("/api/relay/status", headers=admin_h).json()["sync_protocol"] == "lf-sync/1"
                and local.get("/api/relay/status", headers=admin_h).json()["grants"]["sync"] is True
            )

            # 云端先有一门课程，本地另有一门课程：首次同步双方非空，必须合并而非覆盖
            cloud_course = cloud.post(
                "/api/courses/manual",
                headers=account_h,
                json={
                    "title": "云端既有课程",
                    "topic": "云端",
                    "chapters": [{"title": "云端章", "markdown": "云端独有正文"}],
                },
            )
            self.assertEqual(cloud_course.status_code, 200, cloud_course.text)
            cloud_cid = cloud_course.json()["id"]
            local_course = local.post(
                "/api/courses/manual",
                json={
                    "title": "本地既有课程",
                    "topic": "本地",
                    "chapters": [{"title": "本地章", "markdown": "本地独有正文"}],
                },
            )
            self.assertEqual(local_course.status_code, 200, local_course.text)
            local_cid = local_course.json()["id"]

            for mode in ("pull", "push"):
                denied = local.post("/api/relay/sync/" + mode, headers=admin_h)
                self.assertEqual(denied.status_code, 400)
                self.assertNotIn(local_cid, {x["id"] for x in cloud.get("/api/courses", headers=account_h).json()})
                self.assertNotIn(cloud_cid, {x["id"] for x in local.get("/api/courses").json()})
            synced = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(synced.status_code, 200, synced.text)
            self.assertEqual(synced.json()["counts"]["conflicts"], 0)
            cloud_ids = {c["id"] for c in cloud.get("/api/courses", headers=account_h).json()}
            local_ids = {c["id"] for c in local.get("/api/courses").json()}
            self.assertEqual(cloud_ids, {cloud_cid, local_cid})
            self.assertEqual(local_ids, {cloud_cid, local_cid})
            # 云端既有正文未被覆盖，本地既有正文已上行
            cloud_course_detail = cloud.get(f"/api/courses/{cloud_cid}", headers=account_h).json()
            cloud_doc_id = cloud_course_detail["documents"][0]["document_id"]
            self.assertEqual(
                cloud.get(f"/api/documents/{cloud_doc_id}/content", headers=account_h).json()["markdown"],
                "云端独有正文",
            )
            local_course_detail = local.get(f"/api/courses/{local_cid}").json()
            local_doc_id = local_course_detail["documents"][0]["document_id"]
            self.assertEqual(
                local.get(f"/api/documents/{local_doc_id}/content").json()["markdown"],
                "本地独有正文",
            )
            # 再同步一次零新增
            again = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(again.json()["counts"]["written"], 0)
            self.assertEqual(again.json()["counts"]["deleted"], 0)
            self.assertEqual(len(cloud.get("/api/courses", headers=account_h).json()), 2)
            self.assertEqual(len(local.get("/api/courses").json()), 2)

    def test_real_dual_end_bidirectional_sync_conflicts_idempotency_delete_revoke_auto(self) -> None:
        admin_h = {DESKTOP_ADMIN_HEADER: ADMIN_TOKEN}
        account_h = {"x-server-token": ACCOUNT_KEY}
        with httpx.Client(base_url=self.server.base_url, timeout=15.0, trust_env=False) as cloud, self._client() as local:
            # 清理首启示例课程，保证云端样本可精确断言（示例删除也通过墓碑同步）
            for existing_course in local.get("/api/courses").json():
                local.delete(f"/api/courses/{existing_course['id']}")
            # 0) 未配对本地同步必须拒绝，不发送旧覆盖协议
            unpaired = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(unpaired.status_code, 403, unpaired.text)
            self.assertEqual(unpaired.json()["detail"]["code"], "PAIRING_REQUIRED")

            # 绑定并关闭自动同步以做确定性手动验证
            local.put("/api/relay/config", headers=admin_h, json={"auto_sync": False})
            bound = local.post(
                "/api/relay/devices/bind",
                headers=admin_h,
                json={
                    "access_key": account_h["x-server-token"],
                    "server_url": self.server.base_url,
                    "device_name": "真实双端联调设备",
                },
            )
            self.assertEqual(bound.status_code, 200, bound.text)
            device_id = bound.json()["device_id"]
            self.assertTrue(device_id)
            # 默认授权：同步开启、推理关闭
            self.assertEqual(bound.json()["grants"], {"sync": True, "inference": False})
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] == "connected"
                and local.get("/api/relay/status", headers=admin_h).json()["sync_protocol"] == "lf-sync/1"
                and local.get("/api/relay/status", headers=admin_h).json()["grants"]["sync"] is True,
                message="设备未完成回环 WS 连接/握手",
            )

            # 显式关闭同步授权后拒绝同步
            revoked_sync = cloud.post(
                f"/api/relay/devices/{device_id}/grants",
                headers=account_h,
                json={"sync": False},
            )
            self.assertEqual(revoked_sync.status_code, 200, revoked_sync.text)
            self.assertEqual(revoked_sync.json()["device"]["grants"], {"sync": False, "inference": False})
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["grants"]["sync"] is False,
                message="桌面未收到同步授权撤销",
            )
            not_authorized = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(not_authorized.status_code, 403, not_authorized.text)
            self.assertEqual(not_authorized.json()["detail"]["code"], "SYNC_NOT_AUTHORIZED")

            # 账号重新开启同步授权（推理仍关闭）
            granted = cloud.post(
                f"/api/relay/devices/{device_id}/grants",
                headers=account_h,
                json={"sync": True},
            )
            self.assertEqual(granted.status_code, 200, granted.text)
            self.assertEqual(granted.json()["device"]["grants"], {"sync": True, "inference": False})
            expected_gen = granted.json()["device"]["auth_gen"]
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] == "connected"
                and local.get("/api/relay/status", headers=admin_h).json()["sync_protocol"] == "lf-sync/1"
                and local.get("/api/relay/status", headers=admin_h).json()["grants"]["sync"] is True
                and local.get("/api/relay/status", headers=admin_h).json()["device_gen"] == expected_gen,
                message="桌面未收到同步授权/代次更新",
            )

            # 1) 本地建课、正文版本 v2、批注，并首次同步到空云端
            created = local.post(
                "/api/courses/manual",
                json={
                    "title": "同步课程",
                    "topic": "同步测试",
                    "chapters": [
                        {"title": "第一章", "markdown": "初始正文内容 alpha"},
                        {"title": "第二章", "markdown": "第二章初始内容 beta"},
                    ],
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            course = created.json()
            course_id = course["id"]
            doc_id = course["documents"][0]["document_id"]
            doc2_id = course["documents"][1]["document_id"]
            edited = local.put(
                f"/api/documents/{doc_id}/content",
                json={"markdown": "本地修改正文 v2 关键标记XYZ", "base_revision": 1},
            )
            self.assertEqual(edited.status_code, 200, edited.text)
            blocks = edited.json()["blocks"]
            self.assertTrue(blocks)
            section_id = blocks[0]["id"]
            ann_resp = local.post(
                f"/api/documents/{doc_id}/annotations",
                json={
                    "section_id": section_id,
                    "exact": "本地修改正文",
                    "prefix": "",
                    "suffix": "",
                    "start_offset": 0,
                    "end_offset": 6,
                    "color": "yellow",
                    "note": "同步批注",
                },
            )
            self.assertEqual(ann_resp.status_code, 200, ann_resp.text)
            ann_id = ann_resp.json()["annotation"]["id"]

            sync1 = local.post(
                "/api/relay/sync/now",
                headers={**admin_h, "idempotency-key": "op-local-first"},
            )
            self.assertEqual(sync1.status_code, 200, sync1.text)
            self.assertTrue(sync1.json()["ok"])
            self.assertEqual(sync1.json()["counts"]["conflicts"], 0)

            cloud_courses = cloud.get("/api/courses", headers=account_h).json()
            self.assertEqual([c["id"] for c in cloud_courses], [course_id])
            cloud_doc = cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).json()
            self.assertEqual(cloud_doc["markdown"], "本地修改正文 v2 关键标记XYZ")
            self.assertEqual(cloud_doc["document"]["version"], 2)
            cloud_anns = cloud.get(f"/api/documents/{doc_id}/annotations", headers=account_h).json()
            self.assertEqual([a["id"] for a in cloud_anns], [ann_id])
            self.assertEqual(cloud_anns[0]["note"], "同步批注")
            search = cloud.get("/api/search", headers=account_h, params={"q": "关键标记XYZ"}).json()
            self.assertTrue(any(r.get("document_id") == doc_id for r in search["results"]), search)
            # 正文版本与文件均落云端受管目录
            user_files = self.server_data / "users" / self.server.user_id / "files"
            self.assertTrue((user_files / "courses" / course_id / doc_id / "v1.md").is_file())
            self.assertTrue((user_files / "courses" / course_id / doc_id / "v2.md").is_file())
            self.assertTrue((user_files / "courses" / course_id / doc2_id / "v1.md").is_file())

            # 2) 同一操作 ID 幂等重放：返回缓存结果，云端零新增
            replay = local.post(
                "/api/relay/sync/now",
                headers={**admin_h, "idempotency-key": "op-local-first"},
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["operation_id"], "op-local-first")
            self.assertEqual(len(cloud.get("/api/courses", headers=account_h).json()), 1)
            self.assertEqual(len(cloud.get(f"/api/documents/{doc_id}/annotations", headers=account_h).json()), 1)
            cloud_detail = cloud.get(f"/api/courses/{course_id}", headers=account_h).json()
            self.assertEqual(len(cloud_detail["documents"]), 2)

            # 3) 云端单侧编辑 -> 桌面拉取并重建索引
            cloud_edit = cloud.put(
                f"/api/documents/{doc_id}/content",
                headers=account_h,
                json={"markdown": "云端单侧编辑 v3 云端关键词QQQ", "base_revision": 2},
            )
            self.assertEqual(cloud_edit.status_code, 200, cloud_edit.text)
            sync2 = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(sync2.status_code, 200, sync2.text)
            local_doc = local.get(f"/api/documents/{doc_id}/content").json()
            self.assertEqual(local_doc["markdown"], "云端单侧编辑 v3 云端关键词QQQ")
            self.assertEqual(local_doc["document"]["version"], 3)
            local_search = local.get("/api/search", params={"q": "云端关键词QQQ"}).json()
            self.assertTrue(local_search.get("results"), local_search)

            # 4) 桌面单侧编辑 -> 云端更新（再跑一次新操作，重复同步零新增）
            local_edit = local.put(
                f"/api/documents/{doc_id}/content",
                json={"markdown": "桌面再次编辑 v4 桌面关键词WWW", "base_revision": 3},
            )
            self.assertEqual(local_edit.status_code, 200, local_edit.text)
            sync3 = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(sync3.status_code, 200, sync3.text)
            cloud_doc = cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).json()
            self.assertEqual(cloud_doc["markdown"], "桌面再次编辑 v4 桌面关键词WWW")
            self.assertEqual(cloud_doc["document"]["version"], 4)
            sync3b = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(sync3b.status_code, 200, sync3b.text)
            self.assertEqual(sync3b.json()["counts"]["written"], 0)
            self.assertEqual(sync3b.json()["counts"]["deleted"], 0)
            self.assertEqual(len(cloud.get("/api/courses", headers=account_h).json()), 1)

            # 5) 双方并发编辑同一正文 -> 冲突保留两份，基准不推进，重复同步不新增冲突
            local_conflict_edit = local.put(
                f"/api/documents/{doc_id}/content",
                json={"markdown": "冲突-本地版本 v5", "base_revision": 4},
            )
            self.assertEqual(local_conflict_edit.status_code, 200, local_conflict_edit.text)
            cloud_conflict_edit = cloud.put(
                f"/api/documents/{doc_id}/content",
                headers=account_h,
                json={"markdown": "冲突-云端版本 v5", "base_revision": 4},
            )
            self.assertEqual(cloud_conflict_edit.status_code, 200, cloud_conflict_edit.text)
            sync_conflict = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(sync_conflict.status_code, 200, sync_conflict.text)
            self.assertEqual(sync_conflict.json()["counts"]["conflicts"], 1)
            local_conflicts = local.get("/api/relay/sync/conflicts", headers=admin_h).json()["conflicts"]
            cloud_conflicts = cloud.get("/api/relay/sync/conflicts", headers=account_h).json()["conflicts"]
            self.assertEqual(len(local_conflicts), 1)
            self.assertEqual(len(cloud_conflicts), 1)
            conflict_id = local_conflicts[0]["id"]
            self.assertEqual(conflict_id, cloud_conflicts[0]["id"])
            self.assertEqual(local_conflicts[0]["local"]["payload"]["content"], "冲突-本地版本 v5")
            self.assertEqual(local_conflicts[0]["remote"]["payload"]["content"], "冲突-云端版本 v5")
            self.assertEqual(local.get(f"/api/documents/{doc_id}/content").json()["markdown"], "冲突-本地版本 v5")
            self.assertEqual(
                cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).json()["markdown"],
                "冲突-云端版本 v5",
            )
            # 重复同步：冲突仍在但数量不增，正文不变
            repeat_conflict = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(repeat_conflict.status_code, 200, repeat_conflict.text)
            self.assertEqual(len(local.get("/api/relay/sync/conflicts", headers=admin_h).json()["conflicts"]), 1)
            self.assertEqual(len(cloud.get("/api/relay/sync/conflicts", headers=account_h).json()["conflicts"]), 1)
            self.assertEqual(local.get(f"/api/documents/{doc_id}/content").json()["markdown"], "冲突-本地版本 v5")

            # 旧冲突不能覆盖任一端后来写入的新版本。
            for client, headers, label in ((cloud, account_h, "cloud"), (local, admin_h, "local")):
                url = f"/api/documents/{doc_id}/content"
                edit = client.put(url, headers=headers, json={"markdown": label, "base_revision": 5})
                self.assertEqual(edit.status_code, 200, edit.text)
                stale = client.post(f"/api/relay/sync/conflicts/{conflict_id}/resolve",
                                    headers=headers, json={"choice": "remote"})
                self.assertEqual(stale.status_code, 409, stale.text)
                self.assertEqual(client.get(url, headers=headers).json()["markdown"], label)
            self.assertEqual(local.post("/api/relay/sync/now", headers=admin_h).status_code, 200)
            local_conflicts = local.get("/api/relay/sync/conflicts", headers=admin_h).json()["conflicts"]
            self.assertEqual(len(local_conflicts), 1)
            self.assertNotEqual(conflict_id, local_conflicts[0]["id"])
            conflict_id = local_conflicts[0]["id"]

            # 6) 显式处理冲突（合并稿）并同步 -> 两端收敛到新版本 v7，冲突关闭
            local_conflict = local_conflicts[0]
            merged_payload = dict(local_conflict["local"]["payload"])
            merged_payload["content"] = "冲突-显式合并稿 v7"
            resolved = local.post(
                f"/api/relay/sync/conflicts/{conflict_id}/resolve",
                headers=admin_h,
                json={"choice": "merged", "payload": merged_payload},
            )
            self.assertEqual(resolved.status_code, 200, resolved.text)
            self.assertEqual(resolved.json()["conflict"]["resolved_action"], "write")
            local_after_resolve = local.get(f"/api/documents/{doc_id}/content").json()
            self.assertEqual(local_after_resolve["markdown"], "冲突-显式合并稿 v7")
            self.assertEqual(local_after_resolve["document"]["version"], 7)
            sync_resolved = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(sync_resolved.status_code, 200, sync_resolved.text)
            cloud_after_resolve = cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).json()
            self.assertEqual(cloud_after_resolve["markdown"], "冲突-显式合并稿 v7")
            self.assertEqual(cloud_after_resolve["document"]["version"], 7)
            self.assertEqual(local.get("/api/relay/sync/conflicts", headers=admin_h).json()["conflicts"], [])
            self.assertEqual(cloud.get("/api/relay/sync/conflicts", headers=account_h).json()["conflicts"], [])
            # 云端索引也已更新
            self.assertTrue(
                any(
                    r.get("document_id") == doc_id
                    for r in cloud.get("/api/search", headers=account_h, params={"q": "显式合并稿"}).json()["results"]
                )
            )

            # 7) 自动同步入口（新协议）：开启 auto_sync 后重连，本地编辑无需手动触发即上行
            auto_local_edit = local.put(
                f"/api/documents/{doc_id}/content",
                json={"markdown": "自动同步入口 v8", "base_revision": 7},
            )
            self.assertEqual(auto_local_edit.status_code, 200, auto_local_edit.text)
            local.put("/api/relay/config", headers=admin_h, json={"auto_sync": True})
            self._wait(
                lambda: cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).json()["markdown"]
                == "自动同步入口 v8",
                timeout=12.0,
                message="自动同步入口未把本地编辑同步到云端",
            )
            local.put("/api/relay/config", headers=admin_h, json={"auto_sync": False})

            # 8) 删除与墓碑：桌面删除课程并同步 -> 云端删除；重复同步不复活
            deleted = local.delete(f"/api/courses/{course_id}")
            self.assertEqual(deleted.status_code, 200, deleted.text)
            sync_del = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(sync_del.status_code, 200, sync_del.text)
            self.assertEqual(cloud.get("/api/courses", headers=account_h).json(), [])
            self.assertEqual(cloud.get(f"/api/documents/{doc_id}/content", headers=account_h).status_code, 404)
            repeat_del = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(repeat_del.status_code, 200, repeat_del.text)
            self.assertEqual(cloud.get("/api/courses", headers=account_h).json(), [])
            self.assertEqual(local.get("/api/courses").json(), [])

            # 9) 撤销同步授权：立即拒绝同步；重新开启后恢复，再撤销设备连接立即失效
            revoked_grant = cloud.post(
                f"/api/relay/devices/{device_id}/grants",
                headers=account_h,
                json={"sync": False},
            )
            self.assertEqual(revoked_grant.status_code, 200, revoked_grant.text)
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["grants"]["sync"] is False,
                message="桌面未收到同步授权撤销",
            )
            rejected = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertEqual(rejected.status_code, 403, rejected.text)
            self.assertEqual(rejected.json()["detail"]["code"], "SYNC_NOT_AUTHORIZED")
            revoked = cloud.post(f"/api/relay/devices/{device_id}/revoke", headers=account_h)
            self.assertEqual(revoked.status_code, 200, revoked.text)
            self._wait(
                lambda: local.get("/api/relay/status", headers=admin_h).json()["status"] != "connected",
                message="设备撤销后桌面连接未断开",
            )
            after_revoke = local.post("/api/relay/sync/now", headers=admin_h)
            self.assertIn(after_revoke.status_code, (403, 503), after_revoke.text)
            self.assertIn(
                after_revoke.json()["detail"]["code"],
                ("PAIRING_REQUIRED", "SYNC_NOT_AUTHORIZED", "SYNC_NOT_CONNECTED"),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
