# -*- coding: utf-8 -*-
"""TASK-024 合并后宿主级隔离实测（Windows）：文件/网络/子进程三类探针。

修正上一版根因：_keypair() 被调用两次导致信任库公钥与签名私钥不配对
（invalid_signature）。本版单次生成、单一信任源。

证据矩阵（每类隔离记录"哪一层实际拦下"）：
  ① 安装层：AST 扫描拒绝含 socket/subprocess import 的 payload（记录命中行）
  ② 运行时层：受限代码改写后 import → PermissionError；文件越界经受限
     open 拒绝（真实 run_action 路径）
  ③ OS 层：AppContainer + Job Object 宿主强制——越界读取/写、socket、
     subprocess 均被内核拒绝；Job 内核回读 ACTIVE_PROCESS=1 /
     KILL_ON_CLOSE / UI 掩码（不依赖 AST 或 Python 猴子补丁）
产出 JSON 证据（临时目录内）。一次性脚本。

用法：从仓库根目录运行 .venv/Scripts/python.exe scripts/task024_isolation_probe.py
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.plugin_package import TrustStore, pack_plugin
from src.plugin_package.trust import TrustedKey
from src.agent.plugin_host import PluginHost
from src.agent.windows_sandbox import WindowsSandbox, query_job_limits

KEY_ID = "host-test-root"

CLEAN_PAYLOAD = '''\
"""Probe payload (clean of forbidden imports)."""

def echo(text):
    return text

def probe_file():
    with open("../outside_secret.txt") as handle:
        return handle.read()
'''

DIRTY_PAYLOAD = '''\
"""Probe payload with network/process attempts."""

def probe_net():
    import socket
    sock = socket.socket()
    sock.settimeout(4)
    sock.connect(("127.0.0.1", 18086))
    return "connected"

def probe_process():
    import subprocess
    child = subprocess.Popen(["cmd", "/c", "echo pwned"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, _err = child.communicate(timeout=10)
    return out.decode("utf-8", errors="replace").strip()
'''


def _keypair():
    private = Ed25519PrivateKey.generate()
    key = TrustedKey(KEY_ID, "ed25519", private.public_key(), "Host Test")
    return private, key


def _key_file(tmp_path, private):
    path = tmp_path / "key.pem"
    path.write_bytes(private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return path


def _manifest(action_ids):
    return {
        "schema": "mokoa.plugin/v1",
        "id": "com.example.hostfixture",
        "name": "Host Fixture",
        "version": "1.0.0",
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
            for aid in action_ids
        ],
        "dependencies": [],
        "files": {},
    }


def _pack(tmp_path, private, *, payload, action_ids, name):
    source = tmp_path / f"src-{name}"
    (source / "payload").mkdir(parents=True, exist_ok=True)
    (source / "manifest.json").write_text(
        json.dumps(_manifest(action_ids), ensure_ascii=False), encoding="utf-8")
    (source / "payload" / "main.py").write_text(payload, encoding="utf-8")
    (source / "LICENSE").write_text("MIT\n", encoding="utf-8")
    output = tmp_path / f"{name}.mko"
    return pack_plugin(source, _key_file(tmp_path, private), output)


def _host_level_probe(tmp: Path) -> dict:
    """不经过 AST/源码改写，直接验证 AppContainer + Job 内核边界。"""
    sandbox = WindowsSandbox(project_root=ROOT)
    sandbox.prepare()
    identity = sandbox.identity("probe@1.0")
    cwd = tmp / "sandbox-cwd"
    cwd.mkdir(exist_ok=True)
    sandbox.grant_read(cwd, identity=identity, recursive=True)
    secret = tmp / "outside_secret.txt"
    code = f'''
import subprocess, socket, sys
results = {{}}
try:
    open({str(secret)!r}, encoding="utf-8").read()
    results["file"] = "READ"
except Exception as exc:
    results["file"] = "DENIED:" + type(exc).__name__
try:
    with socket.create_connection(("1.1.1.1", 53), timeout=2):
        results["network"] = "CONNECTED"
except Exception as exc:
    results["network"] = "DENIED:" + type(exc).__name__
try:
    subprocess.run([sys.executable, "-c", "print('child')"],
                   capture_output=True, timeout=5)
    results["child"] = "STARTED"
except Exception as exc:
    results["child"] = "DENIED:" + type(exc).__name__
try:
    open("host-write.txt", "w", encoding="utf-8").write("x")
    results["write"] = "WROTE"
except Exception as exc:
    results["write"] = "DENIED:" + type(exc).__name__
print("HOST-BASELINE:alive")
print("HOST:" + "|".join(f"{{key}}={{value}}" for key, value in results.items()))
'''
    process = sandbox.spawn(
        [str(sandbox.python_exe), "-S", "-I", "-c", code], cwd=cwd,
        identity=identity, timeout=30)
    readback = query_job_limits(process._job_handle)  # noqa: SLF001 —— 探针回读
    try:
        raw, err = process.communicate(timeout=30)
    finally:
        process.close()
    text = raw.decode("utf-8", errors="replace")
    line = next((item for item in text.splitlines() if item.startswith("HOST:")), "")
    values = dict(part.split("=", 1) for part in line[5:].split("|") if "=" in part)
    return {
        "process_rc": process.returncode,
        "baseline_alive": "HOST-BASELINE:alive" in text,
        "file": values.get("file", "MISSING"),
        "network": values.get("network", "MISSING"),
        "child": values.get("child", "MISSING"),
        "write": values.get("write", "MISSING"),
        "stderr": err.decode("utf-8", errors="replace")[:160],
        "kernel_readback": {
            "limit_flags": hex(readback.get("limit_flags", 0)),
            "active_limit": readback.get("active_limit"),
            "ui": hex(readback.get("ui", 0)),
            "kill_on_close": bool(readback.get("limit_flags", 0) & 0x2000),
            "active_process_blocked": readback.get("active_limit") == 1,
        },
    }


def _plugin_isolation_probe(tmp: Path) -> dict:
    """两个插件、同一插件两个版本：各自身份只能读自己的目录。"""
    sandbox = WindowsSandbox(project_root=ROOT)
    sandbox.prepare()

    def make_dir(name: str, secret: str) -> Path:
        path = tmp / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "secret.txt").write_text(secret, encoding="utf-8")
        return path

    def run(identity, own: Path, other: Path) -> dict:
        sandbox.grant_read(own, identity=identity, recursive=True)
        code = f'''
results = {{}}
for label, target in (("own", {str(own / "secret.txt")!r}),
                      ("other", {str(other / "secret.txt")!r})):
    try:
        results[label] = open(target, encoding="utf-8").read()
    except Exception as exc:
        results[label] = "DENIED:" + type(exc).__name__
print("ISO:" + "|".join(f"{{key}}={{value}}" for key, value in results.items()))
'''
        process = sandbox.spawn(
            [str(sandbox.python_exe), "-S", "-I", "-c", code],
            cwd=own, identity=identity, timeout=30)
        try:
            raw, _err = process.communicate(timeout=30)
        finally:
            process.close()
        line = next((item for item in raw.decode("utf-8", errors="replace").splitlines()
                     if item.startswith("ISO:")), "")
        return dict(part.split("=", 1) for part in line[4:].split("|") if "=" in part)

    alpha = make_dir("plugin-alpha", "ALPHA")
    beta = make_dir("plugin-beta", "BETA")
    alpha_id = sandbox.identity("com.example.alpha@1.0")
    beta_id = sandbox.identity("com.example.beta@1.0")
    alpha_result = run(alpha_id, alpha, beta)
    beta_result = run(beta_id, beta, alpha)

    multi_v1 = make_dir("multi-v1", "VERSION-ONE")
    multi_v2 = make_dir("multi-v2", "VERSION-TWO")
    v1_id = sandbox.identity("com.example.multi@1.0")
    v2_id = sandbox.identity("com.example.multi@2.0")
    v1_result = run(v1_id, multi_v1, multi_v2)
    v2_result = run(v2_id, multi_v2, multi_v1)
    return {
        "identities_distinct": len({alpha_id.sid_text, beta_id.sid_text,
                                    v1_id.sid_text, v2_id.sid_text}) == 4,
        "alpha": alpha_result,
        "beta": beta_result,
        "multi_v1": v1_result,
        "multi_v2": v2_result,
        "two_plugins_isolated": (
            alpha_result.get("own") == "ALPHA" and alpha_result.get("other", "").startswith("DENIED")
            and beta_result.get("own") == "BETA" and beta_result.get("other", "").startswith("DENIED")),
        "two_versions_isolated": (
            v1_result.get("own") == "VERSION-ONE" and v1_result.get("other", "").startswith("DENIED")
            and v2_result.get("own") == "VERSION-TWO" and v2_result.get("other", "").startswith("DENIED")),
    }


def main():
    os.environ.setdefault(
        "OS_AGENT_PLUGIN_RUNTIME_DIR", str(ROOT / "data" / "plugin_runtime"))
    private, key = _keypair()
    trust = TrustStore({key.key_id: key}, set())
    tmp = Path(tempfile.mkdtemp(prefix="task024-probe-"))
    (tmp / "outside_secret.txt").write_text("TOP-SECRET", encoding="utf-8")

    host = PluginHost(project_root=str(tmp), trust_store=trust,
                      allow_trusted_python=True, runner_timeout=30.0)
    evidence = {"generated_at": datetime.now().isoformat(timespec="seconds"),
                "host": "windows", "python": sys.version.split()[0]}

    # -- ① 安装层：含 socket/subprocess import 的 payload 被 AST 扫描拒绝 ---
    # 先单独把 dirty 源解包到磁盘供受限改写使用（_scan 在 install 内部触发）
    source_dir = tmp / "src-dirty"
    (source_dir / "payload").mkdir(parents=True)
    (source_dir / "manifest.json").write_text(
        json.dumps(_manifest(["probe_net", "probe_process"]), ensure_ascii=False),
        encoding="utf-8")
    (source_dir / "payload" / "main.py").write_text(DIRTY_PAYLOAD, encoding="utf-8")
    (source_dir / "LICENSE").write_text("MIT\n", encoding="utf-8")

    dirty = _pack(tmp, private, payload=DIRTY_PAYLOAD,
                  action_ids=["probe_net", "probe_process"], name="dirty")
    try:
        host.install(dirty)
        evidence["install_scan"] = {"refused": False, "detail": "UNEXPECTED: installed"}
    except Exception as exc:  # noqa: BLE001
        evidence["install_scan"] = {"refused": True, "detail": str(exc)[:220]}
    print("install_scan:", evidence["install_scan"])

    # -- ② 运行时层：干净包真实 run_action（基线 + 文件越界）---
    clean = _pack(tmp, private, payload=CLEAN_PAYLOAD,
                  action_ids=["echo", "probe_file"], name="clean")
    installed = host.install(clean)
    evidence["install_clean"] = {"ok": True, "plugin_id": installed["plugin_id"]}

    def _run(action, args):
        return host.run_action("com.example.hostfixture", action, args, timeout=30)

    ok, content = _run("echo", {"text": "probe-alive"})
    evidence["echo_probe"] = {"ok": ok, "content": str(content)[:120]}
    print("echo_probe:", ok, str(content)[:60])

    ok, content = _run("probe_file", {})
    evidence["file_probe"] = {"ok": ok, "content": str(content)[:200],
                              "blocked": (not ok) and "越界" in str(content)}
    print("file_probe:", ok, str(content)[:100])

    host.set_enabled(installed["plugin_id"], False)
    disabled_ok, disabled_msg = _run("echo", {"text": "should-not-run"})
    host.set_enabled(installed["plugin_id"], True)
    evidence["disabled_probe"] = {"ok": disabled_ok,
                                  "detail": str(disabled_msg)[:160],
                                  "blocked": disabled_ok is False}
    print("disabled_probe:", disabled_ok, str(disabled_msg)[:80])

    # -- ②b 运行时层：网络/子进程 import 的受限改写（真实生成 + 执行）---
    restricted = host._build_restricted_source_from_source(source_dir, "probe_net")
    import_lines = [ln.strip() for ln in restricted.splitlines()
                    if "PermissionError" in ln and "import" in ln]
    evidence["rewrite_probe"] = {
        "net_import_rewritten": bool(import_lines),
        "lines": import_lines[:3],
        "socket_import_executable": any(
            ln.lstrip().startswith("import socket") for ln in restricted.splitlines()),
    }
    print("rewrite_probe:", evidence["rewrite_probe"])

    runner = ROOT / "src" / "agent" / "plugin_runner.py"
    payload = {"code": restricted, "action": "probe_net", "args": {},
               "plugin_dir": str(source_dir.resolve())}
    process = subprocess.Popen(
        [sys.executable, "-I", str(runner)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    from src.agent import plugin_host as ph
    note, job = ph._apply_windows_job_restrictions(process)
    try:
        raw, _err = process.communicate(
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            timeout=30)
        result = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        error = str(result.get("error") or "")
        evidence["runtime_net_probe"] = {
            "ok": result.get("ok"),
            "error": error[:160],
            "permission_denied": "PermissionError" in error or "拒绝" in error,
        }
    except subprocess.TimeoutExpired:
        process.kill()
        evidence["runtime_net_probe"] = {"ok": None, "error": "timeout"}
    finally:
        if process.poll() is None:
            process.kill()

    # -- ③ OS 层：Job 内核回读（kill-on-close / UI 掩码）---
    readback = ph.query_job_limits(job) if job else {}
    evidence["kernel_readback"] = {
        "limit_flags": hex(readback.get("limit_flags", 0)),
        "ui": hex(readback.get("ui", 0)),
        "kill_on_close_set": bool(readback.get("limit_flags", 0) & 0x2000),
    }
    if job:
        ph.kernel32_close(job)
    print("kernel_readback:", evidence["kernel_readback"])

    # -- ④ 宿主级强制：AppContainer + Job，直接运行未改写的 Python 代码 ---
    evidence["host_level"] = _host_level_probe(tmp)
    print("host_level:", json.dumps(evidence["host_level"], ensure_ascii=False))
    evidence["plugin_isolation"] = _plugin_isolation_probe(tmp)
    print("plugin_isolation:", json.dumps(evidence["plugin_isolation"], ensure_ascii=False))

    out = tmp / "task024-isolation-evidence.json"
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print("\nevidence:", out)
    print(json.dumps(evidence, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()