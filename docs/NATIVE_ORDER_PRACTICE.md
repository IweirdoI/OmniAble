# Windows 原生表单录制与回放

TASK-036 / [Issue #44](https://github.com/IweirdoI/OmniAble/issues/44) 的合成原生表单练习。使用 Windows PowerShell 5.1、WPF 和 Windows 自带的 UI Automation。支持脚本启动的指定本地订单表单，复用 TASK-029 的模板格式和 TASK-030 的批量回放引擎。

在 Windows 交互桌面打开 PowerShell，进入仓库根目录。使用虚构资料执行：

```powershell
$nativeTemplate = Join-Path $env:TEMP ('omni-native-' + [guid]::NewGuid() + '.json')
powershell.exe -NoProfile -STA -File scripts/native_order_practice.ps1 -Mode Record -TemplatePath $nativeTemplate
powershell.exe -NoProfile -STA -File scripts/native_order_practice.ps1 -Mode Replay -TemplatePath $nativeTemplate -ProductName 'Fictional box' -Quantity '3'
```

录制时选中脚本创建的合成窗口，手动填写商品和数量并提交。录制器核对新的合成回执与当前字段，只保存字段映射和提交动作，不保存输入值、原始键流、密码、剪贴板、窗口句柄或执行许可。回放先在控制台预览目标、字段和动作。输入 `APPROVE` 后切回这次启动的目标窗口。按住 Escape 可在下一次 UIA 操作前停止。已发出的提交需要核对实际回执。

定位绑定当次进程、窗口句柄、标题、表单版本、控件 `AutomationId` 和角色。移动、缩放不会改变控件身份。前台切换、控件歧义、密码、控件不可用、输入桌面不可访问会停止。适配器只认自己按当前权限启动的合成进程，不提供任意窗口句柄、键盘注入、提权或自动恢复。支持文字 `ValuePattern`、按钮 `InvokePattern` 和文本回执。其他控件、跨应用操作、高权限应用和系统对话框不在支持范围内。

结果必须包含新回执 ID 和本行核对内容。调用后缺少回执或无法再读取窗口时返回 `needs_review`，不会重试。脚本不写真实订单，也不摄取长期记忆。

## 从项目资料运行批次

录制一条合成订单后，在「项目资料 → Windows 原生批量录入」选择刚保存的模板和 CSV。CSV 表头为 `productName,quantity`，例如：

```csv
productName,quantity
Fictional box,3
虚构茶杯,2
```

检查预览并下载 `native-order-batch.json`。在仓库根目录运行：

```powershell
node scripts/native_order_batch.mjs "$env:USERPROFILE/Downloads/native-order-batch.json"
node scripts/native_order_batch.mjs "$env:USERPROFILE/Downloads/native-order-batch.json" status
```

浏览器只在当前页面读取文件、预览和生成下载文件。终端输入 `START` 核对整批，每一行另输 `APPROVE`，随后切到终端显示的合成窗口。直接回车退出。确认、失焦或关闭只作用于当前行。结果不明时，根据实际证据输入 `CONFIRMED` 或 `REJECTED` 后才继续。前置失败的行留有失败记录，这个练习不会自动重试失败行。

本机批次执行器逐行使用 TASK-030 的提交意图、回执和恢复规则。结果写入原批次文件旁的 `.run.json`，仅使用虚构资料。退出后用**同一批次文件**恢复，重新核对并批准下一行，成功行不重复提交。运行中另一个终端启动同一批次会被 `.run.json.lock` 拦截。进程被强制关闭时，先确认锁文件内 PID 与本机批次进程及其合成窗口均已结束，移除遗留的 `.lock` 文件，保留 `.run.json`，再查看 `status` 并核对。未知记录不会转成待执行。

## Windows 验证

```powershell
powershell.exe -NoProfile -STA -File scripts/native_order_practice.ps1 -Mode VerifyScope
powershell.exe -NoProfile -STA -File scripts/native_order_practice.ps1 -Mode Verify
powershell.exe -NoProfile -STA -File scripts/verify_native_order_cli.ps1
```

- `VerifyScope` 读取实际 WPF 窗口标识、控件 ID 和密码属性，并检查后台窗口拒绝进入写操作。此检查不切换前台。
- `Verify` 仅操作自己创建的虚构窗口，验证录制模板、无写入预览、移动缩放后的第二行、焦点切换、歧义、密码和缺少回执。需可独立使用的前台 Windows 会话。
- 2026-12-03 在本机 Windows 交互桌面，`Verify` 连续两次通过全部七项。真实 WPF 订单经过录制生成参数槽，预览前后回执不变，移动缩放后回放第二行并读到新回执，密码与歧义控件被拒绝，切到另一个窗口后不写入，缺少回执时进入待核对。`VerifyScope` 也确认了窗口身份、五个控件的 ID 和原生密码标记。
- 独立的 `Record` / `Replay` 命令也通过真实进程端到端验证。录制保存了只含槽位的临时 JSON。新的回放进程读取该模板，先预览预期目标、商品和数量，拒绝时不执行，批准后返回 `verified` 和新回执 ID。测试使用 UIA 驱动虚构窗口，未安排人员试用。
- 390px 浏览器回归覆盖键盘入口、拒绝无效数量、正确预览、下载、返回焦点以及无写请求。任务引擎专项 29 项、完整前端 140 项测试和构建通过。
- Windows 使用浏览器下载的两行虚构批次执行。第一行收到回执后退出，重新启动同一批次即预览第二行。逐行重新确认后，两行均有不同回执且尝试次数都是 1。另一次本机进程未返回回执时，账本保留成功的第一行，将第二行标记为待核对，避免自动重发。
- 实际 Windows 锁屏、高权限界面和真实人员试用未验证。前台保护会拒绝非默认输入桌面和未经绑定的窗口，当前练习不会启动较高权限进程。

![390px 批次导入与预览](images/native-order-batch-390.png)
- 本机旧环境变量 `LIB` 指向已不存在的 Visual C++ 目录。运行验证前只在本次终端清除该变量，Windows 账户配置未改动。

实现与脚本由 123456s-ai 贡献，Codex 辅助实现和验证。复用仓库流程模板与 Windows 内置组件，未增加依赖或第三方素材。
