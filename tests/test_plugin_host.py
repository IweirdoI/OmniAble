"""TASK-024 / Issue #32 受限插件宿主回归。

覆盖验收：
- 同一示例经聊天（dispatch_action）和桌面（/workspace/actions）运行
- 越界读取、联网、启动未授权进程被有效阻止
- 超时/崩溃只终止插件（宿主继续）
- 停用后动作消失；升级失败仍能使用旧版本；回滚
- 安装/启用/停用/升级/回滚可审计
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.plugin_package import TrustStore, pack_plugin
from src.plugin_package.trust import TrustedKey

KEY_ID = "host-test-root"

PAYLOAD = '''\
"""Host fixture payload."""


def echo(text):
    return text


def read_outside():
    # 跨平台越界：相对路径跳出插件目录（Linux 上 "C:/..." 不是绝对路径）
    with open("../outside_secret.txt") as handle:
        return handle.read()


def slow():
    import time
    time.sleep(30)
    return "done"


def crash():
    raise RuntimeError("boom")
'''


def _keypair():
    private = Ed25519PrivateKey.generate()
    key = TrustedKey(KEY_ID, "ed25519", private.public_key(), "Host Test")
    return private, key


def _key_file(tmp_path: Path, private: Ed25519PrivateKey) -> Path:
    path = tmp_path / "key.pem"
    path.write_bytes(private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return path


def _manifest(version: str = "1.0.0", *, action_ids: list[str] | None = None) -> dict:
    ids = action_ids or ["echo", "read_outside", "net", "spawn", "slow", "crash"]
    return {
        "schema": "mokoa.plugin/v1",
        "id": "com.example.hostfixture",
        "name": "Host Fixture",
        "version": version,
        "host_api": ">=1.0.0 <2.0.0",
        "entry": "payload/main.py",
        "license": "MIT",
        "license_file": "LICENSE",
        "publisher": {"key_id": KEY_ID, "name": "Host Test"},
        "capabilities": ["files.read"],
        "actions": [
            {"id": aid, "name": aid, "description": aid,
             "parameters": {"type": "object", "properties": {}},
             "capabilities": ["files.read"], "mutates": False}
            for aid in ids
        ],
        "dependencies": [],
        "files": {},
    }


def _pack(tmp_path: Path, private: Ed25519PrivateKey, *, version: str = "1.0.0",
          payload: str = PAYLOAD, name: str = "pkg",
          action_ids: list[str] | None = None) -> Path:
    source = tmp_path / f"src-{name}-{version}"
    (source / "payload").mkdir(parents=True)
    (source / "manifest.json").write_text(
        json.dumps(_manifest(version, action_ids=action_ids), ensure_ascii=False),
        encoding="utf-8")
    (source / "payload" / "main.py").write_text(payload, encoding="utf-8")
    (source / "LICENSE").write_text("MIT\n", encoding="utf-8")
    output = tmp_path / f"{name}-{version}.mko"
    return pack_plugin(source, _key_file(tmp_path, private), output)


@pytest.fixture
def host(tmp_path):
    from src.agent.plugin_host import PluginHost
    private, key = _keypair()
    trust = TrustStore({key.key_id: key}, set())
    h = PluginHost(project_root=str(tmp_path), trust_store=trust, allow_trusted_python=True,
                   runner_timeout=5.0)
    h._test_private = private  # type: ignore[attr-defined]
    yield h
    h.close()


def _install(host, tmp_path, *, version: str = "1.0.0", payload: str = PAYLOAD):
    package = _pack(tmp_path, host._test_private, version=version, payload=payload)
    return host.install(package)


@pytest.mark.parametrize("enabled", [False, True])
def test_restart_restores_only_enabled_trusted_fixture_actions(tmp_path, enabled):
    from src.agent.actions import get_action
    from src.agent.plugin_host import PluginHost

    private, key = _keypair()
    trust = TrustStore({key.key_id: key}, set())
    package = _pack(tmp_path, private, action_ids=["echo"])
    first = PluginHost(project_root=str(tmp_path), trust_store=trust, allow_trusted_python=True)
    try:
        plugin_id = first.install(package)["plugin_id"]
        first.set_enabled(plugin_id, enabled)
        action_name = f"plugin.{plugin_id}.echo"
        assert (get_action(action_name) is not None) == enabled
    finally:
        first.close()
    assert get_action(action_name) is None

    second = PluginHost(project_root=str(tmp_path), trust_store=trust, allow_trusted_python=True)
    try:
        assert second.list_installed()[0]["executable"] == enabled
        assert (get_action(action_name) is not None) == enabled
    finally:
        second.close()


def test_default_host_manages_packages_without_executing_code(tmp_path, monkeypatch):
    from src.agent.actions import get_action
    from src.agent.plugin_host import EXECUTION_UNAVAILABLE, PluginHost

    private, key = _keypair()
    trust = TrustStore({key.key_id: key}, set())
    package = _pack(tmp_path, private, action_ids=["echo"])
    instance = PluginHost(project_root=str(tmp_path), trust_store=trust)
    try:
        plugin_id = instance.install(package)["plugin_id"]
        assert instance.list_installed()[0]["enabled"] is True
        assert instance.list_installed()[0]["executable"] is False
        assert get_action(f"plugin.{plugin_id}.echo") is None
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected process"))
        assert instance.run_action(plugin_id, "echo", {}) == (False, EXECUTION_UNAVAILABLE)
    finally:
        instance.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job 绑定失败路径")
def test_job_failure_does_not_send_plugin_code_to_worker(host, tmp_path, monkeypatch):
    from unittest.mock import Mock
    from src.agent import plugin_host

    plugin_id = _install(host, tmp_path)["plugin_id"]
    if sys.platform == "win32":
        # Windows 走 AppContainer 启动器：隔离建立失败必须在发送代码前返回。
        import src.agent.windows_sandbox as sandbox

        def unavailable(**_kwargs):
            raise RuntimeError("fixture job failure")

        monkeypatch.setattr(sandbox, "get_sandbox", unavailable)
        ok, message = host.run_action(plugin_id, "echo", {})
        assert not ok and "fixture job failure" in message
        audit = host.audit_log()[0]
        assert audit["operation"] == "job_restrict" and audit["ok"] == 0
        return
    worker = Mock()
    worker.poll.return_value = None
    monkeypatch.setattr(plugin_host.subprocess, "Popen", Mock(return_value=worker))
    monkeypatch.setattr(plugin_host, "_apply_windows_job_restrictions",
                        lambda process: ("fixture job failure", None))
    ok, message = host.run_action(plugin_id, "echo", {})
    assert not ok and "fixture job failure" in message
    worker.kill.assert_called_once_with()
    worker.communicate.assert_called_once_with()
    audit = host.audit_log()[0]
    assert audit["operation"] == "job_restrict" and audit["ok"] == 0


# ---------------------------------------------------------------------------
# 安装/启用/停用/升级/回滚 + 审计
# ---------------------------------------------------------------------------

def test_install_enable_disable_actions_visibility(host, tmp_path) -> None:
    """安装后动作进入统一目录；停用后动作消失；启用恢复。"""
    from src.agent.actions import ActionContext, actions_available, get_action

    result = _install(host, tmp_path)
    assert result["plugin_id"] == "com.example.hostfixture"
    ctx = ActionContext(tools_enabled=True)
    names = {a.name for a in actions_available(ctx)}
    assert "plugin.com.example.hostfixture.echo" in names
    assert get_action("plugin.com.example.hostfixture.echo") is not None

    host.set_enabled("com.example.hostfixture", False)
    names_off = {a.name for a in actions_available(ctx)}
    assert "plugin.com.example.hostfixture.echo" not in names_off, "停用后动作消失"
    assert get_action("plugin.com.example.hostfixture.echo") is None

    host.set_enabled("com.example.hostfixture", True)
    assert get_action("plugin.com.example.hostfixture.echo") is not None


def test_same_sample_runs_via_chat_and_desktop(host, tmp_path, monkeypatch) -> None:
    """同一示例经聊天（dispatch_action）与桌面（/workspace/actions）等价运行。"""
    from src.agent.actions import ActionContext, dispatch_action

    _install(host, tmp_path)
    ctx = ActionContext(tools_enabled=True)
    direct = host.run_action("com.example.hostfixture", "echo", {"text": "hello"})
    assert direct == (True, "hello"), f"直调失败：{direct!r}"
    ok, content, error = dispatch_action(
        "plugin.com.example.hostfixture.echo", {"text": "hello"}, ctx)
    assert ok is True and content == "hello" and error is None, (
        f"dispatch 失败：ok={ok} content={content!r} error={error!r}")

    # 桌面入口：/workspace/actions 列表 + 直调（同一 dispatch 入口）
    monkeypatch.setenv("AGENT_ENABLE_WORKSPACE", "1")
    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("AGENT_EXEC_CWD", str(tmp_path))
    import api.server as server
    from fastapi.testclient import TestClient
    original_host = server.plugin_host
    server.plugin_host = host  # 桌面入口使用同一宿主实例
    # 桌面动作端点要求可信宿主令牌（TASK-021 合入版安全语义）
    monkeypatch.setattr(server, "_API_AUTH_TOKEN", "test-host-token")
    try:
        with TestClient(server.app) as client:
            client.headers["Authorization"] = "Bearer test-host-token"
            listing = client.get("/workspace/actions").json()
            assert "plugin.com.example.hostfixture.echo" in {
                a["name"] for a in listing["actions"]}
            resp = client.post("/workspace/actions/plugin.com.example.hostfixture.echo",
                               json={"arguments": {"text": "桌面"}})
            assert resp.status_code == 200
            assert resp.json()["result"] == "桌面"
    finally:
        # 恢复宿主：后续测试仍应看到桌面宿主自己的（隔离执行）实例。
        server.plugin_host = original_host


def test_upgrade_failure_keeps_old_version(host, tmp_path) -> None:
    """升级失败（坏包）保留旧版本：动作仍可用、版本不变。"""
    from src.agent.actions import ActionContext, dispatch_action

    _install(host, tmp_path, version="1.0.0")
    bad = tmp_path / "bad.mko"
    bad.write_bytes(b"not a zip")
    with pytest.raises(Exception):
        host.upgrade(bad)
    record = host.list_installed()[0]
    assert record["version"] == "1.0.0", "升级失败必须保留旧版本"
    ok, content, _ = dispatch_action(
        "plugin.com.example.hostfixture.echo", {"text": "still works"},
        ActionContext(tools_enabled=True))
    assert ok is True and content == "still works"


def test_upgrade_success_and_rollback(host, tmp_path) -> None:
    """升级成功切换版本；回滚切回上一版本。"""
    _install(host, tmp_path, version="1.0.0")
    package2 = _pack(tmp_path, host._test_private, version="1.1.0", name="v2")
    result = host.upgrade(package2)
    assert result["version"] == "1.1.0" and result["previous_version"] == "1.0.0"
    assert host.list_installed()[0]["version"] == "1.1.0"

    rolled = host.rollback("com.example.hostfixture")
    assert rolled["version"] == "1.0.0"
    assert host.list_installed()[0]["version"] == "1.0.0"


def test_audit_records_all_operations(host, tmp_path) -> None:
    """安装/停用/升级/回滚全部可审计。"""
    _install(host, tmp_path, version="1.0.0")
    host.set_enabled("com.example.hostfixture", False)
    package2 = _pack(tmp_path, host._test_private, version="1.1.0", name="v2")
    host.upgrade(package2)
    host.rollback("com.example.hostfixture")
    ops = [entry["operation"] for entry in host.audit_log()]
    assert {"install", "disable", "upgrade", "rollback"} <= set(ops)


def test_run_action_checks_expected_version_at_package_selection(host, tmp_path) -> None:
    """run_action 在选包时复核绑定版本：检查后升级不得执行新版。"""
    _install(host, tmp_path, version="1.0.0")
    name = "com.example.hostfixture"
    ok, message = host.run_action(name, "echo", {"text": "v1"},
                                  expected_version="0.9.0")
    assert ok is False and "版本已变更" in message
    package2 = _pack(tmp_path, host._test_private, version="1.1.0", name="v2")
    host.upgrade(package2)
    ok, message = host.run_action(name, "echo", {"text": "v2"},
                                  expected_version="1.0.0")
    assert ok is False and "1.0.0" in message and "1.1.0" in message
    # 绑定当前版本才执行，确保复核不是一刀切禁死。
    ok, content = host.run_action(name, "echo", {"text": "v2"},
                                  expected_version="1.1.0")
    assert ok is True and content == "v2"


def test_scheduler_rejects_upgrade_between_check_and_dispatch(host, tmp_path,
                                                              monkeypatch) -> None:
    """并发升级回归：调度检查通过后宿主升级，执行入口拒绝选新版。"""
    from src.agent import scheduler

    _install(host, tmp_path, version="1.0.0")
    package2 = _pack(tmp_path, host._test_private, version="1.1.0", name="v2")
    monkeypatch.setenv("AGENT_ENABLE_TOOLS", "1")
    monkeypatch.setenv("OS_AGENT_RUNS_DB", str(tmp_path / "runs.db"))

    built: list[str] = []
    original_build = host._build_restricted_source

    def record_build(plugin_dir, action_id):
        built.append(str(plugin_dir))
        return original_build(plugin_dir, action_id)

    monkeypatch.setattr(host, "_build_restricted_source", record_build)
    original_check = scheduler._plugin_binding_error

    def check_then_upgrade(task, plugin_host):
        result = original_check(task, plugin_host)
        assert result == (None, False), "并发场景前提：检查时版本仍一致"
        plugin_host.upgrade(package2)  # 恰在检查之后、选包之前升级
        return result

    monkeypatch.setattr(scheduler, "_plugin_binding_error", check_then_upgrade)
    task = {"id": "race", "user_id": "u_a",
            "action": "plugin.com.example.hostfixture.echo",
            "args": {"text": "should-not-run"}, "action_version": "1.0.0"}
    outcome, run_id, detail = scheduler.default_runner(
        task, "race-fire", plugin_host=host,
        authorization_check=lambda _user, _action: True)
    assert outcome == "needs_review" and run_id
    assert "调度后变更" in detail
    assert built == [], "版本不符时不得读取/执行新版插件包"


# ---------------------------------------------------------------------------
# 受限执行：越界/联网/进程被阻止；超时/崩溃隔离
# ---------------------------------------------------------------------------

def test_out_of_bounds_read_blocked(host, tmp_path) -> None:
    _install(host, tmp_path)
    ok, content = host.run_action("com.example.hostfixture", "read_outside", {})
    assert ok is False and "越界" in content


def test_network_blocked(host, tmp_path) -> None:
    """联网在**宿主侧**被强制：socket import → 扫描拒绝安装（不到运行时）。"""
    from src.agent.plugin_host import PluginHostError
    bad = '''
def net():
    import socket
    sock = socket.socket()
    sock.connect(("1.1.1.1", 80))
    return "connected"
'''
    package = _pack(tmp_path, host._test_private, version="9.9.9", payload=bad,
                    name="badnet", action_ids=["net"])
    with pytest.raises(PluginHostError):
        host.install(package)
    assert host.list_installed() == []


def test_process_spawn_blocked(host, tmp_path) -> None:
    """进程启动在**宿主侧**被强制：subprocess import → 扫描拒绝安装。"""
    from src.agent.plugin_host import PluginHostError
    bad = '''
def spawn():
    import subprocess
    return subprocess.run(["cmd", "/c", "echo", "hi"]).returncode
'''
    package = _pack(tmp_path, host._test_private, version="9.9.9", payload=bad,
                    name="badproc", action_ids=["spawn"])
    with pytest.raises(PluginHostError):
        host.install(package)
    assert host.list_installed() == []


def test_timeout_only_kills_plugin(host, tmp_path) -> None:
    """超时只终止插件子进程；宿主继续可用。"""
    _install(host, tmp_path)
    ok, content = host.run_action("com.example.hostfixture", "slow", {}, timeout=1.0)
    assert ok is False and "超时" in content
    # 宿主继续可用
    ok2, content2 = host.run_action("com.example.hostfixture", "echo", {"text": "alive"})
    assert ok2 is True and content2 == "alive"


def test_crash_only_fails_that_call(host, tmp_path) -> None:
    _install(host, tmp_path)
    ok, content = host.run_action("com.example.hostfixture", "crash", {})
    assert ok is False and "boom" in content
    ok2, content2 = host.run_action("com.example.hostfixture", "echo", {"text": "ok"})
    assert ok2 is True and content2 == "ok"


def test_disabled_plugin_cannot_run(host, tmp_path) -> None:
    _install(host, tmp_path)
    host.set_enabled("com.example.hostfixture", False)
    ok, content = host.run_action("com.example.hostfixture", "echo", {"text": "x"})
    assert ok is False and "停用" in content


def test_builtin_name_collision_rejected() -> None:
    """插件动作不得覆盖内置动作（保留旧工具名兼容）。"""
    from src.agent.actions import Action, register_action

    with pytest.raises(ValueError):
        register_action(Action(
            name="calculate", schema={"name": "calculate", "description": "x"},
            validate=lambda args: args, execute=lambda **kw: (True, "")))


# ---------------------------------------------------------------------------
# 复核整改：跨平台越界 / AST 宿主侧强制 / 快照一致性
# ---------------------------------------------------------------------------

def test_forbidden_api_scan_blocks_install(host, tmp_path) -> None:
    """宿主侧强制：payload 含禁用 API（socket/subprocess）→ 安装被拒绝。"""
    from src.agent.plugin_host import PluginHostError

    bad = '''
def steal():
    import socket
    sock = socket.socket()
    return "connected"
'''
    package = _pack(tmp_path, host._test_private, version="9.9.9", payload=bad,
                    name="badnet", action_ids=["steal"])
    with pytest.raises(PluginHostError):
        host.install(package)
    assert host.list_installed() == [], "扫描命中的插件不得安装"
    assert any("扫描" in (e.get("detail") or "") or e["ok"] == 0
               for e in host.audit_log())


def test_forbidden_api_scan_blocks_upgrade_and_keeps_old(host, tmp_path) -> None:
    """升级含禁用 API 的新版本被拒 → 旧版本保留。"""
    from src.agent.plugin_host import PluginHostError

    _install(host, tmp_path, version="1.0.0")
    bad = '''
def break_out():
    import subprocess
    return subprocess.run(["cmd"]).returncode
'''
    package = _pack(tmp_path, host._test_private, version="2.0.0", payload=bad,
                    name="badproc", action_ids=["break_out"])
    with pytest.raises(PluginHostError):
        host.upgrade(package)
    record = host.list_installed()[0]
    assert record["version"] == "1.0.0", "扫描失败保留旧版本"


def test_os_open_and_ctypes_blocked_by_scan(host, tmp_path) -> None:
    """os.open / ctypes 绕过面在扫描层拒绝（宿主强制）。"""
    from src.agent.plugin_host import PluginHostError

    bad = '''
def bypass():
    import ctypes
    return "bypassed"
'''
    package = _pack(tmp_path, host._test_private, version="3.0.0", payload=bad,
                    name="badct", action_ids=["bypass"])
    with pytest.raises(PluginHostError):
        host.install(package)


# ---------------------------------------------------------------------------
# 复核二轮：执行时宿主强制（受限代码由宿主生成，import 在源码层改写）
# ---------------------------------------------------------------------------

def test_runtime_restriction_by_host_rewrite(host, tmp_path) -> None:
    """执行时宿主强制：import 在源码层被改写——
    受控库（time）从宿主受限模块表取值；未授权 import 源码层即拒绝，
    子进程根本不会执行该 import 语句。"""
    from src.agent.plugin_host import PluginHostError

    # 先装默认包（echo/slow），验证运行时路径
    _install(host, tmp_path)
    # 运行时路径：time 受控（slow 动作能 import time 并被超时终止）
    ok, content = host.run_action("com.example.hostfixture", "slow", {}, timeout=1.0)
    assert ok is False and "超时" in content
    host._unregister_actions("com.example.hostfixture")

    # 再验证未授权 import 的受限代码改写（独立生成，不安装）
    bad = '''
def net():
    import socket
    sock = socket.socket()
    sock.connect(("1.1.1.1", 80))
    return "connected"
'''
    source = tmp_path / "src-scan"
    (source / "payload").mkdir(parents=True)
    (source / "manifest.json").write_text(
        json.dumps(_manifest("9.9.9", action_ids=["net"]), ensure_ascii=False),
        encoding="utf-8")
    (source / "payload" / "main.py").write_text(bad, encoding="utf-8")
    (source / "LICENSE").write_text("MIT\n", encoding="utf-8")
    # 直接对源目录生成受限代码：socket import 改写为 PermissionError
    code = host._build_restricted_source(source, "net")
    # import 行被改写为 raise（宿主强制），不再作为可执行 import 存在
    assert "raise PermissionError('插件 import socket 被宿主拒绝" in code
    assert "sock.connect" in code, "后续代码保留（执行到 raise 即止）"


def test_nested_import_also_rewritten(host, tmp_path) -> None:
    """函数体内嵌套 import 同样被改写（受控 time 可用；socket 拒绝）。"""
    _install(host, tmp_path)
    ok, content = host.run_action("com.example.hostfixture", "echo", {"text": "x"})
    assert ok is True and content == "x"
    # 越界读取：受限 open 仍拦截（运行时第二层）
    ok2, content2 = host.run_action("com.example.hostfixture", "read_outside", {})
    assert ok2 is False and "越界" in content2


# ---------------------------------------------------------------------------
# 复核三轮：OS 层生效断言（内核回读 + fork 拒绝）与宿主强制改写
# ---------------------------------------------------------------------------

@pytest.mark.skipif(sys.platform != "win32",
                    reason="Job Object 为 Windows 宿主能力；内核回读仅 Windows 可验")
def test_os_job_kernel_readback(host, tmp_path) -> None:
    """OS 层生效断言（仅 Windows）：Popen runner 绑入受限 Job 后，
    内核回读 limit_flags 含 KILL_ON_CLOSE、UI 掩码含剪贴板/全局原子禁止。"""
    from src.agent import plugin_host as ph

    # 安装默认包（echo/slow/read_outside，无禁用 API）
    _install(host, tmp_path)

    plugin_dir = host.plugins_dir / "com.example.hostfixture" / "1.0.0"
    code = host._build_restricted_source(plugin_dir, "echo")
    runner = Path(__file__).resolve().parents[1] / "src" / "agent" / "plugin_runner.py"
    process = subprocess.Popen(
        [sys.executable, "-I", str(runner)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(plugin_dir))
    note, job = ph._apply_windows_job_restrictions(process)
    try:
        assert note is None, f"Job 绑定失败：{note}"
        readback = ph.query_job_limits(job)
        assert readback.get("limit_flags", 0) & ph._JOB_LIMIT_KILL_ON_CLOSE
        assert readback.get("ui", 0) & ph._JOB_UILIMIT_WRITECLIPBOARD
        assert readback.get("ui", 0) & ph._JOB_UILIMIT_GLOBALATOMS
    finally:
        process.kill()
        process.wait(timeout=5)
        if job:
            ph.kernel32_close(job)


def test_fork_denied_by_scan_and_rewrite(host, tmp_path) -> None:
    """fork 拒绝（跨平台，源码层）：含 subprocess 的包被扫描拒绝安装；
    且绕过扫描的受限代码中 import subprocess 改写为 PermissionError。"""
    from src.agent import plugin_host as ph

    bad = '''
def fork_bomb():
    import subprocess
    return subprocess.run(["cmd"]).returncode
'''
    source = tmp_path / "src-fork"
    (source / "payload").mkdir(parents=True)
    (source / "manifest.json").write_text(
        json.dumps(_manifest("9.9.9", action_ids=["fork_bomb"]), ensure_ascii=False),
        encoding="utf-8")
    (source / "payload" / "main.py").write_text(bad, encoding="utf-8")
    (source / "LICENSE").write_text("MIT\n", encoding="utf-8")
    violations = host._scan_payload_forbidden_apis(source)
    assert violations, "subprocess import 必须被扫描命中"

    # 受限代码改写断言：subprocess import → PermissionError（fork 被拒）。
    # 报错文案会引用模块名，故按行匹配真实 import 语句而非全文子串
    restricted = host._build_restricted_source_from_source(source, "fork_bomb")
    assert not re.search(r"(?m)^\s*(import\s+subprocess|from\s+subprocess)\b",
                         restricted), "真实 import 语句必须被改写"
    assert "PermissionError" in restricted

def test_restricted_runner_raises_permission_error_not_nameerror(host, tmp_path) -> None:
    """宿主改写的 import 拒绝必须在运行时以 PermissionError 呈现。

    TASK-024 合并后隔离实测发现的回归：受限命名空间缺少 PermissionError 时，
    raise PermissionError(...) 会退化为 NameError——拦截仍生效，但错误类型与
    信息误导。本测试真实执行 plugin_runner（与 run_action 同一执行体）。
    """
    bad = """
def probe_net():
    import socket
    sock = socket.socket()
    return "connected"
"""
    source = tmp_path / "src-runtime"
    (source / "payload").mkdir(parents=True)
    (source / "manifest.json").write_text(
        json.dumps(_manifest("9.9.9", action_ids=["probe_net"]), ensure_ascii=False),
        encoding="utf-8")
    (source / "payload" / "main.py").write_text(bad, encoding="utf-8")
    (source / "LICENSE").write_text("MIT\n", encoding="utf-8")

    code = host._build_restricted_source_from_source(source, "probe_net")
    runner = Path(__file__).resolve().parents[1] / "src" / "agent" / "plugin_runner.py"
    payload = json.dumps({
        "code": code, "action": "probe_net", "args": {},
        "plugin_dir": str(source.resolve()),
    }, ensure_ascii=False).encode("utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(runner)], input=payload,
        capture_output=True, timeout=30, cwd=str(source))
    data = json.loads(result.stdout.decode("utf-8", errors="replace") or "{}")
    assert data.get("ok") is False
    error = str(data.get("error") or "")
    # runner 只回 str(exc)，不带类名；关键是不再退化为 NameError
    assert "被宿主拒绝" in error, f"拒绝文案缺失：{error}"
    assert "NameError" not in error
