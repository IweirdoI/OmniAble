# -*- coding: utf-8 -*-
"""TASK-024 合并后宿主级隔离实测（Windows）：文件/网络/子进程三类探针。

修正上一版根因：_keypair() 被调用两次导致信任库公钥与签名私钥不配对
（invalid_signature）。本版单次生成、单一信任源。

证据矩阵（每类隔离记录"哪一层实际拦下"）：
  ① 安装层：AST 扫描拒绝含 socket/subprocess import 的 payload（记录命中行）
  ② 运行时层：受限代码改写后 import → PermissionError；文件越界经受限
     open 拒绝（真实 run_action 路径）
  ③ OS 层：Job Object 内核回读（KILL_ON_CLOSE / UI 掩码），kill-on-close
     生命周期兜底
产出 JSON 证据（临时目录内）。一次性脚本。

用法：从仓库根目录运行 .venv/Scripts/python.exe scripts/task024_isolation_probe.py
"""
import json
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


def main():
    private, key = _keypair()  # 单次生成（修正 invalid_signature 根因）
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

    out = tmp / "task024-isolation-evidence.json"
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print("\nevidence:", out)
    print(json.dumps(evidence, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()