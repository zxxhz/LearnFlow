"""Windows AppContainer 沙箱隔离（v0.6.4 P0）。

在 Windows 上以零能力 AppContainer 令牌启动子进程，实现：
- 禁网：无 internetClient/privateNetworkClientServer 能力，socket 连接被系统拒绝；
- 禁写：仅显式授权的沙箱工作目录可写，用户目录/系统目录不可写（含不可写只读教学文件所在目录之外的路径）；
- 复用现有 Job Object 做内存/进程数/超时红线。

非静默降级：Windows 上 AppContainer 不可用时调用方必须失败关闭（fail-closed），
不得静默退回无隔离模式；非 Windows 平台仍走既有实现。
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
from ctypes import wintypes

logger = logging.getLogger(__name__)

_IS_WINDOWS = sys.platform == "win32"
_PROFILE_NAME = "LearnFlowSandbox"
_PROFILE_DESC = "LearnFlow code sandbox (network/FS isolated)"

# 已授权 ACL 缓存：避免每次执行重复调用 icacls（幂等但开销大）
_ACL_GRANTED: set[tuple[str, str]] = set()
_SID_CACHE: tuple[int, str] | None = None

PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_NO_WINDOW = 0x08000000
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESTDHANDLES = 0x00000100


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


def _load_winapi():
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    userenv.CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
        wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    return userenv, advapi32


def appcontainer_sid() -> tuple[int, str] | None:
    """创建/获取固定的 AppContainer SID；失败返回 None（调用方 fail-closed）。"""
    global _SID_CACHE
    if not _IS_WINDOWS:
        return None
    if _SID_CACHE is not None:
        return _SID_CACHE
    try:
        userenv, advapi32 = _load_winapi()
        sid = ctypes.c_void_p()
        hr = userenv.CreateAppContainerProfile(
            _PROFILE_NAME, "LearnFlow Sandbox", _PROFILE_DESC, None, 0, ctypes.byref(sid)
        )
        if hr != 0:
            # 0x800700B7 = 已存在：直接按名称派生 SID；其他错误尝试删除旧 profile 重建
            if (hr & 0xFFFFFFFF) != 0x800700B7:
                userenv.DeleteAppContainerProfile(_PROFILE_NAME)
                sid = ctypes.c_void_p()
                hr = userenv.CreateAppContainerProfile(
                    _PROFILE_NAME, "LearnFlow Sandbox", _PROFILE_DESC, None, 0, ctypes.byref(sid)
                )
            if hr != 0:
                sid = ctypes.c_void_p()
                hr = userenv.DeriveAppContainerSidFromAppContainerName(_PROFILE_NAME, ctypes.byref(sid))
        if hr != 0 or not sid.value:
            logger.warning("AppContainer SID 创建失败（hr=0x%08X）", hr & 0xFFFFFFFF)
            return None
        pstr = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(pstr)) or not pstr.value:
            logger.warning("AppContainer SID 转字符串失败")
            return None
        _SID_CACHE = (sid.value, pstr.value)
        return _SID_CACHE
    except Exception as e:  # noqa: BLE001
        logger.warning("AppContainer 初始化异常：%s", e)
        return None


def ensure_acl(path: str, perm: str = "RX") -> bool:
    """给 AppContainer SID 授予目录/文件访问权限（幂等缓存）。

    perm: "RX"（只读可执行，工具链/运行时）或 "F"（完全控制，沙箱工作目录）。
    """
    sid_info = appcontainer_sid()
    if not sid_info or not path or not os.path.exists(path):
        return False
    sid_str = sid_info[1]
    key = (os.path.abspath(path), perm)
    if key in _ACL_GRANTED:
        return True
    try:
        # 先探测是否已有该 SID 的 ACE，避免重复堆叠
        probe = subprocess.run(
            ["icacls", os.path.abspath(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        if sid_str in (probe.stdout or ""):
            _ACL_GRANTED.add(key)
            return True
        r = subprocess.run(
            ["icacls", os.path.abspath(path), "/grant", f"*{sid_str}:(OI)(CI){perm}", "/Q"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if r.returncode == 0:
            _ACL_GRANTED.add(key)
            return True
        logger.warning("AppContainer ACL 授权失败（%s）：%s", path, (r.stderr or r.stdout).strip()[:200])
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("AppContainer ACL 授权异常（%s）：%s", path, e)
        return False


def grant_toolchain_paths(paths: list[str]) -> bool:
    ok = True
    for p in paths:
        if p and os.path.exists(p):
            ok = ensure_acl(p, "RX") and ok
    return ok


def grant_workdir(workdir: str) -> bool:
    return ensure_acl(workdir, "F")


def build_env_block(env: dict[str, str]) -> ctypes.Array:
    """CREATE_UNICODE_ENVIRONMENT 要求的环境块（按变量名排序，结尾双 NUL）。

    必须包含 LOCALAPPDATA：AppContainer 进程需要它来定位容器包目录/临时目录。
    """
    merged = dict(env)
    if "LOCALAPPDATA" not in merged and os.environ.get("LOCALAPPDATA"):
        merged["LOCALAPPDATA"] = os.environ["LOCALAPPDATA"]
    items = sorted(
        ((str(k), str(v)) for k, v in merged.items() if k and "=" not in str(k)),
        key=lambda kv: kv[0].upper(),
    )
    text = "".join(f"{k}={v}\0" for k, v in items) + "\0"
    return ctypes.create_unicode_buffer(text)


def launch_isolated(
    cmdline: str,
    workdir: str,
    env: dict[str, str],
    out_fd: int,
    err_fd: int,
    job_handle: int | None = None,
    k32_params: tuple | None = None,
    timeout: float = 10.0,
    max_output_bytes: int = 64 * 1024 * 1024,
) -> dict:
    """在 AppContainer 内启动进程并等待结束。

    返回 dict：stdout_fd/err_fd 由调用方读取；exit_code、timed_out、error。
    进程创建后先赋入 Job Object 再恢复主线程（消除逃逸窗口）。
    """
    sid_info = appcontainer_sid()
    if not sid_info:
        return {"error": "沙箱隔离不可用：AppContainer 初始化失败"}
    sid_value = sid_info[0]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    k32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    k32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION)]
    k32.CreateProcessW.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    k32.ResumeThread.restype = wintypes.DWORD
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE

    attr_size = ctypes.c_size_t(0)
    k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
    attr_buf = ctypes.create_string_buffer(attr_size.value or 64)
    if not k32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
        return {"error": f"沙箱隔离初始化失败：InitializeProcThreadAttributeList err={ctypes.get_last_error()}"}
    sec = _SECURITY_CAPABILITIES()
    sec.AppContainerSid = ctypes.c_void_p(sid_value)
    sec.Capabilities = None
    sec.CapabilityCount = 0
    if not k32.UpdateProcThreadAttribute(
        attr_buf, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
        ctypes.byref(sec), ctypes.sizeof(sec), None, None,
    ):
        err = ctypes.get_last_error()
        k32.DeleteProcThreadAttributeList(attr_buf)
        return {"error": f"沙箱隔离初始化失败：UpdateProcThreadAttribute err={err}"}

    import msvcrt

    h_out = msvcrt.get_osfhandle(out_fd)
    h_err = msvcrt.get_osfhandle(err_fd)
    os.set_handle_inheritable(h_out, True)
    os.set_handle_inheritable(h_err, True)

    si = _STARTUPINFOEXW()
    si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
    si.StartupInfo.hStdInput = None
    si.StartupInfo.hStdOutput = h_out
    si.StartupInfo.hStdError = h_err
    si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

    cmdbuf = ctypes.create_unicode_buffer(cmdline)
    envblock = build_env_block(env)
    pi = _PROCESS_INFORMATION()
    flags = CREATE_NO_WINDOW | CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
    ok = k32.CreateProcessW(
        None, cmdbuf, None, None, True, flags,
        ctypes.cast(envblock, ctypes.c_void_p), workdir, ctypes.byref(si), ctypes.byref(pi),
    )
    k32.DeleteProcThreadAttributeList(attr_buf)
    if not ok:
        err = ctypes.get_last_error()
        return {"error": f"沙箱隔离启动失败：CreateProcessW err={err}"}

    # 赋入 Job Object（若调用方提供），失败不泄漏挂起进程
    job_assigned = False
    if job_handle is not None and k32_params is not None:
        try:
            job_assigned = bool(k32_params[0].AssignProcessToJobObject(job_handle, pi.hProcess))
        except Exception:  # noqa: BLE001
            job_assigned = False

    resumed = False
    for _ in range(5):
        if k32.ResumeThread(pi.hThread) != 0xFFFFFFFF:
            resumed = True
            break
        import time as _time
        _time.sleep(0.03)
    if not resumed:
        k32.TerminateProcess(pi.hProcess, 1)
        k32.CloseHandle(pi.hThread)
        k32.CloseHandle(pi.hProcess)
        return {"error": "沙箱隔离启动失败：恢复主线程失败"}

    timed_out = False
    flood_killed = False
    import time as _time

    deadline = _time.monotonic() + max(0.05, timeout)
    while True:
        remaining_ms = max(1, int((deadline - _time.monotonic()) * 1000))
        wait_res = k32.WaitForSingleObject(pi.hProcess, min(200, remaining_ms))
        if wait_res != 0x00000102:  # WAIT_TIMEOUT -> 继续轮询
            break
        try:
            size = os.fstat(out_fd).st_size + os.fstat(err_fd).st_size
        except OSError:
            size = 0
        if max_output_bytes and size > max_output_bytes:
            flood_killed = True
            break
        if _time.monotonic() >= deadline:
            timed_out = True
            break

    if timed_out or flood_killed:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pi.dwProcessId)],
                capture_output=True, timeout=5,
            )
        except Exception:  # noqa: BLE001
            pass
        k32.TerminateProcess(pi.hProcess, 1)
        k32.WaitForSingleObject(pi.hProcess, 3000)

    exit_code = wintypes.DWORD()
    k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
    k32.CloseHandle(pi.hThread)
    k32.CloseHandle(pi.hProcess)
    return {
        "exit_code": int(exit_code.value),
        "timed_out": timed_out,
        "flood_killed": flood_killed,
        "job_assigned": job_assigned,
        "error": None,
    }


def isolation_status() -> dict:
    """当前平台沙箱隔离能力（供 API/UI 与教学文件功能判断是否放行）。"""
    if not _IS_WINDOWS:
        return {
            "platform": sys.platform,
            "enforced": False,
            "network_isolated": False,
            "fs_isolated": False,
            "reason": "非 Windows 平台未启用 AppContainer 隔离",
        }
    sid = appcontainer_sid()
    return {
        "platform": "win32",
        "enforced": sid is not None,
        "network_isolated": sid is not None,
        "fs_isolated": sid is not None,
        "reason": "" if sid is not None else "AppContainer 初始化失败，沙箱拒绝运行",
    }
