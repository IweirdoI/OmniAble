"""TASK-026 U 盘发行包回归：清单生成/校验、启动器恢复分支、静态托管。

覆盖验收的可自动断言部分（两台断网真机与 USB 策略禁用另见
docs/USB_BUNDLE.md 的真机清单）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]


def _build_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "build_usb_bundle", PROJECT / "scripts" / "build_usb_bundle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _verify(output: Path) -> subprocess.CompletedProcess:
    # Windows 本地以 -I 运行时 locale 为 cp936，而校验脚本输出 UTF-8 中文；
    # 显式固定子进程与解码编码，避免不同终端代码页导致 stdout 解析失败。
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, str(output / "scripts" / "verify_bundle_manifest.py"),
         "--root", str(output)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120, env=env)


def test_structure_build_and_manifest_roundtrip(tmp_path):
    builder = _build_script()
    output = tmp_path / "bundle"
    manifest = builder.build(output, skip_python=True, skip_deps=True)
    assert (output / "Start-OmniAble.cmd").is_file()
    assert (output / "Verify-Bundle.cmd").is_file()
    assert (output / "scripts" / "verify_bundle_manifest.py").is_file()
    if (PROJECT / "frontend" / "dist" / "index.html").is_file():
        assert (output / "frontend" / "dist" / "index.html").is_file()
    assert manifest["file_count"] == len(manifest["files"])
    assert "Start-OmniAble.cmd" in manifest["files"]
    ok = _verify(output)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "通过" in ok.stdout


def test_manifest_detects_tamper_and_missing(tmp_path):
    builder = _build_script()
    output = tmp_path / "bundle"
    builder.build(output, skip_python=True, skip_deps=True)
    target = output / "Start-OmniAble.cmd"
    target.write_bytes(target.read_bytes() + b"\r\nrem tampered")
    result = _verify(output)
    assert result.returncode == 1
    assert "被修改" in result.stdout
    target.unlink()
    result = _verify(output)
    assert result.returncode == 1
    assert "缺失" in result.stdout


def test_launcher_contains_recovery_branches():
    launcher = (PROJECT / "scripts" / "build_usb_bundle.py").read_text(
        encoding="utf-8")
    # 盘符自适应：以 %~dp0 解析包根（变盘符仍可用）
    assert "%~dp0" in launcher
    # 只读回退：包内 data 不可写 → LOCALAPPDATA 并提示
    assert "LOCALAPPDATA" in launcher and "只读" in launcher
    # 缺失文件恢复提示 + 校验入口
    assert "Verify-Bundle.cmd" in launcher
    assert "恢复" in launcher
    # 断网运行环境：静态托管开关与数据目录落在包内/回退目录
    assert "OS_AGENT_SERVE_FRONTEND=1" in launcher
    # 断网档（TASK-025）：启动即启用出站拒绝
    assert "OS_AGENT_OFFLINE_MODE=1" in launcher
    # 只读回退覆盖全部写路径：暂存库与偏好目录同样指向回退数据目录
    assert "OS_AGENT_STAGING_DB=%DATA%" in launcher
    assert "OS_AGENT_PREFERENCE_DIR=%DATA%" in launcher
    # 统一数据根：调度/插件/索引等默认 data/ 路径随 DATA 重挂
    assert "OS_AGENT_DATA_ROOT=%DATA%" in launcher


def test_bundle_manifest_lists_licenses_field(tmp_path):
    builder = _build_script()
    output = tmp_path / "bundle"
    builder.build(output, skip_python=True, skip_deps=True)
    manifest = json.loads((output / "bundle-manifest.json").read_text(
        encoding="utf-8"))
    assert isinstance(manifest["licenses"], list)


def test_build_preserves_existing_output_files(tmp_path):
    output = tmp_path / "bundle"
    output.mkdir()
    marker = output / "operator-data.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="输出目录必须为空"):
        _build_script().build(output, skip_python=True, skip_deps=True)
    assert marker.read_text(encoding="utf-8") == "keep"


def test_api_loads_bundled_trust_for_signed_sample():
    from api.server import _load_plugin_trust
    from src.plugin_package import verify_plugin

    package = verify_plugin(PROJECT / "plugins/samples/echo.mko", _load_plugin_trust(), "1.4.0")
    assert package.plugin_id == "com.mokoa.sample.echo"


def test_bundle_includes_plugin_trust_and_signed_sample(tmp_path):
    """复审：缺 plugins/trust 时安装签名示例返回 500，包内必须带信任根。"""
    builder = _build_script()
    output = tmp_path / "bundle"
    builder.build(output, skip_python=True, skip_deps=True)
    required = (
        "plugins/trust/test-root.json",
        "plugins/trust/revocations.json",
        "plugins/samples/echo.mko",
    )
    manifest = json.loads((output / "bundle-manifest.json").read_text(
        encoding="utf-8"))
    for rel in required:
        assert (output / rel).is_file(), f"发行包缺少 {rel}"
        assert rel in manifest["files"]


def test_frontend_static_serve_env():
    """OS_AGENT_SERVE_FRONTEND=1 时 API 托管 dist 并剥离 /api 前缀。

    用独立子进程避免 reload 污染其他测试的模块级单例。
    """
    dist = PROJECT / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("frontend/dist 未构建")
    env = dict(os.environ, OS_AGENT_SERVE_FRONTEND="1",
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    code = chr(10).join([
        "from fastapi.testclient import TestClient",
        "from api.server import app",
        "c = TestClient(app)",
        "r = c.get('/')",
        "h = c.get('/api/health')",
        "print(r.status_code, 'text/html' in r.headers.get('content-type', ''),",
        "      h.status_code, h.json().get('status'))",
    ])
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(PROJECT), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "200 True 200 ok" in result.stdout, result.stdout

def test_verify_ignores_runtime_artifacts(tmp_path):
    """运行产生的 data/、__pycache__、*.pyc 不应报为多余文件。"""
    builder = _build_script()
    output = tmp_path / "bundle"
    builder.build(output, skip_python=True, skip_deps=True)
    (output / "data").mkdir()
    (output / "data" / "agent_sessions.db").write_text("x", encoding="utf-8")
    (output / "src" / "__pycache__").mkdir(parents=True)
    (output / "src" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"pyc")
    result = _verify(output)
    assert result.returncode == 0, result.stdout
    assert "通过" in result.stdout


# ---------------------------------------------------------------------------
# OS_AGENT_DATA_ROOT：只读介质上所有默认写路径统一回退（二轮复审）
# ---------------------------------------------------------------------------

_DATA_PATH_ENVS = (
    "OS_AGENT_SESSIONS_DB", "OS_AGENT_RUNS_DB", "OS_AGENT_TASKS_DB",
    "OS_AGENT_SCHEDULER_DB", "OS_AGENT_PLUGIN_DB", "OS_AGENT_PLUGINS_DIR",
    "OS_AGENT_STAGING_DB", "OS_AGENT_PREFERENCE_DIR",
)


def test_data_root_rebases_all_default_write_paths(tmp_path, monkeypatch):
    """调度库、插件库/目录、脱敏索引、暂存库、偏好目录都落到数据根。"""
    data = tmp_path / "writable-data"
    monkeypatch.setenv("OS_AGENT_DATA_ROOT", str(data))
    for name in _DATA_PATH_ENVS:
        monkeypatch.delenv(name, raising=False)

    from src.agent.plugin_host import PluginHost
    from src.agent.run_store import RunStore
    from src.agent.scheduler import TaskStore as SchedulerTaskStore
    from src.agent.session_store import SessionStore
    from src.agent.task_store import TaskStore
    from src.core.factory import _create_staging_store, resolve_preference_storage_dir
    from src.security.service import SecurityAndForgetService

    project = tmp_path / "readonly-bundle"  # 模拟介质上的包根
    project.mkdir()

    session = SessionStore(project_root=project)
    run = RunStore(project_root=str(project))
    task = TaskStore(project_root=str(project))
    scheduler = SchedulerTaskStore(project_root=str(project))
    host = PluginHost(project_root=str(project))
    staging, _ttl = _create_staging_store(
        {"staging_backend": "sqlite"}, project_root=project)
    security = SecurityAndForgetService()
    try:
        assert session.path == data / "agent_sessions.db"
        assert run.path == data / "agent_runs.db"
        assert task.path == data / "agent_tasks.db"
        assert scheduler.path == data / "scheduler.db"
        assert host.plugins_dir == data / "plugins"
        assert host.path == data / "plugin_host.db"
        assert staging.db_path == data / "ingestion_staging.db"
        assert Path(security.index_path) == data / "security_index.json"
        assert resolve_preference_storage_dir({}, project_root=project) == data / "preferences"
        # 包根下不应产生任何数据文件
        assert not (project / "data").exists()
    finally:
        session.close()
        run.close()
        task.close()
        scheduler.close()
        host.close()
        staging.close()


def test_data_root_keeps_explicit_overrides(tmp_path, monkeypatch):
    """显式路径/单项环境变量优先于数据根，原有语义不变。"""
    data = tmp_path / "writable-data"
    explicit = tmp_path / "explicit.db"
    monkeypatch.setenv("OS_AGENT_DATA_ROOT", str(data))
    monkeypatch.setenv("OS_AGENT_SESSIONS_DB", str(explicit))

    from src.agent.session_store import SessionStore
    from src.common.data_paths import resolve_data_path

    session = SessionStore(project_root=tmp_path / "bundle")
    try:
        assert session.path == explicit
    finally:
        session.close()
    assert resolve_data_path("custom/file.db") == Path("custom/file.db")
