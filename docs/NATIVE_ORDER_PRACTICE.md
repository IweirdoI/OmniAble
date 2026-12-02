# Windows 原生表单录制与回放

TASK-036 / [Issue #44](https://github.com/IweirdoI/OmniAble/issues/44) 的合成原生表单原型。使用 Windows PowerShell 5.1、WPF 和 Windows 自带的 UI Automation。支持脚本启动的指定本地订单表单，复用 TASK-029 的模板格式和 TASK-030 的行参数与结果核对语义。尚未接入浏览器批量执行入口。

在 Windows 交互桌面打开 PowerShell，进入仓库根目录。使用虚构资料执行：

```powershell
$nativeTemplate = Join-Path $env:TEMP ('omni-native-' + [guid]::NewGuid() + '.json')
powershell.exe -NoProfile -STA -File scripts/native_order_practice.ps1 -Mode Record -TemplatePath $nativeTemplate
powershell.exe -NoProfile -STA -File scripts/native_order_practice.ps1 -Mode Replay -TemplatePath $nativeTemplate -ProductName 'Fictional box' -Quantity '3'
```

录制时选中脚本创建的合成窗口，手动填写商品和数量并提交。录制器核对新的合成回执与当前字段，只保存字段映射和提交动作，不保存输入值、原始键流、密码、剪贴板、窗口句柄或执行许可。回放先在控制台预览目标、字段和动作。输入 `APPROVE` 后切回这次启动的目标窗口。按住 Escape 可在下一次 UIA 操作前停止。已发出的提交需要核对实际回执。

定位绑定当次进程、窗口句柄、标题、表单版本、控件 `AutomationId` 和角色。移动、缩放不会改变控件身份。前台切换、控件歧义、密码、控件不可用、输入桌面不可访问会停止。适配器只认自己按当前权限启动的合成进程，不提供任意窗口句柄、键盘注入、提权或自动恢复。支持文字 `ValuePattern`、按钮 `InvokePattern` 和文本回执。其他控件、跨应用操作、高权限应用和系统对话框不在支持范围内。

结果必须包含新回执 ID 和本行核对内容。调用后缺少回执或无法再读取窗口时返回 `needs_review`，不会重试。脚本不写真实订单，也不摄取长期记忆。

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
- 锁屏和高权限界面仍待实测，浏览器批量入口未接线。Clerk 保持进行中。
- 本机旧环境变量 `LIB` 指向已不存在的 Visual C++ 目录。运行验证前只在本次终端清除该变量，Windows 账户配置未改动。

实现与脚本由 123456s-ai 贡献，Codex 辅助实现和验证。复用仓库流程模板与 Windows 内置组件，未增加依赖或第三方素材。
