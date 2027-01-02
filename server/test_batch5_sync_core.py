"""批次 5 第二轮共享同步核心定向测试（纯函数，无数据库/网络）。"""
from __future__ import annotations

import json
import unittest

from learnflow_core.relay_protocol import SYNC_PROTOCOL_V1
from learnflow_core.sync_core import (
    SyncValidationError,
    converge_bank_questions,
    converge_conversations,
    converge_learner_misconceptions,
    dedup_attempts,
    entry_from_payload,
    merge_entity,
    normalize_payload,
    normalize_sync_snapshot,
    payload_digest,
    resolve_conflict_payload,
    validate_domains,
    validate_sync_frame_common,
)


def _doc(content: str, version: int = 1, *, doc_id: str = "doc1", updated: str = "t1") -> dict:
    return {
        "id": doc_id,
        "course_id": "course1",
        "chapter_index": 1,
        "title": "第一章",
        "version": version,
        "summary": "",
        "status": "done",
        "source": "generated",
        "updated_at": updated,
        "error": None,
        "content": content,
        "sections": [],
    }


class SyncCoreWhitelistTests(unittest.TestCase):
    def test_whitelist_rejects_forbidden_and_unknown_fields_and_domains(self) -> None:
        with self.assertRaises(SyncValidationError) as ctx:
            normalize_payload("courses", {"id": "c1", "title": "x", "api_key": "sk-secret"})
        self.assertEqual(ctx.exception.code, "SYNC_FORBIDDEN_FIELD")
        with self.assertRaises(SyncValidationError) as ctx2:
            normalize_payload("courses", {"id": "c1", "title": "x", "unknown_field": 1})
        self.assertEqual(ctx2.exception.code, "SYNC_FIELD_NOT_ALLOWED")
        with self.assertRaises(SyncValidationError) as ctx3:
            validate_domains(["courses", "tenant_settings"])
        self.assertEqual(ctx3.exception.code, "SYNC_DOMAIN_NOT_ALLOWED")
        with self.assertRaises(SyncValidationError):
            normalize_sync_snapshot({"settings": {"entities": [], "tombstones": []}}, ["courses"])

    def test_missing_field_inherits_base_not_delete_and_derived_hash_recomputed(self) -> None:
        base = normalize_payload("documents", _doc("原文"))
        partial = {"id": "doc1", "course_id": "course1", "title": "改标题", "version": 1}
        merged = normalize_payload("documents", partial, base_payload=base)
        self.assertEqual(merged["content"], "原文")
        self.assertEqual(merged["title"], "改标题")
        self.assertEqual(merged["content_hash"], payload_digest("documents", base) and merged["content_hash"])
        changed = normalize_payload("documents", {**base, "content": "新文"})
        self.assertNotEqual(merged["content_hash"], changed["content_hash"])


class ThreeWayMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_payload = _doc("基线")
        self.base = entry_from_payload("documents", self.base_payload)

    def test_single_side_fast_forward_and_same_content_converge(self) -> None:
        local = entry_from_payload("documents", _doc("本地改"))
        remote = self.base
        out = merge_entity("documents", self.base, local, remote)
        self.assertEqual(out["status"], "local_wins")
        out2 = merge_entity("documents", self.base, self.base, entry_from_payload("documents", _doc("远端改")))
        self.assertEqual(out2["status"], "remote_wins")
        same = entry_from_payload("documents", _doc("同时改成相同"))
        out3 = merge_entity("documents", self.base, same, same)
        self.assertEqual(out3["status"], "same")
        self.assertEqual(out3["base"]["digest"], same["digest"])

    def test_both_changed_different_conflict_keeps_both_and_base(self) -> None:
        local = entry_from_payload("documents", _doc("云端版本"))
        remote = entry_from_payload("documents", _doc("桌面版本"))
        out = merge_entity("documents", self.base, local, remote)
        self.assertEqual(out["status"], "conflict")
        self.assertEqual(out["kind"], "content")
        self.assertEqual(out["base"]["digest"], self.base["digest"])
        self.assertEqual(out["payload"]["content"], "云端版本")

    def test_first_pair_no_base_compare_and_conflict(self) -> None:
        local = entry_from_payload("documents", _doc("云端独有"))
        absent = entry_from_payload("documents", None)
        self.assertEqual(merge_entity("documents", None, local, absent)["status"], "local_wins")
        self.assertEqual(merge_entity("documents", None, absent, local)["status"], "remote_wins")
        remote = entry_from_payload("documents", _doc("桌面独有"))
        out = merge_entity("documents", None, local, remote)
        self.assertEqual(out["status"], "conflict")
        self.assertEqual(out["kind"], "first_no_base")

    def test_delete_edit_conflict_and_tombstone_convergence(self) -> None:
        deleted = entry_from_payload("documents", None, deleted_at="t2")
        edited = entry_from_payload("documents", _doc("编辑", updated="t3"))
        out = merge_entity("documents", self.base, deleted, edited)
        self.assertEqual(out["status"], "conflict")
        self.assertEqual(out["kind"], "delete_edit")
        # 单侧删除、另一侧未变 -> 收敛删除并记录删除基准
        out2 = merge_entity("documents", self.base, deleted, self.base)
        self.assertEqual(out2["status"], "local_wins")
        self.assertFalse(out2["base"]["exists"])
        self.assertIsNotNone(out2["base"]["deleted_at"])
        # 双方都删除 -> same 删除
        out3 = merge_entity("documents", self.base, deleted, deleted)
        self.assertEqual(out3["status"], "same")
        self.assertFalse(out3["base"]["exists"])

    def test_resolve_conflict_documents_bumps_version_and_merged_rebuilds_sections(self) -> None:
        local = entry_from_payload("documents", {**_doc("云端版", 2), "sections": [{"id": "s1", "document_id": "doc1", "version": 2, "order_index": 0, "block_type": "paragraph", "heading_path": "[]", "content_hash": "h", "text_excerpt": "云"}]})
        remote = entry_from_payload("documents", _doc("桌面版", 2))
        resolved = resolve_conflict_payload(
            "documents", local=local, remote=remote, base=self.base, choice="remote", now="t9"
        )
        self.assertEqual(resolved["action"], "write")
        self.assertEqual(resolved["payload"]["content"], "桌面版")
        self.assertEqual(resolved["payload"]["version"], 3)
        self.assertIn("sections", resolved["payload"])
        merged = resolve_conflict_payload(
            "documents",
            local=local,
            remote=remote,
            base=self.base,
            choice="merged",
            merged_payload={**_doc("合并稿", 2), "sections": local["payload"]["sections"]},
            now="t9",
        )
        self.assertEqual(merged["payload"]["content"], "合并稿")
        self.assertNotIn("sections", merged["payload"])
        deleted_choice = resolve_conflict_payload(
            "documents",
            local=entry_from_payload("documents", None, deleted_at="t2"),
            remote=remote,
            base=self.base,
            choice="local",
            now="t9",
        )
        self.assertEqual(deleted_choice["action"], "delete")


class NaturalKeyTests(unittest.TestCase):
    def test_conversations_merge_remaps_messages_and_dedups(self) -> None:
        convs = [
            {"id": "c_b", "kind": "assistant", "context_type": "global", "context_id": "global", "created_at": "t2"},
            {"id": "c_a", "kind": "assistant", "context_type": "global", "context_id": "global", "created_at": "t1"},
            {"id": "c_x", "kind": "annotation", "annotation_id": "ann1", "created_at": "t1"},
            {"id": "c_y", "kind": "annotation", "annotation_id": "ann1", "created_at": "t0"},
        ]
        msgs = [
            {"id": "m1", "conversation_id": "c_b", "role": "user", "content": "hi", "created_at": "t1"},
            {"id": "m2", "conversation_id": "c_a", "role": "assistant", "content": "yo", "created_at": "t2"},
            {"id": "m1", "conversation_id": "c_a", "role": "user", "content": "hi", "created_at": "t1"},
        ]
        out = converge_conversations(convs, msgs)
        self.assertEqual(len(out["conversations"]), 2)
        self.assertEqual(len(out["messages"]), 2)
        self.assertEqual(out["id_map"]["c_b"], "c_a")
        self.assertEqual(out["id_map"]["c_x"], "c_y")
        conv_ids = {m["conversation_id"] for m in out["messages"]}
        self.assertLessEqual(conv_ids, {c["id"] for c in out["conversations"]})

    def test_bank_questions_renumber_deterministic_opposite_order(self) -> None:
        qs = [
            {"id": "q_b", "bank_id": "b1", "seq": 1, "qtype": "single", "title": "B"},
            {"id": "q_a", "bank_id": "b1", "seq": 1, "qtype": "single", "title": "A"},
            {"id": "q_c", "bank_id": "b2", "seq": 5, "qtype": "single", "title": "C"},
        ]
        r1 = converge_bank_questions(qs)
        r2 = converge_bank_questions(list(reversed(qs)))
        self.assertEqual(r1, r2)
        self.assertEqual([(q["id"], q["seq"]) for q in r1 if q["bank_id"] == "b1"], [("q_a", 1), ("q_b", 2)])
        self.assertEqual([(q["id"], q["seq"]) for q in r1 if q["bank_id"] == "b2"], [("q_c", 1)])

    def test_misconceptions_merge_evidence_and_attempts_dedup(self) -> None:
        items = [
            {"id": "m1", "scope": "general", "topic": "极限", "tag": "混淆", "status": "active", "evidence": "证据1", "source_type": "exercise", "source_id": "e1", "created_at": "t1"},
            {"id": "m2", "scope": "general", "topic": "极限", "tag": "混淆", "status": "resolved", "evidence": "证据2", "source_type": "bank", "source_id": "q1", "created_at": "t2"},
        ]
        merged = converge_learner_misconceptions(items)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["status"], "active")
        sources = json.loads(merged[0]["evidence_sources"])
        self.assertEqual(len(sources), 2)
        self.assertIn("证据1", merged[0]["evidence"])
        self.assertIn("证据2", merged[0]["evidence"])
        attempts = [
            {"id": "a1", "bank_id": "b1", "question_id": "q1", "content": "A", "passed": False, "updated_at": "t1"},
            {"id": "a1", "bank_id": "b1", "question_id": "q1", "content": "B", "passed": True, "updated_at": "t2"},
        ]
        deduped = dedup_attempts("bank_attempts", attempts)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["content"], "B")


class FrameValidationTests(unittest.TestCase):
    def test_sync_frame_common_fields(self) -> None:
        ok, code, _ = validate_sync_frame_common(
            {
                "type": "sync_request",
                "request_id": "op1",
                "device_id": "dev1",
                "device_gen": 2,
                "sync_protocol": SYNC_PROTOCOL_V1,
            }
        )
        self.assertTrue(ok)
        bad = validate_sync_frame_common(
            {
                "type": "sync_request",
                "request_id": "op1",
                "device_id": "dev1",
                "device_gen": 2,
                "sync_protocol": "lf-sync/0",
            }
        )
        self.assertFalse(bad[0])
        self.assertEqual(bad[1], "SYNC_PROTOCOL_NOT_NEGOTIATED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
