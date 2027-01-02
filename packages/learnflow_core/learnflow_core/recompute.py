"""重计算调度接口与资源预算定稿（批次 0）。

批次 2（PDF/图片解析）与批次 4（数学绘图）必须基于该接口实现并发限制、
单任务预算、超时后真正终止失控子进程并回收资源；当前仅提供预算与契约，
不提供执行实现，未接入前调用调度接口明确报不可用，避免能力谎报。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Protocol


class RecomputeKind(str, Enum):
    BANK_PARSE = "bank_parse"
    PDF_EXTRACT = "pdf_extract"
    PDF_RASTERIZE = "pdf_rasterize"
    IMAGE_PARSE = "image_parse"
    MATH_RENDER = "math_render"


@dataclass(frozen=True)
class RecomputeBudget:
    """全局与单任务预算（批次 0 定稿，供调度与验收使用）。"""

    max_total_concurrency: int = 2
    max_per_workspace_concurrency: int = 1
    task_timeout_seconds: float = 30.0
    queue_timeout_seconds: float = 10.0
    max_cpu_seconds: float = 20.0
    max_memory_bytes: int = 256 * 1024 * 1024
    max_input_bytes: int = 25 * 1024 * 1024
    max_output_bytes: int = 8 * 1024 * 1024

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_RECOMPUTE_BUDGET = RecomputeBudget()


@dataclass(frozen=True)
class RecomputeRequest:
    kind: RecomputeKind
    workspace_id: str
    input_size: int = 0
    payload: Any = None


@dataclass(frozen=True)
class RecomputeResult:
    job_id: str
    kind: RecomputeKind
    workspace_id: str
    status: str
    output: Any = None
    output_size: int = 0
    error: str = ""
    duration_ms: int = 0


class RecomputeUnavailableError(RuntimeError):
    """当前部署或批次未启用重计算调度。"""


class RecomputeScheduler(Protocol):
    """重计算调度契约：实现必须支持总并发上限、单任务预算与超时终止回收。"""

    budget: RecomputeBudget

    async def submit(self, request: RecomputeRequest) -> str:
        """提交任务返回 job_id；超过队列/并发预算时明确拒绝或排队。"""
        ...

    async def wait(self, job_id: str, timeout: Optional[float] = None) -> RecomputeResult:
        """等待任务终态结果。"""
        ...

    async def cancel(self, job_id: str) -> bool:
        """取消任务；实现须确保失控子进程被真正终止并回收资源。"""
        ...

    async def shutdown(self) -> None:
        ...


class UnavailableRecomputeScheduler:
    """未接入实现时的显式占位：任何调用都报不可用，不伪造成功。"""

    def __init__(self, budget: Optional[RecomputeBudget] = None) -> None:
        self.budget = budget or DEFAULT_RECOMPUTE_BUDGET
        self.available = False

    async def submit(self, request: RecomputeRequest) -> str:
        raise RecomputeUnavailableError(f"重计算调度尚未接入：{request.kind.value}")

    async def wait(self, job_id: str, timeout: Optional[float] = None) -> RecomputeResult:
        raise RecomputeUnavailableError("重计算调度尚未接入")

    async def cancel(self, job_id: str) -> bool:
        return False

    async def shutdown(self) -> None:
        return None


@dataclass
class _RecomputeJob:
    job_id: str
    request: RecomputeRequest
    done: asyncio.Event
    task: Optional[asyncio.Task] = None
    proc: Optional[asyncio.subprocess.Process] = None
    result: Optional[RecomputeResult] = None
    cancel_requested: bool = False
    started_perf: float = field(default_factory=time.perf_counter)


def _read_process_rss_bytes(pid: int) -> Optional[int]:
    """尽力读取子进程常驻内存（Linux /proc）；其他平台返回 None 不做硬限制。"""
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1]) * 1024
                except ValueError:
                    return None
    return None


class LocalSubprocessRecomputeScheduler:
    """共享重计算调度实现：并发信号量 + 子进程硬超时 + 输入/输出预算。

    - 每个任务在独立子进程中执行，超时/取消/内存超限时强制终止并回收；
    - 总并发与单租户并发分别受 ``RecomputeBudget`` 限制，排队超时明确拒绝；
    - 输入/输出均经临时文件传递，输出大小在读取前按预算校验；
    - 子进程不携带任何租户密钥，只接收本次任务输入字节与元数据。
    """

    def __init__(
        self,
        budget: Optional[RecomputeBudget] = None,
        *,
        worker_module: str = "learnflow_core.recompute_worker",
        worker_command: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
    ) -> None:
        self.budget = budget or DEFAULT_RECOMPUTE_BUDGET
        self.available = True
        self._worker_module = worker_module
        self._worker_command = list(worker_command) if worker_command else None
        self._extra_env = dict(env or {})
        self._jobs: dict[str, _RecomputeJob] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._global_sem: Optional[asyncio.Semaphore] = None
        self._workspace_sems: dict[str, asyncio.Semaphore] = {}

    def _ensure_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._global_sem is None:
            self._loop = loop
            self._global_sem = asyncio.Semaphore(
                max(1, int(self.budget.max_total_concurrency))
            )
            self._workspace_sems = {}

    def _worker_argv(self) -> list[str]:
        if self._worker_command:
            return list(self._worker_command)
        return [sys.executable, "-m", self._worker_module]

    def _build_env(self) -> dict[str, str]:
        # 最小环境白名单：绝不把 SERVER_SECRET_KEYS、模型密钥或管理凭据传给子进程
        allow = (
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "TEMP",
            "TMP",
            "TMPDIR",
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "LANG",
            "LC_ALL",
            "PYTHONUTF8",
            "PYTHONIOENCODING",
        )
        env = {key: os.environ[key] for key in allow if key in os.environ}
        env.update(self._extra_env)
        env["PYTHONUNBUFFERED"] = "1"
        # 源码直接运行时确保子进程也能导入共享包（已安装环境无副作用）
        shared_root = Path(__file__).resolve().parents[1]
        if (shared_root / "learnflow_core").is_dir():
            old = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                str(shared_root) if not old else f"{shared_root}{os.pathsep}{old}"
            )
        return env

    def _make_result(
        self,
        job: _RecomputeJob,
        status: str,
        *,
        output: Any = None,
        output_size: int = 0,
        error: str = "",
    ) -> RecomputeResult:
        return RecomputeResult(
            job_id=job.job_id,
            kind=job.request.kind,
            workspace_id=job.request.workspace_id,
            status=status,
            output=output,
            output_size=output_size,
            error=error,
            duration_ms=int((time.perf_counter() - job.started_perf) * 1000),
        )

    async def submit(self, request: RecomputeRequest) -> str:
        self._ensure_loop()
        job_id = uuid.uuid4().hex
        job = _RecomputeJob(job_id=job_id, request=request, done=asyncio.Event())
        self._jobs[job_id] = job
        if int(request.input_size) > int(self.budget.max_input_bytes):
            job.result = self._make_result(
                job, "rejected", error="输入超过重计算预算上限"
            )
            job.done.set()
            return job_id
        job.task = asyncio.create_task(
            self._run_job(job), name=f"learnflow-recompute-{job_id}"
        )
        return job_id

    async def wait(self, job_id: str, timeout: Optional[float] = None) -> RecomputeResult:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if timeout is not None:
            try:
                await asyncio.wait_for(job.done.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return self._make_result(
                    job, "timeout", error="等待重计算任务超时"
                )
        else:
            await job.done.wait()
        return job.result or self._make_result(job, "error", error="重计算任务无结果")

    async def run(self, request: RecomputeRequest) -> RecomputeResult:
        job_id = await self.submit(request)
        return await self.wait(job_id)

    async def _run_job(self, job: _RecomputeJob) -> None:
        try:
            await self._execute_job(job)
        except asyncio.CancelledError:
            if job.result is None:
                job.result = self._make_result(job, "cancelled", error="任务已取消")
        except Exception:  # noqa: BLE001
            if job.result is None:
                job.result = self._make_result(
                    job, "error", error="重计算任务内部错误"
                )
        finally:
            if job.result is None:
                job.result = self._make_result(job, "error", error="重计算任务无结果")
            job.done.set()

    async def _acquire_with_deadline(
        self, sem: asyncio.Semaphore, deadline: float
    ) -> bool:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        try:
            await asyncio.wait_for(sem.acquire(), timeout=remaining)
            return True
        except asyncio.TimeoutError:
            return False

    async def _execute_job(self, job: _RecomputeJob) -> None:
        self._ensure_loop()
        assert self._global_sem is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(self.budget.queue_timeout_seconds)
        workspace_id = str(job.request.workspace_id)
        workspace_sem = self._workspace_sems.setdefault(
            workspace_id,
            asyncio.Semaphore(max(1, int(self.budget.max_per_workspace_concurrency))),
        )
        acquired_global = False
        acquired_workspace = False
        temp_dir: Optional[str] = None
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            if job.cancel_requested:
                job.result = self._make_result(job, "cancelled", error="任务已取消")
                return
            # 同一账号排队时不能占用其他账号可用的全局名额。
            acquired_workspace = await self._acquire_with_deadline(
                workspace_sem, deadline
            )
            if not acquired_workspace:
                job.result = self._make_result(
                    job, "rejected", error="重计算排队超时，资源繁忙请稍后重试"
                )
                return
            acquired_global = await self._acquire_with_deadline(
                self._global_sem, deadline
            )
            if not acquired_global:
                job.result = self._make_result(
                    job, "rejected", error="重计算排队超时，资源繁忙请稍后重试"
                )
                return
            if job.cancel_requested:
                job.result = self._make_result(job, "cancelled", error="任务已取消")
                return

            payload = job.request.payload
            data: bytes = b""
            meta: dict[str, Any] = {}
            if isinstance(payload, dict):
                payload_copy = dict(payload)
                raw_data = payload_copy.pop("data", b"")
                if isinstance(raw_data, (bytes, bytearray)):
                    data = bytes(raw_data)
                elif isinstance(raw_data, str):
                    data = raw_data.encode("utf-8")
                meta = payload_copy
            elif isinstance(payload, (bytes, bytearray)):
                data = bytes(payload)
            elif isinstance(payload, str):
                data = payload.encode("utf-8")
            if len(data) > int(self.budget.max_input_bytes):
                job.result = self._make_result(
                    job, "rejected", error="输入超过重计算预算上限"
                )
                return

            temp_dir = tempfile.mkdtemp(prefix="lf-recompute-")
            input_path = os.path.join(temp_dir, "input.bin")
            output_path = os.path.join(temp_dir, "output.json")
            with open(input_path, "wb") as fh:
                fh.write(data)
            meta_json = json.dumps(meta, ensure_ascii=False, default=str)
            argv = self._worker_argv() + [
                "--kind",
                job.request.kind.value,
                "--input",
                input_path,
                "--output",
                output_path,
                "--meta",
                meta_json,
            ]
            kwargs: dict[str, Any] = {
                "stdin": asyncio.subprocess.DEVNULL,
                "stdout": asyncio.subprocess.DEVNULL,
                "stderr": asyncio.subprocess.DEVNULL,
                "env": self._build_env(),
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                )
            else:
                kwargs["start_new_session"] = True

                def _preexec() -> None:
                    with contextlib.suppress(Exception):
                        os.setsid()
                    with contextlib.suppress(Exception):
                        import resource

                        cpu = max(1, int(math.ceil(self.budget.max_cpu_seconds)))
                        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))

                kwargs["preexec_fn"] = _preexec

            proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
            job.proc = proc
            comm_task = asyncio.create_task(proc.communicate())
            task_deadline = loop.time() + float(self.budget.task_timeout_seconds)
            timed_out = False
            memory_exceeded = False
            while not comm_task.done():
                if job.cancel_requested:
                    break
                remaining = task_deadline - loop.time()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    await asyncio.wait_for(
                        asyncio.shield(comm_task), timeout=min(0.1, remaining)
                    )
                except asyncio.TimeoutError:
                    pass
                if not comm_task.done() and self.budget.max_memory_bytes > 0:
                    rss = _read_process_rss_bytes(proc.pid)
                    if rss is not None and rss > int(self.budget.max_memory_bytes):
                        memory_exceeded = True
                        break

            if job.cancel_requested or timed_out or memory_exceeded:
                await self._kill_process(proc)
                if not comm_task.done():
                    comm_task.cancel()
                    with contextlib.suppress(Exception):
                        await comm_task
                if job.cancel_requested:
                    job.result = self._make_result(job, "cancelled", error="任务已取消")
                elif timed_out:
                    job.result = self._make_result(
                        job,
                        "timeout",
                        error=f"重计算超过单任务硬超时 {self.budget.task_timeout_seconds:g}s，已终止子进程",
                    )
                else:
                    job.result = self._make_result(
                        job, "error", error="重计算超过内存预算上限，已终止子进程"
                    )
                return

            with contextlib.suppress(Exception):
                await comm_task
            job.proc = None
            if not os.path.isfile(output_path):
                job.result = self._make_result(
                    job,
                    "error",
                    error=f"重计算子进程异常退出（退出码 {proc.returncode}）",
                )
                return
            output_size = os.path.getsize(output_path)
            if output_size > int(self.budget.max_output_bytes):
                job.result = self._make_result(
                    job, "rejected", error="重计算输出超过预算上限"
                )
                return
            try:
                with open(output_path, "r", encoding="utf-8") as fh:
                    parsed = json.load(fh)
            except Exception:  # noqa: BLE001
                job.result = self._make_result(
                    job, "error", error="重计算子进程输出无法解析"
                )
                return
            if not isinstance(parsed, dict) or not parsed.get("ok"):
                error_msg = (
                    str(parsed.get("error") or "").strip()
                    if isinstance(parsed, dict)
                    else ""
                )
                job.result = self._make_result(
                    job,
                    "error",
                    output_size=output_size,
                    error=error_msg or "重计算解析失败",
                )
                return
            job.result = self._make_result(
                job,
                "done",
                output=parsed.get("output"),
                output_size=output_size,
            )
        finally:
            if proc is not None and proc.returncode is None:
                await self._kill_process(proc)
            job.proc = None
            if acquired_workspace:
                with contextlib.suppress(Exception):
                    workspace_sem.release()
            if acquired_global and self._global_sem is not None:
                with contextlib.suppress(Exception):
                    self._global_sem.release()
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)

    async def _kill_process(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            if os.name == "posix":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:  # noqa: BLE001
                    proc.kill()
            else:
                proc.kill()
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.done.is_set():
            return False
        job.cancel_requested = True
        if job.proc is not None and job.proc.returncode is None:
            await self._kill_process(job.proc)
        if job.task is not None and not job.task.done():
            job.task.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(job.task, return_exceptions=True)
        if job.result is None:
            job.result = self._make_result(job, "cancelled", error="任务已取消")
        job.done.set()
        return True

    async def shutdown(self) -> None:
        for job_id in list(self._jobs.keys()):
            with contextlib.suppress(Exception):
                await self.cancel(job_id)
        self._jobs.clear()
        self._workspace_sems.clear()
        self._global_sem = None
        self._loop = None
