# TASK-050 手机任务工作台验证

关联 [Issue #70](https://github.com/IweirdoI/OmniAble/issues/70)。基于主线
`3aaeb67ed27ea716d09cbec1c8e3555e95dfcfa4`，2026-12-01 本地验证。

## 交付范围

桌面主导航「任务」，手机「菜单 → 交代任务」进入；手机菜单可返回对话。
两类任务复用 TASK-042 的 `/agent/tasks` 接口，不新增服务接口、Schema 或依赖。

- 生活通知整理日程、工作资料字段核验；输入目标和文字，或选择 TXT/Markdown（64 KB 内）。
- 显示创建时来源快照、计划、草稿、每步状态、参数、结果与错误。打开任务后焦点落到详情标题。
- 编辑派生草稿，保留来源快照。编辑不会改写既有步骤参数；更改执行内容需新建任务。
- 本次参数单独确认后，才可显式执行最终留痕；拒绝会暂停。恢复只进入等待，不自动执行。
- 运行请求未返回时仍可暂停或接管；已发出的动作可能完成，需核对实际回执。
- 断线后只读取。发送前保存按用户隔离的未确认标记，仅包含动作与任务 ID；丢失回执或刷新失败后阻止继续执行，刷新/重载不会重发 POST。用户核对记录后手动解除等待。
- 使用既有身份与鉴权传输；切换用户丢弃旧视图，迟到响应不能回填新用户。

最后一步目前调用后端 `local:record_submission`，仅在当前服务内记录；未接真实日历或业务系统。
资料和草稿由当前服务任务库保存，不摄取为长期记忆。未确认标记保留至核对完成，不缓存资料正文。

## 自动化与浏览器结果

环境：Windows、Node 24.14.0、Playwright 1.56.1、无头 Microsoft Edge。
隔离 API 使用 memory/hash 和合成模型，不访问真实外部模型；任务 SQLite 位于忽略目录 `tmp/`。

在 `frontend/`：

```powershell
node --test --experimental-test-isolation=none tests/*.test.js
npm run build
```

102 个单元测试通过，构建通过。当前受限进程环境下默认 `npm test` 的子进程启动报 EPERM，
使用同一 Node 测试集的无隔离模式运行，没有删减用例。

独立终端在仓库根目录启动：

```powershell
python frontend/tests/serve_api.py
```

另一个终端在 `frontend/`：

```powershell
$env:VITE_API_TARGET='http://127.0.0.1:18086'
npm run dev -- --host 127.0.0.1 --port 5176 --strictPort
```

在 `frontend/` 验证：

```powershell
$env:FRONTEND_TEST_URL='http://127.0.0.1:5176'
node tests/tasks-browser.cjs
node tests/workbench-browser.cjs
node tests/commands-browser.cjs
```

以上三个浏览器脚本通过。新增脚本已加入 Linux CI 浏览器入口，但未把本机结果写成 CI 通过。

- 390px 完整走生活通知：附资料、回看来源、执行整理、改草稿、拒绝并暂停、重新确认后留痕。
- 工作资料：提取、核验、接管，均调用隔离真实任务 API。
- 断网恢复无新增 POST；模拟服务器接受创建后丢失回执，重载仍阻止重复创建。
- 320/390/768/1440px 无页面横向溢出，顶部控件不重叠。
- 键盘顺序可从目标到文件、资料；390×440 缩小视口时创建按钮可获得焦点并滚入可见区。
- 原工作台手机菜单、焦点返回、聊天输入、面板失败重试、桌面键盘命令回归通过。

![390px 任务详情，全部为虚构资料](images/task-050-mobile.png)

## 尚待人工验收

真实手机：未测。移动 Safari/Android Chrome、真实软键盘弹出与收起需验证。
真实读屏：未测。需用 TalkBack/VoiceOver 验证标题、表单标签、状态播报及确认顺序。
自动化缩小视口与键盘检查不能替代上述验收。Clerk 保持 review，不标记 done。

贡献：123456s-ai；Codex 辅助实现与自动化验证。复用仓库既有 Vue、API、测试工具及任务状态，未引入第三方素材。
