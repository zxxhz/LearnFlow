"""批次 5 第二轮同步竞态定向测试：网络等待期间本机编辑/配置/授权变化不得被覆盖。"""
from __future__ import annotations

import atexit
import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="lf-batch5-races-"))
os.environ.setdefault("APP_DATA_DIR", str(_TMP))
os.environ["APP_OPEN_BROWSER"] = "false"
atexit.register(lambda: shutil.rmtree(_TMP, ignore_errors=True))

from sqlalchemy import text  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.db import async_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.services.relay import sync_engine as sync_engine_module  # noqa: E402
from app.services.relay.client import relay_client  # noqa: E402
from app.services.relay.config import (  # noqa: E402
    get_relay_config,
    normalize_http_url,
    update_relay_config,
)
from app.services.relay.device import load_or_create_device_identity  # noqa: E402
from app.services.relay.sync_engine import SyncError, sync_now  # noqa: E402

from learnflow_core.relay_protocol import SYNC_PROTOCOL_V1  # noqa: E402


def _reset_local_files() -> None:
    if settings.data_dir.exists():
        for child in settings.data_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass


class SyncRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_local_files()
        relay_client.status = "disconnected"
        relay_client.node_protocol = None
        relay_client.sync_protocol = None
        relay_client.connected_scope = {}
        relay_client.pending_sync.clear()
        relay_client._send_queue = asyncio.Queue()  # noqa: SLF001
        identity = load_or_create_device_identity()
        self.server_url = "http://127.0.0.1:19999"
        update_relay_config(
            enabled=False,
            server_url=self.server_url,
            paired=True,
            account_id="acc_scope_1",
            account_name="范围测试账号",
            device_gen=1,
            inference_granted=False,
            sync_granted=True,
            auto_sync=False,
        )
        relay_client.status = "connected"
        relay_client.sync_protocol = SYNC_PROTOCOL_V1
        relay_client.connected_scope = {
            "server_url": normalize_http_url(self.server_url),
            "account_id": "acc_scope_1",
            "device_id": str(identity["device_id"]),
            "device_gen": 1,
        }
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        relay_client.status = "disconnected"
        relay_client.sync_protocol = None
        relay_client.connected_scope = {}
        relay_client.pending_sync.clear()

    def _run_sync(self, client: TestClient, **kwargs):
        async def _call():
            return await sync_now(**kwargs)

        return client.portal.call(_call)

    def _restore_cfg(self) -> None:
        update_relay_config(
            paired=True,
            account_id="acc_scope_1",
            server_url=self.server_url,
            device_gen=1,
            sync_granted=True,
        )
        relay_client.status = "connected"
        relay_client.sync_protocol = SYNC_PROTOCOL_V1
        relay_client.connected_scope["device_gen"] = 1
        relay_client.connected_scope["account_id"] = "acc_scope_1"
        relay_client.connected_scope["server_url"] = normalize_http_url(self.server_url)

    def test_history_replay_and_rollback_preserve_current_document(self):
        from app.services.relay.sync_store import apply_local_entity, export_local_snapshot

        with TestClient(app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)) as client:
            course = client.post("/api/courses/manual", json={
                "title": "回滚", "topic": "回滚", "chapters": [{"title": "第一章", "markdown": "原文"}]
            }).json()
            did = course["documents"][0]["document_id"]

            async def simulate_failure():
                async with async_session_factory() as db:
                    snap = await export_local_snapshot(db, ["documents", "document_versions"])
                    doc = next(e for e in snap["documents"]["entities"] if e["id"] == did)
                    old = next(e for e in snap["document_versions"]["entities"] if e["document_id"] == did)
                    await apply_local_entity(db, "documents", {**doc, "content": "未提交", "version": 2})
                    await apply_local_entity(db, "document_versions", old)
                    pending = await export_local_snapshot(db, ["documents"])
                    self.assertEqual(next(e for e in pending["documents"]["entities"] if e["id"] == did)["content"], "未提交")
                    await db.rollback()

            client.portal.call(simulate_failure)
            after = client.get(f"/api/documents/{did}/content").json()
            self.assertEqual(after["markdown"], "原文")
            self.assertEqual(after["document"]["version"], 1)

    def test_local_edit_during_network_wait_returns_409_and_preserves_edit(self) -> None:
        with TestClient(app, base_url="http://127.0.0.1:8420", client=("127.0.0.1", 50000)) as client:
            course = client.post(
                "/api/courses/manual",
                json={
                    "title": "竞态课程",
                    "topic": "竞态",
                    "chapters": [{"title": "第一章", "markdown": "原始正文"}],
                },
            ).json()
            course_id = course["id"]
            doc_id = course["documents"][0]["document_id"]
            blocks = client.get(f"/api/documents/{doc_id}/content").json()["blocks"]
            ann = client.post(
                f"/api/documents/{doc_id}/annotations",
                json={
                    "section_id": blocks[0]["id"],
                    "exact": "原始正文",
                    "prefix": "",
                    "suffix": "",
                    "start_offset": 0,
                    "end_offset": 4,
                    "color": "yellow",
                    "note": "原始批注",
                },
            ).json()["annotation"]
            ann_id = ann["id"]

            fake_result = {
                "ok": True,
                "cursor": "cursor-fake-1",
                "snapshot": {
                    "courses": {
                        "entities": [
                            {
                                "id": course_id,
                                "title": "远端覆盖尝试",
                                "topic": "竞态",
                                "outline": "[]",
                                "status": "ready",
                                "course_settings": "{}",
                                "created_at": "t1",
                                "updated_at": "t2",
                            }
                        ],
                        "tombstones": [],
                    },
                    "documents": {"entities": [], "tombstones": []},
                    "document_versions": {"entities": [], "tombstones": []},
                    "annotations": {"entities": [], "tombstones": []},
                },
                "conflicts": [],
                "resolutions": [],
                "bases": {},
                "counts": {},
            }
            calls = {"count": 0}

            async def fake_request_sync(payload, timeout=30.0):
                calls["count"] += 1
                # 网络等待期间本机编辑批注
                async with async_session_factory() as db:
                    await db.execute(
                        text("UPDATE annotations SET note = :note WHERE id = :id"),
                        {"note": "期间本地编辑", "id": ann_id},
                    )
                    await db.commit()
                return fake_result

            original = relay_client.request_sync
            relay_client.request_sync = fake_request_sync  # type: ignore[method-assign]
            try:
                with self.assertRaises(SyncError) as ctx:
                    self._run_sync(client, mode="both", operation_id="op-race-local")
            finally:
                relay_client.request_sync = original  # type: ignore[method-assign]
            self.assertEqual(ctx.exception.code, "SYNC_LOCAL_CHANGED")
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(calls["count"], 1)

            # 本地编辑与课程未被响应快照覆盖；未写入游标/操作/基准
            self.assertEqual(client.get("/api/courses").json()[0]["title"], "竞态课程")
            anns = client.get(f"/api/documents/{doc_id}/annotations").json()
            self.assertEqual(anns[0]["note"], "期间本地编辑")
            async def _check_db():
                async with async_session_factory() as db:
                    cursor = (await db.execute(text("SELECT COUNT(*) FROM sync_cursors"))).scalar()
                    op = (
                        await db.execute(
                            text("SELECT COUNT(*) FROM sync_operations WHERE operation_id='op-race-local'")
                        )
                    ).scalar()
                    bases = (await db.execute(text("SELECT COUNT(*) FROM sync_bases"))).scalar()
                return int(cursor or 0), int(op or 0), int(bases or 0)

            self.assertEqual(client.portal.call(_check_db), (0, 0, 0))

            # 配置/授权在等待期间变化：写回前再次检查并拒绝，不覆盖本地
            async def fake_request_sync_revoke(payload, timeout=30.0):
                update_relay_config(sync_granted=False)
                return fake_result

            relay_client.request_sync = fake_request_sync_revoke  # type: ignore[method-assign]
            try:
                with self.assertRaises(SyncError) as ctx2:
                    self._run_sync(client, mode="both", operation_id="op-race-cfg")
            finally:
                relay_client.request_sync = original  # type: ignore[method-assign]
            self.assertEqual(ctx2.exception.code, "SYNC_STATE_CHANGED")
            self.assertEqual(ctx2.exception.status_code, 409)
            self.assertEqual(client.get("/api/courses").json()[0]["title"], "竞态课程")
            self.assertEqual(
                client.get(f"/api/documents/{doc_id}/annotations").json()[0]["note"],
                "期间本地编辑",
            )
            self._restore_cfg()

            # 请求发出前配置/代次变化：不发请求、直接 409
            calls_before_send = {"count": 0}

            async def fake_request_sync_should_not_call(payload, timeout=30.0):
                calls_before_send["count"] += 1
                return fake_result

            original_export = sync_engine_module.export_local_snapshot
            mutated = {"done": False}

            async def export_and_mutate(db, domains):
                snap = await original_export(db, domains)
                if not mutated["done"]:
                    mutated["done"] = True
                    update_relay_config(device_gen=99)
                return snap

            relay_client.request_sync = fake_request_sync_should_not_call  # type: ignore[method-assign]
            sync_engine_module.export_local_snapshot = export_and_mutate
            try:
                with self.assertRaises(SyncError) as ctx3:
                    self._run_sync(client, mode="both", operation_id="op-race-presend")
            finally:
                sync_engine_module.export_local_snapshot = original_export
                relay_client.request_sync = original  # type: ignore[method-assign]
            self.assertEqual(ctx3.exception.code, "SYNC_STATE_CHANGED")
            self.assertEqual(ctx3.exception.status_code, 409)
            self.assertEqual(calls_before_send["count"], 0)
            self.assertEqual(client.get("/api/courses").json()[0]["title"], "竞态课程")
            self._restore_cfg()


if __name__ == "__main__":
    unittest.main(verbosity=2)
