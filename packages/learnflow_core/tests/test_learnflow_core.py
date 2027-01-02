"""learnflow_core 定向测试（unittest）：模板、能力响应、工作空间、重计算预算。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from learnflow_core import (  # noqa: E402
    API_VERSION,
    DEFAULT_RECOMPUTE_BUDGET,
    RecomputeKind,
    RecomputeRequest,
    RecomputeUnavailableError,
    UnavailableRecomputeScheduler,
    WorkspaceError,
    WorkspaceNotReadyError,
    anonymous_features,
    build_capabilities,
    cloud_features,
    load_prompt,
    local_features,
    preload_prompts,
    prompt_names,
    render_prompt,
    resolve_workspace_file,
)
from learnflow_core.instance import ensure_instance_id  # noqa: E402
from learnflow_core.workspace import BaseLearningWorkspace  # noqa: E402


class PromptTemplateTests(unittest.TestCase):
    def test_all_templates_loaded_from_package_resources(self) -> None:
        names = prompt_names()
        self.assertEqual(len(names), 27)
        self.assertIn("bank_default_ai", names)
        self.assertIn("annotation_qa", names)
        self.assertIn("assistant_agent_cloud", names)
        self.assertIn("outline", names)
        preload_prompts()
        for name in names:
            self.assertTrue(load_prompt(name).strip(), name)

    def test_render_single_pass_and_missing_placeholder_preserved(self) -> None:
        rendered = render_prompt(
            "annotation_qa",
            COURSE_TITLE="课程 [[DOC_TITLE]]",
            DOC_TITLE="第一章",
            DOC_SUMMARY="摘要",
            NAV_SUMMARIES="",
            LEARNER_PROFILE="",
            EXACT="",
            SECTION_TEXT="正文",
        )
        # 变量值中的 [[DOC_TITLE]] 不再二次替换，且缺失变量保持原样占位符
        self.assertIn("课程 [[DOC_TITLE]]", rendered)
        self.assertIn("第一章", rendered)

    def test_invalid_prompt_name_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            load_prompt("../bank_default_ai")
        with self.assertRaises(RuntimeError):
            load_prompt("")


class CapabilitiesContractTests(unittest.TestCase):
    def test_anonymous_and_expired_do_not_leak_private_fields(self) -> None:
        for status in ("anonymous", "expired"):
            payload = build_capabilities(
                deployment="cloud",
                instance_id="inst_abcdef1234567890",
                auth_status=status,
            )
            self.assertEqual(payload["api_version"], API_VERSION)
            self.assertEqual(payload["auth_status"], status)
            self.assertFalse(payload["authenticated"])
            self.assertIsNone(payload["user"])
            self.assertIsNone(payload["access_scope"])
            self.assertEqual(payload["features"], anonymous_features())
            self.assertNotIn("local_admin", str(payload))

    def test_authenticated_requires_scope_and_user(self) -> None:
        payload = build_capabilities(
            deployment="cloud",
            instance_id="inst_abcdef1234567890",
            auth_status="authenticated",
            access_scope="cloud_user",
            user={"id": "u1", "name": "Alice", "session_gen": "3"},
            features=cloud_features(local_worker_online=False),
        )
        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["user"], {"id": "u1", "name": "Alice", "session_gen": 3})
        self.assertEqual(payload["access_scope"], "cloud_user")
        # 未配置云端模型时不得谎报 ready；网页代码执行明确 disabled
        self.assertEqual(payload["features"]["course_import"], "unavailable")
        self.assertEqual(payload["features"]["course_generate"], "needs_model")
        self.assertEqual(payload["features"]["code_execution"], "disabled")
        self.assertEqual(payload["features"]["local_worker"], "disconnected")

        with self.assertRaises(ValueError):
            build_capabilities(
                deployment="cloud",
                instance_id="inst_x",
                auth_status="authenticated",
                access_scope="cloud_user",
            )
        with self.assertRaises(ValueError):
            build_capabilities(
                deployment="local",
                instance_id="inst_x",
                auth_status="authenticated",
                access_scope="unknown",
                user={"id": "u1"},
            )

    def test_local_features_by_scope(self) -> None:
        self.assertEqual(local_features("local_admin")["code_execution"], "ready")
        self.assertEqual(local_features("local_browser")["code_execution"], "disabled")
        self.assertEqual(local_features("lan_client")["code_execution"], "disabled")
        self.assertEqual(local_features("local_browser")["course_import"], "ready")
        self.assertEqual(local_features("local_browser")["course_generate"], "needs_model")
        self.assertEqual(local_features("local_browser")["local_worker"], "not_applicable")


class WorkspaceContractTests(unittest.TestCase):
    def test_base_workspace_session_not_ready_and_file_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = BaseLearningWorkspace(workspace_id="local", session_gen=2, files_root=tmp)
            self.assertEqual(ws.workspace_id, "local")
            self.assertEqual(ws.session_gen, 2)
            target = ws.resolve_file("courses/c1/current.md")
            self.assertEqual(target, (Path(tmp) / "courses" / "c1" / "current.md").resolve())
            with self.assertRaises(WorkspaceError):
                ws.resolve_file("../escape.md")
            with self.assertRaises(WorkspaceError):
                ws.resolve_file("/abs/path.md")
            with self.assertRaises(WorkspaceError):
                ws.resolve_file("a\\b.md")
            with self.assertRaises(WorkspaceNotReadyError):
                ws.session()
            # 解析路径不主动创建目录或文件
            self.assertFalse((Path(tmp) / "courses").exists())

    def test_session_factory_is_lazy_and_explicit(self) -> None:
        called = []

        class FakeSession:
            pass

        def factory():
            called.append(1)
            return FakeSession()

        with tempfile.TemporaryDirectory() as tmp:
            ws = BaseLearningWorkspace(
                workspace_id="u1", session_gen=1, files_root=tmp, session_factory=factory
            )
            self.assertEqual(called, [])
            self.assertIsInstance(ws.session(), FakeSession)
            self.assertEqual(called, [1])


class InstanceIdTests(unittest.TestCase):
    def test_instance_id_stable_and_non_hardware_based(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = ensure_instance_id(tmp)
            second = ensure_instance_id(tmp)
            self.assertEqual(first, second)
            self.assertTrue(first.startswith("inst_"))
            (Path(tmp) / "instance_id.txt").write_text("", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                ensure_instance_id(tmp)
            self.assertFalse((Path(tmp) / "relay.db").exists())
            self.assertFalse((Path(tmp) / "app.db").exists())


class RecomputeBudgetTests(unittest.TestCase):
    def test_default_budget_and_unavailable_scheduler(self) -> None:
        budget = DEFAULT_RECOMPUTE_BUDGET
        self.assertGreater(budget.max_total_concurrency, 0)
        self.assertGreater(budget.max_per_workspace_concurrency, 0)
        self.assertLessEqual(
            budget.max_per_workspace_concurrency, budget.max_total_concurrency
        )
        self.assertGreater(budget.task_timeout_seconds, 0)
        self.assertGreater(budget.max_cpu_seconds, 0)
        self.assertGreater(budget.max_memory_bytes, 0)
        self.assertGreater(budget.max_input_bytes, 0)
        self.assertGreater(budget.max_output_bytes, 0)

        scheduler = UnavailableRecomputeScheduler()
        self.assertFalse(scheduler.available)
        request = RecomputeRequest(
            kind=RecomputeKind.PDF_EXTRACT, workspace_id="local", input_size=1024
        )

        async def call() -> None:
            with self.assertRaises(RecomputeUnavailableError):
                await scheduler.submit(request)
            with self.assertRaises(RecomputeUnavailableError):
                await scheduler.wait("job-1")
            self.assertFalse(await scheduler.cancel("job-1"))
            await scheduler.shutdown()

        asyncio.run(call())


if __name__ == "__main__":
    unittest.main(verbosity=2)
