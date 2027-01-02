"""批次 5 第二轮同步协议拒绝路径：未配对/未授权/未协商拒绝，不传送业务数据。"""
from __future__ import annotations

import unittest

from starlette.testclient import TestClient

from learnflow_core.relay_protocol import (
    NODE_PROTOCOL_INFER_V1,
    SYNC_PROTOCOL_V1,
)

from server._test_support import IsolatedEnv
from server.main import app


def _pair(client: TestClient, key: str, device_id: str, secret: str) -> None:
    r = client.post(
        "/api/relay/devices/bind",
        headers={"x-server-token": key},
        json={
            "device_id": device_id,
            "device_secret": secret,
            "device_name": "同步拒绝测试设备",
        },
    )
    assert r.status_code == 200, r.text


def _sync_frame(request_id: str, device_id: str, gen: int) -> dict:
    return {
        "type": "sync_request",
        "request_id": request_id,
        "device_id": device_id,
        "device_gen": gen,
        "sync_protocol": SYNC_PROTOCOL_V1,
        "domains": ["courses", "documents", "document_versions", "annotations"],
        "mode": "both",
        "cursor": "",
        "snapshot": {},
        "bases": {},
        "resolutions": [],
    }


class SyncRejectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = IsolatedEnv().start()
        self.addCleanup(self.env.stop)
        self.user, self.key = self.env.create_user(name="同步拒绝用户")
        self.uid = str(self.user["id"])
        self.device_id = "dev_sync_reject_0001"
        self.secret = "lfdv_sync_reject_secret_1234567890"

    def test_unpaired_unauthorized_and_not_negotiated_sync_rejected(self) -> None:
        with TestClient(app) as client:
            headers = {"x-server-token": self.key}
            # 1) 未配对节点（仅账号 Key，心跳模式）不能同步
            with client.websocket_connect("/ws/relay", headers=headers) as ws:
                self.assertEqual(ws.receive_json()["type"], "registered")
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                    }
                )
                ack = ws.receive_json()
                self.assertEqual(ack["mode"], "heartbeat_only")
                ws.send_json(_sync_frame("op-unpaired", self.device_id, 1))
                err = ws.receive_json()
                self.assertEqual(err["type"], "sync_error")
                self.assertEqual(err["code"], "SYNC_NOT_PAIRED")

            # 2) 已配对但显式关闭同步授权 -> SYNC_NOT_AUTHORIZED
            _pair(client, self.key, self.device_id, self.secret)
            revoked = client.post(
                f"/api/relay/devices/{self.device_id}/grants",
                headers=headers,
                json={"sync": False},
            )
            self.assertEqual(revoked.status_code, 200, revoked.text)
            self.assertEqual(revoked.json()["device"]["grants"], {"sync": False, "inference": False})
            self.assertEqual(revoked.json()["device"]["auth_gen"], 2)
            dev_headers = {"x-device-id": self.device_id, "x-device-token": self.secret}
            with client.websocket_connect("/ws/relay", headers=dev_headers) as ws:
                self.assertEqual(ws.receive_json()["type"], "registered")
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [SYNC_PROTOCOL_V1],
                        "device_gen": 2,
                    }
                )
                ack = ws.receive_json()
                self.assertEqual(ack["type"], "hello_ack")
                self.assertEqual(ack["sync_protocol"], SYNC_PROTOCOL_V1)
                self.assertEqual(ack["grants"], {"sync": False, "inference": False})
                ws.send_json(_sync_frame("op-unauth", self.device_id, 2))
                err = ws.receive_json()
                self.assertEqual(err["type"], "sync_error")
                self.assertEqual(err["code"], "SYNC_NOT_AUTHORIZED")

            # 3) 开启同步授权但未协商同步协议 -> SYNC_PROTOCOL_NOT_NEGOTIATED
            granted = client.post(
                f"/api/relay/devices/{self.device_id}/grants",
                headers=headers,
                json={"sync": True},
            )
            self.assertEqual(granted.status_code, 200, granted.text)
            gen = granted.json()["device"]["auth_gen"]
            self.assertEqual(gen, 3)
            with client.websocket_connect("/ws/relay", headers=dev_headers) as ws:
                self.assertEqual(ws.receive_json()["type"], "registered")
                # 未完成 hello 就发同步
                ws.send_json(_sync_frame("op-before-hello", self.device_id, gen))
                err0 = ws.receive_json()
                self.assertEqual(err0["type"], "sync_error")
                self.assertEqual(err0["code"], "SYNC_PROTOCOL_NOT_NEGOTIATED")
                # 只协商节点协议，不协商同步协议
                ws.send_json(
                    {
                        "type": "hello",
                        "node_protocols": [NODE_PROTOCOL_INFER_V1],
                        "sync_protocols": [],
                        "device_gen": gen,
                    }
                )
                ack = ws.receive_json()
                self.assertEqual(ack["type"], "hello_ack")
                self.assertEqual(ack["node_protocol"], NODE_PROTOCOL_INFER_V1)
                self.assertIsNone(ack["sync_protocol"])
                self.assertEqual(ack["grants"], {"sync": True, "inference": False})
                ws.send_json(_sync_frame("op-not-negotiated", self.device_id, gen))
                err = ws.receive_json()
                self.assertEqual(err["type"], "sync_error")
                self.assertEqual(err["code"], "SYNC_PROTOCOL_NOT_NEGOTIATED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
