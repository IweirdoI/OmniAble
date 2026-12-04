"""TASK-024 host-level Windows isolation regression.

These tests only run on Windows. They exercise the real AppContainer token and
Job Object, not the Python-level AST/rewrite layer: a copied runtime is spawned
with no capabilities, then the child tries to read outside its plugin directory,
open a socket, start a process and write a file.
"""
from __future__ import annotations

import sys

import pytest

from src.agent.windows_sandbox import WindowsSandbox, query_job_limits

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="AppContainer 仅 Windows")


def _sandbox(tmp_path) -> WindowsSandbox:
    sandbox = WindowsSandbox(project_root=tmp_path)
    sandbox.prepare()
    return sandbox


def _run(sandbox: WindowsSandbox, code: str, cwd, timeout: float = 30.0):
    process = sandbox.spawn(
        [str(sandbox.python_exe), "-S", "-I", "-c", code],
        cwd=cwd, timeout=timeout)
    readback = query_job_limits(process._job_handle)  # noqa: SLF001 —— 内核回读
    try:
        raw, err = process.communicate(timeout=timeout)
    finally:
        process.close()
    return process.returncode, raw.decode("utf-8", errors="replace"), err, readback


def test_appcontainer_blocks_file_network_child_and_write(tmp_path) -> None:
    sandbox = _sandbox(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    sandbox.grant_read(cwd, recursive=True)
    secret = tmp_path / "outside.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    code = f'''
import socket, subprocess, sys
out = []
try:
    open({str(secret)!r}, encoding="utf-8").read()
    out.append("file:READ")
except Exception as exc:
    out.append("file:DENIED:" + type(exc).__name__)
try:
    with socket.create_connection(("1.1.1.1", 53), timeout=2):
        out.append("network:CONNECTED")
except Exception as exc:
    out.append("network:DENIED:" + type(exc).__name__)
try:
    subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, timeout=5)
    out.append("child:STARTED")
except Exception as exc:
    out.append("child:DENIED:" + type(exc).__name__)
try:
    open("write.txt", "w", encoding="utf-8").write("x")
    out.append("write:WROTE")
except Exception as exc:
    out.append("write:DENIED:" + type(exc).__name__)
print("RESULT:" + "|".join(out))
print("ALIVE")
'''
    rc, stdout, _stderr, readback = _run(sandbox, code, cwd)
    assert rc == 0
    assert "ALIVE" in stdout
    assert "file:DENIED:PermissionError" in stdout
    assert "network:DENIED:PermissionError" in stdout
    assert "child:DENIED:" in stdout
    assert "write:DENIED:PermissionError" in stdout
    # 内核回读：KILL_ON_CLOSE + ACTIVE_PROCESS=1 + UI 掩码
    assert readback["limit_flags"] & 0x2000
    assert readback["limit_flags"] & 0x0008
    assert readback["active_limit"] == 1
    assert readback["ui"] == 0xBE


def test_sandbox_env_does_not_inherit_host_secrets(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OMNIABLE_TEST_SECRET", "never-pass-me")
    sandbox = _sandbox(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    sandbox.grant_read(cwd, recursive=True)
    code = ("import os; print('SECRET=' + str(os.environ.get('OMNIABLE_TEST_SECRET')));"
            " print('SYSTEMROOT=' + str(bool(os.environ.get('SYSTEMROOT'))))")
    rc, stdout, _stderr, _readback = _run(sandbox, code, cwd)
    assert rc == 0
    assert "SECRET=None" in stdout
    assert "SYSTEMROOT=True" in stdout


def test_copied_runtime_has_no_site_packages(tmp_path) -> None:
    sandbox = _sandbox(tmp_path)
    assert not (sandbox.runtime_dir / "Lib" / "site-packages").exists()
    assert sandbox.python_exe.exists()


def test_desktop_host_enables_isolated_execution(monkeypatch) -> None:
    """桌面宿主（api.server）在隔离可用时打开插件执行，而不是保持关闭。"""
    monkeypatch.delenv("AGENT_DISABLE_PLUGIN_EXECUTION", raising=False)
    import api.server as server
    assert server.plugin_host._allow_trusted_python is True  # noqa: SLF001
    # 未安装时状态接口仍区分“已启用”与“可执行”。
    assert server.plugin_host.list_installed() == [] or all(
        "executable" in item for item in server.plugin_host.list_installed())