"""Windows 宿主级插件隔离（TASK-024 / Issue #32）。

TASK-024 复核要求：文件、网络和子进程不能只靠 Python 层 AST/猴子补丁，
必须由宿主（内核）强制。本模块用 Windows **AppContainer + Job Object**
提供三层强制边界：

- 文件：AppContainer 令牌只读取显式授予的运行时/插件目录；越界读取、
  写入均被内核拒绝（PermissionError）。
- 网络：AppContainer 不授予 internetClient 能力，socket 连接被拒绝。
- 子进程：Job Object 设 ``JOB_OBJECT_LIMIT_ACTIVE_PROCESS=1``，插件进程
  创建的任何子进程都失败（OSError）；``KILL_ON_CLOSE`` 保证超时/崩溃
  只终止插件。
- 界面：沿用 TASK-024 的 UI 限制掩码（剪贴板/系统参数/退窗等）。

插件代码仍在独立 Python 工作进程中执行；AppContainer 令牌在
``CreateProcess`` 时通过 ``PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES``
绑定，不是执行后的降级。运行时使用**独立复制**的 Python 标准库
（``data/plugin_runtime``，约 32MB），避免把 AppContainer SID 授予
系统 Python 安装目录；复制目录在创建 ACL 后写入，子文件自动继承只读
权限。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from ctypes import wintypes as wt
from pathlib import Path
from typing import Any

from src.common.data_paths import resolve_data_path

APP_CONTAINER_NAME = "OmniAble.PluginHost"
ALL_APPLICATION_PACKAGES = "S-1-15-2-1"
RUNTIME_DIR = "data/plugin_runtime"
_MARKER = ".prepared.json"
_JOB_LIMIT_KILL_ON_CLOSE = 0x2000
_JOB_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_UILIMIT_READCLIPBOARD = 0x00000002
_JOB_UILIMIT_WRITECLIPBOARD = 0x00000004
_JOB_UILIMIT_SYSTEMPARAMETERS = 0x00000008
_JOB_UILIMIT_DISPLAYSETTINGS = 0x00000010
_JOB_UILIMIT_GLOBALATOMS = 0x00000020
_JOB_UILIMIT_EXITWINDOWS = 0x00000080
_UI_MASK = (_JOB_UILIMIT_READCLIPBOARD | _JOB_UILIMIT_WRITECLIPBOARD
            | _JOB_UILIMIT_SYSTEMPARAMETERS | _JOB_UILIMIT_DISPLAYSETTINGS
            | _JOB_UILIMIT_GLOBALATOMS | _JOB_UILIMIT_EXITWINDOWS)
_PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_SUSPENDED = 0x00000004
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x102

# 传给插件的环境：只保留 Windows/Python 启动必需的公开变量，绝不继承
# 宿主进程的 API key、代理凭据等敏感环境。
_ENV_WHITELIST = (
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP",
    "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
)


class IsolationUnavailable(RuntimeError):
    """宿主级隔离无法建立（不降级为纯 Python 约束）。"""


def is_supported() -> bool:
    """当前平台是否具备 AppContainer + Job 的宿主级隔离。"""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.userenv)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Win32 结构
# ---------------------------------------------------------------------------

class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wt.BOOL)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD),
        ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
        ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE),
        ("hStdError", wt.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
                ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", ctypes.c_void_p),
                ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
                ("CapabilityCount", wt.DWORD), ("Reserved", wt.DWORD)]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _BASIC_LIMIT_INFO(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD), ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD),
    ]


class _EXTENDED_LIMIT_INFO(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BASIC_LIMIT_INFO), ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


# ---------------------------------------------------------------------------
# AppContainer profile / ACL
# ---------------------------------------------------------------------------

def _create_profile(name: str = APP_CONTAINER_NAME) -> tuple[int, str]:
    """创建或复用 AppContainer profile，返回 (SID 指针, SID 字符串)。"""
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    psid = ctypes.c_void_p()
    userenv.CreateAppContainerProfile.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p)]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    hr = userenv.CreateAppContainerProfile(name, "OmniAble plugin host", "isolated plugin runtime",
                                           None, 0, ctypes.byref(psid))
    if (hr & 0xFFFFFFFF) == 0x800700B7:  # ERROR_ALREADY_EXISTS
        userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
            wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
        hr = userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(psid))
    if hr != 0:
        raise IsolationUnavailable(f"创建 AppContainer 失败（HRESULT={hr & 0xFFFFFFFF:#x}）")
    sid_text = wt.LPWSTR()
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p,
                                              ctypes.POINTER(wt.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wt.BOOL
    if not advapi.ConvertSidToStringSidW(psid, ctypes.byref(sid_text)):
        raise IsolationUnavailable("AppContainer SID 无法转换为字符串")
    return int(psid.value), sid_text.value


def _grant(path: Path, sid_text: str, *, recursive: bool = False) -> None:
    """用 icacls 给 AppContainer SID 只读+执行权限（不授予写）。"""
    if not path.exists():
        return
    if path.is_dir():
        spec = f"*{sid_text}:(OI)(CI)(RX)"
    else:
        spec = f"*{sid_text}:(RX)"
    command = ["icacls", str(path), "/grant", spec, "/Q", "/C"]
    if recursive and path.is_dir():
        command.append("/T")
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise IsolationUnavailable(
            f"无法授予 AppContainer 读取权限：{path}（{result.stderr.strip()[:200]}）")


def _copy_runtime(source: Path, target: Path) -> None:
    """复制最小 Python 运行时；目标为空目录。"""
    for name in ("python.exe", "python3.dll", "python312.dll", "python311.dll",
                 "python310.dll", "vcruntime140.dll", "vcruntime140_1.dll",
                 "python312.zip", "python311.zip", "python310.zip"):
        candidate = source / name
        if candidate.exists():
            shutil.copy2(candidate, target / name)
    if not (target / "python.exe").exists():
        raise IsolationUnavailable("当前 Python 安装缺少 python.exe")
    dlls = source / "DLLs"
    if dlls.exists():
        shutil.copytree(dlls, target / "DLLs")
    lib = source / "Lib"
    if lib.exists():
        shutil.copytree(
            lib, target / "Lib",
            ignore=shutil.ignore_patterns(
                "site-packages", "test", "tests", "tkinter", "idlelib",
                "ensurepip", "venv", "turtledemo", "pydoc_data", "__pycache__"))
    if not (target / "Lib").exists() and not (target / "python312.zip").exists():
        raise IsolationUnavailable("当前 Python 安装缺少标准库（Lib 或 python3xx.zip）")


def query_job_limits(job: int) -> dict[str, int]:
    """内核回读 Job 限制（探针/测试断言用）。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.QueryInformationJobObject.argtypes = [
        wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    kernel32.QueryInformationJobObject.restype = wt.BOOL
    info = _EXTENDED_LIMIT_INFO()
    got = wt.DWORD(0)
    if not kernel32.QueryInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(_EXTENDED_LIMIT_INFO),
            ctypes.byref(got)):
        return {}
    ui = wt.DWORD(0)
    if not kernel32.QueryInformationJobObject(
            job, 4, ctypes.byref(ui), ctypes.sizeof(ui), ctypes.byref(got)):
        ui.value = 0
    return {"limit_flags": info.BasicLimitInformation.LimitFlags,
            "active_limit": info.BasicLimitInformation.ActiveProcessLimit,
            "ui": ui.value}


# ---------------------------------------------------------------------------
# 隔离宿主
# ---------------------------------------------------------------------------

class AppContainerProcess:
    """CreateProcess 工作进程的最小 Popen 兼容封装。"""

    def __init__(self, command: list[str], cwd: str, env: dict[str, str],
                 sid: int, *, timeout: float = 10.0) -> None:
        self.args = command
        self._lock = threading.Lock()
        self._closed = False
        self._stdout = b""
        self._stderr = b""
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure()
        self._open(command, cwd, env, sid)
        self._start_readers()

    def _configure(self) -> None:
        k = self._kernel32
        k.CreatePipe.argtypes = [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE),
                                 ctypes.POINTER(_SECURITY_ATTRIBUTES), wt.DWORD]
        k.CreatePipe.restype = wt.BOOL
        k.SetHandleInformation.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD]
        k.SetHandleInformation.restype = wt.BOOL
        k.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t)]
        k.InitializeProcThreadAttributeList.restype = wt.BOOL
        k.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p,
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        k.UpdateProcThreadAttribute.restype = wt.BOOL
        k.CreateProcessW.argtypes = [
            wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL,
            wt.DWORD, ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p,
            ctypes.POINTER(_PROCESS_INFORMATION)]
        k.CreateProcessW.restype = wt.BOOL
        k.ResumeThread.argtypes = [wt.HANDLE]
        k.ResumeThread.restype = wt.DWORD
        k.CloseHandle.argtypes = [wt.HANDLE]
        k.CloseHandle.restype = wt.BOOL
        k.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        k.WaitForSingleObject.restype = wt.DWORD
        k.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        k.GetExitCodeProcess.restype = wt.BOOL
        k.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        k.TerminateProcess.restype = wt.BOOL
        k.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                                ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.WriteFile.restype = wt.BOOL
        k.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                               ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        k.ReadFile.restype = wt.BOOL
        k.CreateJobObjectW.argtypes = [wt.LPCWSTR, ctypes.c_void_p]
        k.CreateJobObjectW.restype = wt.HANDLE
        k.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int,
                                              ctypes.c_void_p, wt.DWORD]
        k.SetInformationJobObject.restype = wt.BOOL
        k.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        k.AssignProcessToJobObject.restype = wt.BOOL

    def _pipe(self) -> tuple[wt.HANDLE, wt.HANDLE]:
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        read, write = wt.HANDLE(), wt.HANDLE()
        if not self._kernel32.CreatePipe(
                ctypes.byref(read), ctypes.byref(write), ctypes.byref(sa), 0):
            raise IsolationUnavailable(f"CreatePipe 失败（{ctypes.get_last_error()}）")
        return read, write

    def _job(self) -> int:
        k = self._kernel32
        job = k.CreateJobObjectW(None, None)
        if not job:
            raise IsolationUnavailable(f"CreateJobObject 失败（{ctypes.get_last_error()}）")
        info = _EXTENDED_LIMIT_INFO()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_LIMIT_KILL_ON_CLOSE | _JOB_LIMIT_ACTIVE_PROCESS)
        info.BasicLimitInformation.ActiveProcessLimit = 1
        if not k.SetInformationJobObject(job, 9, ctypes.byref(info),
                                         ctypes.sizeof(_EXTENDED_LIMIT_INFO)):
            k.CloseHandle(job)
            raise IsolationUnavailable(f"SetInformationJobObject 失败（{ctypes.get_last_error()}）")
        ui = wt.DWORD(_UI_MASK)
        if not k.SetInformationJobObject(job, 4, ctypes.byref(ui), ctypes.sizeof(ui)):
            k.CloseHandle(job)
            raise IsolationUnavailable(f"设置 UI 限制失败（{ctypes.get_last_error()}）")
        return int(job)

    def _open(self, command: list[str], cwd: str, env: dict[str, str], sid: int) -> None:
        k = self._kernel32
        self._stdin_r, self._stdin_w = self._pipe()
        self._stdout_r, self._stdout_w = self._pipe()
        self._stderr_r, self._stderr_w = self._pipe()
        for handle in (self._stdin_w, self._stdout_r, self._stderr_r):
            k.SetHandleInformation(handle, _HANDLE_FLAG_INHERIT, 0)
        size = ctypes.c_size_t()
        k.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attr_buffer = ctypes.create_string_buffer(size.value)
        if not k.InitializeProcThreadAttributeList(attr_buffer, 1, 0, ctypes.byref(size)):
            raise IsolationUnavailable(f"初始化进程属性失败（{ctypes.get_last_error()}）")
        capabilities = _SECURITY_CAPABILITIES(sid, None, 0, 0)
        if not k.UpdateProcThreadAttribute(
                attr_buffer, 0, _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                ctypes.byref(capabilities), ctypes.sizeof(capabilities), None, None):
            raise IsolationUnavailable(f"绑定 AppContainer 令牌失败（{ctypes.get_last_error()}）")
        startup = _STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        startup.lpAttributeList = ctypes.addressof(attr_buffer)
        startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = self._stdin_r
        startup.StartupInfo.hStdOutput = self._stdout_w
        startup.StartupInfo.hStdError = self._stderr_w
        cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
        block = "\0".join(f"{key}={value}" for key, value in sorted(
            env.items(), key=lambda item: item[0].upper())) + "\0\0"
        env_block = ctypes.create_unicode_buffer(block)
        info = _PROCESS_INFORMATION()
        flags = (_EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT
                 | _CREATE_SUSPENDED)
        ok = k.CreateProcessW(
            command[0], cmdline, None, None, True, flags,
            ctypes.c_void_p(ctypes.addressof(env_block)), cwd,
            ctypes.byref(startup.StartupInfo), ctypes.byref(info))
        for handle in (self._stdin_r, self._stdout_w, self._stderr_w):
            k.CloseHandle(handle)
        if not ok:
            raise IsolationUnavailable(f"CreateProcess 失败（{ctypes.get_last_error()}）")
        self._process = info.hProcess
        self._thread = info.hThread
        self.pid = int(info.dwProcessId)
        try:
            self._job_handle = self._job()
            if not k.AssignProcessToJobObject(self._job_handle, self._process):
                raise IsolationUnavailable(f"绑定 Job Object 失败（{ctypes.get_last_error()}）")
        except Exception:
            k.TerminateProcess(self._process, 1)
            k.CloseHandle(self._process)
            k.CloseHandle(self._thread)
            raise
        k.ResumeThread(self._thread)
        k.CloseHandle(self._thread)
        self._thread = None

    def _read(self, handle: wt.HANDLE) -> bytes:
        chunks = []
        buffer = ctypes.create_string_buffer(65536)
        count = wt.DWORD()
        while self._kernel32.ReadFile(
                handle, buffer, len(buffer), ctypes.byref(count), None):
            if not count.value:
                break
            chunks.append(buffer.raw[:count.value])
        return b"".join(chunks)

    def _start_readers(self) -> None:
        def reader(handle, name: str) -> None:
            try:
                data = self._read(handle)
            except Exception:  # noqa: BLE001
                data = b""
            setattr(self, name, data)
        self._stdout_thread = threading.Thread(
            target=reader, args=(self._stdout_r, "_stdout"), daemon=True)
        self._stderr_thread = threading.Thread(
            target=reader, args=(self._stderr_r, "_stderr"), daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def communicate(self, input: bytes | None = None,
                    timeout: float | None = None) -> tuple[bytes, bytes]:
        with self._lock:
            if not self._closed:
                if input:
                    written = wt.DWORD()
                    try:
                        self._kernel32.WriteFile(
                            self._stdin_w, input, len(input), ctypes.byref(written), None)
                    except Exception:  # noqa: BLE001
                        pass
                self._kernel32.CloseHandle(self._stdin_w)
                self._stdin_w = None
                milliseconds = 0xFFFFFFFF if timeout is None else max(1, int(timeout * 1000))
                wait = self._kernel32.WaitForSingleObject(self._process, milliseconds)
                timed_out = wait == _WAIT_TIMEOUT
                if timed_out:
                    self._kernel32.TerminateProcess(self._process, 1)
                    self._kernel32.WaitForSingleObject(self._process, 5000)
                code = wt.DWORD(0)
                self._kernel32.GetExitCodeProcess(self._process, ctypes.byref(code))
                self.returncode = int(code.value)
                for thread in (self._stdout_thread, self._stderr_thread):
                    if thread is not None:
                        thread.join(5)
                self._close_handles()
                self._closed = True
                if timed_out:
                    raise subprocess.TimeoutExpired(self.args, timeout or 0)
            return self._stdout, self._stderr

    def poll(self) -> int | None:
        if self._closed:
            return self.returncode
        wait = self._kernel32.WaitForSingleObject(self._process, 0)
        if wait != _WAIT_OBJECT_0:
            return None
        code = wt.DWORD(0)
        self._kernel32.GetExitCodeProcess(self._process, ctypes.byref(code))
        self.returncode = int(code.value)
        return self.returncode

    def kill(self) -> None:
        if not self._closed:
            self._kernel32.TerminateProcess(self._process, 1)

    def _close_handles(self) -> None:
        k = self._kernel32
        for name in ("_stdout_r", "_stderr_r", "_stdin_w", "_process", "_job_handle"):
            handle = getattr(self, name, None)
            if handle:
                k.CloseHandle(handle)
                setattr(self, name, None)

    def close(self) -> None:
        if not self._closed:
            if self.poll() is None:
                self.kill()
            self._close_handles()
            self._closed = True


class SandboxIdentity:
    """一个插件/版本专属的 AppContainer 身份。"""

    def __init__(self, key: str, name: str, sid: int, sid_text: str) -> None:
        self.key = key
        self.name = name
        self.sid = sid
        self.sid_text = sid_text


class WindowsSandbox:
    """创建 AppContainer 运行时并派发受限进程。"""

    def __init__(self, *, project_root: str | Path | None = None) -> None:
        if sys.platform != "win32":
            raise IsolationUnavailable("AppContainer 仅适用于 Windows")
        self.project_root = Path(project_root) if project_root else Path.cwd()
        runtime = Path(os.getenv("OS_AGENT_PLUGIN_RUNTIME_DIR", "").strip() or RUNTIME_DIR)
        if not runtime.is_absolute():
            runtime = resolve_data_path(runtime)
            if not runtime.is_absolute():
                runtime = self.project_root / runtime
        self.runtime_dir = runtime
        self._lock = threading.Lock()
        self._identity_lock = threading.Lock()
        self._identities: dict[str, SandboxIdentity] = {}
        self._prepared = False
        self._granted: set[str] = set()

    @property
    def python_exe(self) -> Path:
        return self.runtime_dir / "python.exe"

    def identity(self, key: str) -> SandboxIdentity:
        """按执行身份（插件 ID + 版本等）创建独立 AppContainer profile。

        固定 seed 生成稳定 profile 名；不同插件/版本得到不同 SID。这样授予
        某个插件目录的 ACL 不会让另一个插件获得读权限。
        """
        with self._identity_lock:
            cached = self._identities.get(key)
            if cached is not None:
                return cached
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
            name = f"OmniAble.Plugin.{digest}"
            sid, sid_text = _create_profile(name)
            identity = SandboxIdentity(key, name, sid, sid_text)
            self._identities[key] = identity
            return identity

    def identity_for_plugin(self, plugin_id: str, version: str) -> SandboxIdentity:
        return self.identity(f"{plugin_id}@{version}")

    def prepare(self) -> None:
        """复制标准库运行时并授予 AppContainer 只读权限（幂等）。"""
        with self._lock:
            if self._prepared:
                return
            marker = self.runtime_dir / _MARKER
            if marker.exists() and self.python_exe.exists():
                try:
                    data = json.loads(marker.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = {}
                if data.get("runtime_acl") == ALL_APPLICATION_PACKAGES and data.get("source") == sys.base_prefix:
                    self._prepared = True
                    return
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            # 运行时是共享只读标准库，不含插件数据：授予所有 AppContainer
            # 包读取，避免每新增一个插件身份都要递归刷新整棵运行时 ACL。
            # 插件目录仍只授予该插件/版本自己的 SID。
            if self.python_exe.exists():
                _grant(self.runtime_dir, ALL_APPLICATION_PACKAGES, recursive=True)
            else:
                _grant(self.runtime_dir, ALL_APPLICATION_PACKAGES)
            if not self.python_exe.exists():
                staging = self.runtime_dir / f".build-{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir()
                _grant(staging, ALL_APPLICATION_PACKAGES)
                try:
                    _copy_runtime(Path(sys.base_prefix), staging)
                    for item in staging.iterdir():
                        shutil.move(str(item), str(self.runtime_dir / item.name))
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
            (self.runtime_dir / _MARKER).write_text(json.dumps({
                "runtime_acl": ALL_APPLICATION_PACKAGES, "source": sys.base_prefix,
                "prepared_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
            }, ensure_ascii=False), encoding="utf-8")
            self._prepared = True

    def grant_read(self, path: str | Path, *, identity: SandboxIdentity,
                   recursive: bool = False) -> None:
        """授予指定执行身份只读权限；同一路径/身份只执行一次。"""
        target = Path(path).resolve()
        key = f"{target}|{identity.sid_text}|{recursive}"
        if key in self._granted:
            return
        _grant(target, identity.sid_text, recursive=recursive)
        self._granted.add(key)

    def spawn(self, command: list[str], *, cwd: str | Path,
              identity: SandboxIdentity, timeout: float = 10.0) -> AppContainerProcess:
        self.prepare()
        env = {key: os.environ[key] for key in _ENV_WHITELIST if key in os.environ}
        env["PATH"] = str(self.runtime_dir)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return AppContainerProcess(command, str(Path(cwd).resolve()), env,
                                   identity.sid, timeout=timeout)

    def desktop_command(self, runner: str | Path) -> list[str]:
        """隔离运行时执行 Python 工作进程的命令行。"""
        self.prepare()
        return [str(self.python_exe), "-S", "-I", str(Path(runner).resolve())]


_SANDBOX: WindowsSandbox | None = None
_SANDBOX_LOCK = threading.Lock()


def get_sandbox(*, project_root: str | Path | None = None) -> WindowsSandbox:
    global _SANDBOX
    with _SANDBOX_LOCK:
        if _SANDBOX is None:
            _SANDBOX = WindowsSandbox(project_root=project_root)
        return _SANDBOX