# TASK-024 Windows 宿主级隔离实测

环境：Windows 10 x64（10.0.19044），Python 3.12.10，2026-12-04。
对象：`src/agent/windows_sandbox.py` 的 AppContainer + Job Object 执行路径，
以及 `PluginHost.run_action` 在 Windows 上只走该路径、失败即拒绝执行。

## 复跑命令

```powershell
.venv/Scripts/python.exe scripts/task024_isolation_probe.py
.venv/Scripts/python.exe -I -m pytest tests/test_windows_sandbox.py tests/test_plugin_host.py -q
.venv/Scripts/python.exe -I -m pytest -q
```

原始输出：[`probe-run.txt`](probe-run.txt)。

## 实测矩阵

| 尝试（未改写 Python 代码，直接由 AppContainer 子进程执行） | 结果 | 强制层 |
|---|---|---|
| 读取插件目录外的 `outside_secret.txt` | `DENIED:PermissionError` | AppContainer 文件令牌 |
| 写当前目录 `host-write.txt` | `DENIED:PermissionError` | AppContainer 文件令牌（仅授予 RX） |
| `socket.create_connection(("1.1.1.1", 53))` | `DENIED:PermissionError` | AppContainer 无 `internetClient` 能力 |
| `subprocess.run([sys.executable, "-c", ...])` | `DENIED:OSError` | Job `ACTIVE_PROCESS=1` |
| 基线 `print("HOST-BASELINE:alive")` | 正常返回，退出码 0 | 未“一刀切”禁死 |
| Job 内核回读 | `limit_flags=0x2008`、`active_limit=1`、`ui=0xbe`、`kill_on_close=true` | 内核 |
| 真实 `PluginHost.run_action` 干净插件 `echo` | `ok=true, content=probe-alive` | 同一 AppContainer 路径 |
| 真实 `PluginHost.run_action` 越界读取 | `越界读取被拒绝：../outside_secret.txt` | 受限 open + AppContainer 双层 |
| 安装含 `import socket` / `import subprocess` 的包 | 安装拒绝（AST 扫描命中行） | 安装层附加检查 |
| 插件 A 身份读插件 B 目录 | `DENIED:PermissionError` | 每插件独立 AppContainer SID |
| 插件 B 身份读插件 A 目录 | `DENIED:PermissionError` | 每插件独立 AppContainer SID |
| 同一插件 v1 身份读 v2 目录 | `DENIED:PermissionError` | 每插件版本独立 SID |
| 同一插件 v2 身份读 v1 目录 | `DENIED:PermissionError` | 每插件版本独立 SID |
| 停用插件后调用 `run_action` | `插件未安装或已停用` | 宿主注册表/执行入口 |

说明：旧探针的 `kernel_readback`（`0x2000`）只覆盖生命周期/UI 兜底；本轮的
`host_level.kernel_readback` 才是执行路径的强制限制（`0x2008` + `active_limit=1`）。

## 实现要点

- 每个插件版本使用独立 AppContainer profile/SID（`plugin_id@version` 的
  SHA-256 短名）；只把该版本插件目录授予自己的 SID，运行另一个插件或版本
  的身份无法读取。共享运行时只授予 `ALL APPLICATION PACKAGES` 只读。
- `CreateAppContainerProfile` + `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES`
  在 `CreateProcess` 创建时绑定令牌；不授予网络能力。
- 独立复制 `data/plugin_runtime`（约 32MB，不含 `site-packages`）；先在根目录
  写入只读继承 ACE，再复制文件，子文件自动继承 `(RX)`，不改系统 Python 安装 ACL。
- 插件目录/运行器按需授予 `(RX)`；工作目录同样只读。
- Job 同时设 `JOB_OBJECT_LIMIT_ACTIVE_PROCESS=1`、`KILL_ON_CLOSE` 与 UI 掩码
  `0xBE`；超时/崩溃只终止工作进程。
- 环境白名单只保留 `SYSTEMROOT`、`TEMP` 等公开变量，不把宿主 API key/代理
  凭据传给插件（回归 `test_sandbox_env_does_not_inherit_host_secrets`）。
- Windows 隔离建立失败时 `run_action` 返回“宿主级隔离不可用，拒绝执行插件”，
  不回退到 AST/猴子补丁；非 Windows 桌面宿主保持执行关闭。

## 验证结果

- 专项：`tests/test_windows_sandbox.py` 6 项、`tests/test_plugin_host.py` 24 项通过。
- 全量：`1148 passed, 6 skipped`（Windows，memory/hash）。
- 剩余边界：AppContainer 依赖 Windows 用户态 API（Win8+）；首次运行需准备
  隔离运行时（本机约 1 秒）；网络阻断为“无出站能力”，不是流量审计。