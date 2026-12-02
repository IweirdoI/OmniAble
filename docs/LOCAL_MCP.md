# 只读本地 MCP 验证（TASK-037 / Issue #45）

这是显式授权的开发适配器。默认桌面宿主仍然禁止执行插件代码；未接入 API 自动启动、
启动恢复或默认聊天配置。没有增加依赖、存储 Schema、文件、网络或记忆授权。

## 运行与边界

已有 Windows 开发 Python 环境，在仓库根目录执行：

```powershell
python scripts/probe_local_mcp.py --allow-trusted-local
python -m pytest tests/test_local_mcp.py tests/test_plugin_host.py tests/test_plugin_package.py tests/test_actions.py tests/test_retention_boundaries.py tests/test_offline_profile.py -q
```

探针只启动仓库内已审阅的 `plugins/samples/local-mcp` 回显服务；私钥、签名包、SQLite 和
空工作目录均在临时目录，退出清理。密钥临时生成，不加入用户永久信任根。运行不需模型、
公网、Node、额外 MCP SDK 或服务令牌。首次安装 Python 依赖仍按 Windows 开发指南进行。

这不是操作系统沙箱。受信任进程仍具有当前 Windows 账号的系统权限，空工作目录、最小环境
和 MCP 目录裁剪不构成文件/网络隔离。**不能用本例运行任意第三方服务**，不能因其声明
`readOnlyHint` 就认为进程受限。未知服务须等待 TASK-024 的隔离验收与独立授权；此任务没有
开放通用子进程执行或更改默认插件执行关闭策略。

## 接入与权限映射

`LocalMCPProvider` 在宿主显式启用 `allow_trusted_stdio=True` 时才可创建；与
`allow_trusted_python=True` 互斥。命令由本机操作者提供绝对路径及参数列表，不取自模型、
服务描述或发现结果，不经过 shell。默认宿主和既有 API 调用都没有启用这个开关。

启动前重新验证 `.mko` 签名、信任根和宿主版本；核对已安装插件的 ID、版本、启用状态，
并比较已安装清单与本次验签快照。采用安装时动作清单与运行时 `allowed_actions` 的交集：

- 仅显式 `mutates: false`、动作能力列表为空的工具可见。首版不支持任何文件、网络、
  剪贴板、桌面或记忆能力；即使包已声明能力、MCP 标注只读，也会过滤这些动作。
- 工具名、参数 Schema 必须与签名清单匹配；服务新增的工具、名称重复、Schema 不符不会
  获得授权。说明文字及初始化 `instructions` 不成为策略或系统指令。
- 首版只支持封闭对象、字符串字段、必填字段；检查额外键、类型和大小。参数以原字段名
  映射到 `tools/call.arguments`。其他 Schema 不冒充已支持。
- 仅接收文本结果；不打开资源链接，不支持采样、roots、提示词、服务端请求或远程传输。

通过既有 `Action` / `register_action` 注册为 `plugin.<id>.<action>`。
模型目录、聊天和直接动作分发使用原来的 `tools_for_model` / `dispatch_action`，无需修改
聊天循环。每次执行还要检查安装版本、启用状态与清单；不能只依赖发现时的结果。

`PluginHost` 仅增加显式的 stdio 开关和提供者生命周期绑定。停用、升级、回滚、关闭宿主
会注销对应动作并终止已绑定服务；重新启用不会自动启动进程，需操作者重新连接。

## 协议与失败处理

首版固定 MCP `2025-06-18`：`initialize → notifications/initialized → tools/list → tools/call`，
使用 UTF-8 换行分隔的 JSON-RPC 2.0。协议版本不符直接断开。只支持单页目录；收到目录变更
通知时停止，要求显式重新连接核对，不自动接纳新工具。

单条消息最多 64 KiB、缓冲最多 32 条，字符串参数最多 8 KiB。写管道和读响应均有超时；
异常退出、错配回执、协议错误、越限、超时或不支持的结果会报告失败、停用并清理，不重试。
不会把失败写成成功或重放原调用。取消或停用不能撤回已经发出的动作，因此仅允许受信任的
纯只读服务。stdout 仅处理协议，stderr 丢弃，不落原文日志，不进入长期记忆。

## 实际验证与待验收

2026-12-01，Windows、Python 3.12、本地主线 `56458a3`。真实 stdio 子进程、临时 Ed25519
签名包及 SQLite；不使用模型替身来代替协议或权限验证。

针对性回归：120 项通过（MCP、宿主、签名包、动作分发、保留边界及离线配置），包括中文
参数、默认禁止启动、运行策略裁剪、越权工具/只读标注不提升权限、版本/Schema 不符、超大
消息、超时、异常退出、服务端请求、资源链接拒绝、执行中停用、关闭清理和环境不透传密钥。
既有 FastAPI/Pydantic 弃用警告及重复 ZIP 测试警告如实保留。

送审后自查确认：合法 `_id` 参数不能覆盖绑定工具名（已随 #89 合并修复，本次保留该实现
与回归）；本次补齐已收到目录变更时在发送下一次请求前阻止调用，以及异常握手能力字段
返回可读协议错误并清理进程的两项回归。

探针的实际输出应包含 `ok`、`signed_package_verified`、`unicode_dispatch_passed`、
`disable_removed_actions`、`process_stopped`、`temporary_workdir_removed` 均为 true。

没有在新装的干净 Windows 或物理断网环境复验；没有测试恶意第三方服务的系统隔离。
本地探针通过不等于这些验收通过，Clerk 保持 review，由维护者确认后续验收。

## 来源

实现与样例：123456s-ai，Codex 辅助；沿用仓库 Apache-2.0，无新增第三方代码或依赖。
协议依据官方固定版本文档：[stdio](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports)、
[生命周期](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle)、
[工具](https://modelcontextprotocol.io/specification/2025-06-18/server/tools)。
