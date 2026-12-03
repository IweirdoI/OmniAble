# -*- coding: utf-8 -*-
"""TASK-026：构建免安装 Windows U 盘发行包。

产物（单目录）：
  OmniAble-USB/
    python/            embeddable Python 3.12（含 site-packages 依赖）
    src/ api/ configs/ 项目源码与默认配置
    frontend/dist/     预构建前端（无需 Node）
    scripts/verify_bundle_manifest.py
    Start-OmniAble.cmd 启动器（盘符自适应/只读回退/恢复提示）
    Verify-Bundle.cmd  完整性校验
    bundle-manifest.json  逐文件 SHA256 + 依赖许可清单
    README.txt         使用与恢复说明

用法（构建机需联网一次下载 embeddable Python 与 wheel）：
  .venv/Scripts/python scripts/build_usb_bundle.py --output tmp/usb-bundle
可选：--python-zip <本地 zip>  --skip-python  --skip-deps（测试用）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
PYTHON_VERSION = "3.12.10"
PYTHON_ZIP_URL = (
    f"https://www.python.org/ftp/python/{PYTHON_VERSION}/"
    f"python-{PYTHON_VERSION}-embed-amd64.zip"
)

# 打进包的项目路径（相对仓库根）
PROJECT_ITEMS = [
    "src", "api", "configs", "frontend/dist",
    # 服务端运行时读取的前端静态资源（订单练习样例，TASK-041/043 链路）
    "frontend/src/order-practice-sample.json",
    # 仅随包分发已审阅的信任配置和签名练习包。
    "plugins/trust/test-root.json",
    "plugins/trust/revocations.json",
    "plugins/samples/echo.mko",
    "docs/USB_BUNDLE.md",
    "requirements-windows.txt", "requirements.txt",
    "README.md", "LICENSE",
]
EXCLUDE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}

LAUNCHER = r"""@echo off
setlocal EnableExtensions
chcp 65001 >nul
title OmniAble 便携包

rem ===== TASK-026 启动器：盘符自适应（%~dp0），只读回退，恢复提示 =====
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

set "PY=%ROOT%\python\python.exe"
if not exist "%PY%" (
  echo [错误] 包不完整：缺少 python\python.exe
  echo 恢复：重新从发行介质复制完整包，或运行 Verify-Bundle.cmd 检查缺失文件。
  pause
  exit /b 2
)
if not exist "%ROOT%\frontend\dist\index.html" (
  echo [错误] 包不完整：缺少 frontend\dist\index.html
  echo 恢复：重新复制完整包后重试。
  pause
  exit /b 2
)

rem 数据目录：优先包内 data（可写时）；只读介质/USB 只读时回退 LOCALAPPDATA
set "DATA=%ROOT%\data"
if not exist "%DATA%" mkdir "%DATA%" >nul 2>&1
set "WRITABLE=1"
> "%DATA%\.write_probe" echo probe 1>nul 2>&1 || set "WRITABLE=0"
if "%WRITABLE%"=="1" del "%DATA%\.write_probe" >nul 2>&1
if "%WRITABLE%"=="0" (
  set "DATA=%LOCALAPPDATA%\OmniAble\data"
  if not exist "%DATA%" mkdir "%DATA%" >nul 2>&1
  echo [提示] 发行介质只读或不可写，数据改存：%DATA%
  echo        插回可写介质后，包内 data 目录将重新优先使用。
)

rem 断网离线运行：本地模型/记忆后端按 configs\default.yaml 与环境变量
set "OS_AGENT_DATA_ROOT=%DATA%"
set "OS_AGENT_SERVE_FRONTEND=1"
rem TASK-025 断网档：全部非回环出站在发起前拒绝（PR #88 复审项）
set "OS_AGENT_OFFLINE_MODE=1"
set "OS_AGENT_MEMORY_BACKEND=%OS_AGENT_MEMORY_BACKEND%"
set "OS_AGENT_SESSIONS_DB=%DATA%\agent_sessions.db"
set "OS_AGENT_RUNS_DB=%DATA%\agent_runs.db"
set "OS_AGENT_TASKS_DB=%DATA%\agent_tasks.db"
rem 只读回退需覆盖全部写路径：暂存库与偏好目录同样落到 DATA
set "OS_AGENT_STAGING_DB=%DATA%\ingestion_staging.db"
set "OS_AGENT_PREFERENCE_DIR=%DATA%\preferences"
set "PYTHONPATH=%ROOT%"
set "PYTHONUTF8=1"

echo [启动] OmniAble 工作台：http://127.0.0.1:18080/
echo [提示] 首次启动需等待服务就绪；关闭本窗口即停止。
start "" "http://127.0.0.1:18080/"
"%PY%" -m uvicorn api.server:app --host 127.0.0.1 --port 18080
echo [退出] 服务已停止。若异常退出，请运行 Verify-Bundle.cmd 校验文件完整性。
pause
"""

VERIFY_CMD = r"""@echo off
setlocal
chcp 65001 >nul
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
"%ROOT%\python\python.exe" "%ROOT%\scripts\verify_bundle_manifest.py" --root "%ROOT%"
pause
"""

VERIFY_PY = '''# -*- coding: utf-8 -*-
"""U 盘发行包完整性校验：逐文件 SHA256 比对 bundle-manifest.json。"""
import argparse
import hashlib
import json
import sys
from pathlib import Path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify(root: Path) -> int:
    manifest_path = root / "bundle-manifest.json"
    if not manifest_path.is_file():
        print("[错误] 缺少 bundle-manifest.json，无法校验。")
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = manifest.get("files", {})
    problems = []
    for rel, digest in expected.items():
        target = root / rel
        if not target.is_file():
            problems.append(f"缺失：{rel}")
        elif sha256(target) != digest:
            problems.append(f"被修改：{rel}")
    # 运行时产物（pyc/__pycache__、data 目录）不属于发行文件，忽略
    runtime_dirs = {"data", "__pycache__"}

    def _runtime(rel: str) -> bool:
        parts = rel.split("/")
        return (rel == "bundle-manifest.json"
                or any(part in runtime_dirs for part in parts)
                or rel.endswith((".pyc", ".pyo")))

    actual = {
        str(p.relative_to(root)).replace("\\\\", "/")
        for p in root.rglob("*")
        if p.is_file()
    }
    for rel in sorted(actual - set(expected) - {r for r in actual if _runtime(r)}):
        problems.append(f"多余文件：{rel}")
    if problems:
        print(f"[失败] 校验未通过（{len(problems)} 项）：")
        for item in problems[:50]:
            print(" -", item)
        print("恢复：从发行介质重新复制完整包。")
        return 1
    print(f"[通过] {len(expected)} 个文件与清单一致。")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    sys.exit(verify(Path(parser.parse_args().root)))
'''


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_project(output: Path) -> None:
    if not (PROJECT / "frontend" / "dist" / "index.html").is_file():
        print("[警告] frontend/dist 缺失：发布包将不含前端界面；"
              "构建机请先执行 `npm --prefix frontend run build`。")
    for item in PROJECT_ITEMS:
        src = PROJECT / item
        if not src.exists():
            print(f"[跳过] 项目未包含：{item}")
            continue
        dst = output / item
        if src.is_dir():
            for path in src.rglob("*"):
                if any(part in EXCLUDE_DIRS for part in path.parts):
                    continue
                if path.suffix in EXCLUDE_SUFFIXES:
                    continue
                rel = path.relative_to(PROJECT)
                target = output / rel
                if path.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def ensure_python(output: Path, python_zip: Path | None) -> None:
    embed_dir = output / "python"
    if embed_dir.is_dir() and (embed_dir / "python.exe").is_file():
        print("[跳过] python/ 已存在")
        return
    zip_path = python_zip
    if zip_path is None:
        cache = PROJECT / "tmp" / "cache" / f"python-{PYTHON_VERSION}-embed-amd64.zip"
        cache.parent.mkdir(parents=True, exist_ok=True)
        if cache.is_file():
            zip_path = cache
        else:
            print(f"[下载] {PYTHON_ZIP_URL}")
            urllib.request.urlretrieve(PYTHON_ZIP_URL, cache)
            zip_path = cache
    with zipfile.ZipFile(zip_path) as bundle:
        bundle.extractall(embed_dir)
    # embeddable 默认不带 site-packages：在 ._pth 中启用
    pth = next(embed_dir.glob("python*._pth"), None)
    if pth is not None:
        lines = pth.read_text(encoding="utf-8").splitlines()
        lines = [ln for ln in lines if ln.strip() not in
                 ("Lib\\site-packages", "Lib/site-packages")]
        if "import site" not in [ln.strip() for ln in lines]:
            lines.append("import site")
        lines.insert(1, "Lib/site-packages")
        pth.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("[完成] embeddable Python 展开：", embed_dir)


def install_dependencies(output: Path) -> None:
    site = output / "python" / "Lib" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    req = PROJECT / "requirements-windows.txt"
    if not req.is_file():
        req = PROJECT / "requirements.txt"
    cmd = [sys.executable, "-m", "pip", "install", "--target", str(site),
           "--no-warn-script-location", "--upgrade", "-r", str(req)]
    print("[安装] 依赖 →", site)
    subprocess.run(cmd, check=True)


def collect_licenses(output: Path) -> list[dict]:
    site = output / "python" / "Lib" / "site-packages"
    licenses = []
    if not site.is_dir():
        return licenses
    for dist in sorted(site.glob("*.dist-info")):
        meta = dist / "METADATA"
        if not meta.is_file():
            continue
        name = version = license_text = ""
        for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Name: ") and not name:
                name = line[6:].strip()
            elif line.startswith("Version: ") and not version:
                version = line[9:].strip()
            elif line.startswith("License: ") and not license_text:
                license_text = line[9:].strip()
            elif line.startswith("License-Expression: ") and not license_text:
                license_text = line[19:].strip()
            if line.strip() == "" and name and version:
                break
        licenses.append({"name": name or dist.stem, "version": version,
                         "license": license_text or "见包内 METADATA"})
    return licenses


def write_manifest(output: Path, python_zip: Path | None) -> dict:
    files = {}
    for path in sorted(output.rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(output)).replace("\\", "/")
        if rel == "bundle-manifest.json":
            continue
        files[rel] = sha256(path)
    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "python": {
            "version": PYTHON_VERSION,
            "source": str(python_zip) if python_zip else PYTHON_ZIP_URL,
        },
        "file_count": len(files),
        "files": files,
        "licenses": collect_licenses(output),
    }
    (output / "bundle-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return manifest


def build(output: Path, *, python_zip: Path | None = None,
          skip_python: bool = False, skip_deps: bool = False) -> dict:
    if not skip_python and not (PROJECT / "frontend" / "dist" / "index.html").is_file():
        raise ValueError("缺少前端构建产物，请先运行 npm --prefix frontend run build。")
    output.mkdir(parents=True, exist_ok=True)
    if output.is_symlink() or any(output.iterdir()):
        raise ValueError("输出目录必须为空，请选择一个新目录；已存在的文件会保留。")
    copy_project(output)
    (output / "scripts").mkdir(parents=True, exist_ok=True)
    (output / "scripts" / "verify_bundle_manifest.py").write_text(
        VERIFY_PY, encoding="utf-8")
    (output / "Start-OmniAble.cmd").write_bytes(LAUNCHER.encode("utf-8"))
    (output / "Verify-Bundle.cmd").write_bytes(VERIFY_CMD.encode("utf-8"))
    (output / "START-HERE.txt").write_text(
        chr(10).join([
            "OmniAble 便携包（免安装，断网可用）",
            "====================================",
            "1) 双击 Start-OmniAble.cmd 启动，浏览器会自动打开工作台。",
            "2) 数据默认写入包内 data/ 目录；介质只读时自动改存",
            "   %LOCALAPPDATA%\\OmniAble\\data 并在窗口提示。",
            "3) 校验完整性：双击 Verify-Bundle.cmd（逐文件 SHA256 比对）。",
            "4) 文件缺失/被修改：从发行介质重新复制完整包。",
            "5) 换盘符（U 盘插到别的机器）无需改动任何配置。",
            "详细说明见 docs/USB_BUNDLE.md。",
        ]) + chr(10),
        encoding="utf-8")
    if not skip_python:
        ensure_python(output, python_zip)
        if not skip_deps:
            install_dependencies(output)
    manifest = write_manifest(output, python_zip)
    print(f"[完成] 包大小 {sum(f.stat().st_size for f in output.rglob('*') if f.is_file())/1e6:.1f} MB，"
          f"文件数 {manifest['file_count']}")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=str(PROJECT / "tmp" / "usb-bundle"))
    parser.add_argument("--python-zip", default=None)
    parser.add_argument("--skip-python", action="store_true")
    parser.add_argument("--skip-deps", action="store_true")
    args = parser.parse_args()
    try:
        build(Path(args.output),
              python_zip=Path(args.python_zip) if args.python_zip else None,
              skip_python=args.skip_python, skip_deps=args.skip_deps)
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
