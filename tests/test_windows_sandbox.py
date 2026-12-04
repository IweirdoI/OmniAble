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


def _run(sandbox: WindowsSandbox, code: str, cwd, identity=None, timeout: float = 30.0):
    identity = identity or sandbox.identity("test-default@1.0")
    process = sandbox.spawn(
        [str(sandbox.python_exe), "-S", "-I", "-c", code],
        cwd=cwd, identity=identity, timeout=timeout)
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
    identity = sandbox.identity("test-default@1.0")
    sandbox.grant_read(cwd, identity=identity, recursive=True)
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
    identity = sandbox.identity("test-default@1.0")
    sandbox.grant_read(cwd, identity=identity, recursive=True)
    code = ("import os; print('SECRET=' + str(os.environ.get('OMNIABLE_TEST_SECRET')));"
            " print('SYSTEMROOT=' + str(bool(os.environ.get('SYSTEMROOT'))))")
    rc, stdout, _stderr, _readback = _run(sandbox, code, cwd, identity)
    assert rc == 0
    assert "SECRET=None" in stdout
    assert "SYSTEMROOT=True" in stdout


def test_copied_runtime_has_no_site_packages(tmp_path) -> None:
    sandbox = _sandbox(tmp_path)
    assert not (sandbox.runtime_dir / "Lib" / "site-packages").exists()
    assert sandbox.python_exe.exists()


def _read_ownership(sandbox, identity, own, other):
    sandbox.grant_read(own, identity=identity, recursive=True)
    code = f'''
out = []
for label, target in (("own", {str(own / "secret.txt")!r}),
                      ("other", {str(other / "secret.txt")!r})):
    try:
        out.append(label + ":" + open(target, encoding="utf-8").read())
    except Exception as exc:
        out.append(label + ":DENIED:" + type(exc).__name__)
print("RESULT:" + "|".join(out))
'''
    rc, stdout, _stderr, _readback = _run(sandbox, code, own, identity)
    assert rc == 0
    line = next(item for item in stdout.splitlines() if item.startswith("RESULT:"))
    return dict(part.split(":", 1) for part in line[7:].split("|") if ":" in part)


def test_two_plugins_cannot_read_each_other(tmp_path) -> None:
    sandbox = _sandbox(tmp_path)
    alpha = tmp_path / "plugin-alpha"
    beta = tmp_path / "plugin-beta"
    for path, secret in ((alpha, "ALPHA"), (beta, "BETA")):
        path.mkdir()
        (path / "secret.txt").write_text(secret, encoding="utf-8")
    alpha_id = sandbox.identity("com.example.alpha@1.0")
    beta_id = sandbox.identity("com.example.beta@1.0")
    assert alpha_id.sid_text != beta_id.sid_text
    alpha_result = _read_ownership(sandbox, alpha_id, alpha, beta)
    beta_result = _read_ownership(sandbox, beta_id, beta, alpha)
    assert alpha_result["own"] == "ALPHA"
    assert alpha_result["other"] == "DENIED:PermissionError"
    assert beta_result["own"] == "BETA"
    assert beta_result["other"] == "DENIED:PermissionError"


def test_two_versions_of_one_plugin_are_isolated(tmp_path) -> None:
    sandbox = _sandbox(tmp_path)
    v1 = tmp_path / "multi-v1"
    v2 = tmp_path / "multi-v2"
    for path, secret in ((v1, "VERSION-ONE"), (v2, "VERSION-TWO")):
        path.mkdir()
        (path / "secret.txt").write_text(secret, encoding="utf-8")
    v1_id = sandbox.identity("com.example.multi@1.0")
    v2_id = sandbox.identity("com.example.multi@2.0")
    assert v1_id.sid_text != v2_id.sid_text
    v1_result = _read_ownership(sandbox, v1_id, v1, v2)
    v2_result = _read_ownership(sandbox, v2_id, v2, v1)
    assert v1_result["own"] == "VERSION-ONE"
    assert v1_result["other"] == "DENIED:PermissionError"
    assert v2_result["own"] == "VERSION-TWO"
    assert v2_result["other"] == "DENIED:PermissionError"


def test_desktop_host_enables_isolated_execution(monkeypatch) -> None:
    """桌面宿主（api.server）在隔离可用时打开插件执行，而不是保持关闭。"""
    monkeypatch.delenv("AGENT_DISABLE_PLUGIN_EXECUTION", raising=False)
    import api.server as server
    assert server.plugin_host._allow_trusted_python is True  # noqa: SLF001
    # 未安装时状态接口仍区分“已启用”与“可执行”。
    assert server.plugin_host.list_installed() == [] or all(
        "executable" in item for item in server.plugin_host.list_installed())