# 代码解释与依赖图联动到源码

状态：TASK-033 / [Issue #41](https://github.com/IweirdoI/OmniAble/issues/41) 的解释层交付，构建在 [只读代码图](CODE_GRAPH.md)（TASK-032）之上。本轮交付 `src/code_graph/explain.py` 与 CLI；工作区"点击回代码行"视图为独立后续 UI 任务（对接范围里的"代码解析插件视图、工作区源码导航"），本地模型适配只定义注入接口。

## 交付

- `src/code_graph/explain.py`：`collect_issues`（跨文件问题清单）、`explain_node`（单节点解释）、`check_fresh`（过期判定）；解释输出为 `mokoa.code-explain/v1` 结构化 JSON。
- CLI 扩展：`scripts/code_graph.py --issues`、`--explain <node_id>`（未知节点返回 exit 2 + 结构化错误）。
- 测试：`tests/test_code_graph_explain.py` 8 条，覆盖全部验收句。

## 三类信息分层

| 层 | 内容 | 来源 |
|---|---|---|
| 解析事实 | 定义、所属模块、导入/被导入、调用/被调用，**每条带 `path/line/endLine` 锚点** | TASK-032 解析器（`Node.line/end_line`、`Edge.line`，graph.py:49-70） |
| 模型推断 | 可注入的本地模型客户端 `model(prompt) -> str`；**提示词只含事实摘要（名称/关系/位置），不含源码文本**；未接模型时 `unavailable`，调用失败降级 `model_error`，不冒充结论 | 本地模型适配（未选型，见边界） |
| 未知 | `dynamic_call`（无法静态解析的调用）、`invalid_relative_import`、`external_target`（仓库外依赖）显式列出 | 解析器诊断 |

## 跨文件问题与行号锚点

`collect_issues` 输出的每条问题锚到真实代码行：

- **循环导入**：模块导入子图上的强连通分量（迭代式 Tarjan，规模 ≥2），锚到环内每条 `import` 语句所在文件与行；
- **模块名冲突**：同一模块名映射到多个文件，锚到各文件首行；
- 动态调用、语法错误、越界相对导入逐条锚行。

验收句"至少两个跨文件问题能点回正确代码行"由循环导入与模块名冲突两类承载，测试断言具体行号（如 `pkg/a.py:1`、`pkg/b.py:1`、`util.py:1`、`util/__init__.py:1`）。

## 单节点解释与跳转

`explain_node(graph, node_id)` 返回该函数/类/模块的事实列表：`called_by` / `imported_by` 的锚点落在**对方文件**的调用/导入行（如 `helper` 被 `pkg/a.py:5` 调用），`calls_out` / `imports_out` 的锚点落在本文件调用行——即"从边跳到对应版本的源码"。未知项不混入事实；相关跨文件问题随解释返回（按涉及文件过滤）。

## 过期判定与重新生成

解释在 `freshness.files` 记录涉及文件的 SHA-256，并记录节点行号快照。`check_fresh(explanation, session)` 复用 TASK-032 的会话刷新（graph.py:494-517）：有变化即重建图并返回 `{fresh, changedFiles, nodeMoved, nodeMissing}`。重新生成 = 对新图再次 `explain_node`，锚点自动对齐新行号；测试覆盖"b.py 顶部加两行 → 定义行 3→5、对方调用点不变"的场景。

## 预算与键盘可读列表

- 预算 `maxFacts`（默认 12）/`maxIssues`（默认 20）；**定义事实永远保留**，截断时 `factsTruncated/omitted` 计数可见，对齐 [上下文预算](../src/agent/context.py) 的可见截断口径（TASK-019）。
- `collect_issues` / `explain_node` 的输出就是键盘可读依赖列表的数据形态（编号步骤 + 锚点），工作区视图可直接渲染；列表交互与点击跳转归 UI 任务。

## 只读与断网保证

- 与解析器一致：不 import、不执行、不写目标项目（测试沿用顶层 marker 夹具）；解释全流程在 `socket.socket` 被禁用的情况下可用。
- 断网不外发源码：解释路径自身无任何网络调用；模型提示词经测试断言不含源码文本（`return helper()`、`return 1`、`class Process` 均不出现在提示词）。未来接入真实本地模型时，出站边界仍按 [出站脱敏](OUTBOUND_PRIVACY.md) 与 TASK-019 预算评审。

## 验证

```powershell
./.venv/Scripts/python.exe -m pytest tests/test_code_graph.py tests/test_code_graph_explain.py -q
& ./.venv/Scripts/python.exe scripts/code_graph.py --root tests --issues
& ./.venv/Scripts/python.exe scripts/code_graph.py --root tests --explain "symbol:code_graph/graph.py:build_graph"
```

## 验收对照

- ≥2 个跨文件问题点回正确代码行〔本地〕：循环导入 + 模块名冲突锚点断言到具体行；
- 区分解析事实 / 模型推断 / 未知〔本地〕：三层结构，无模型时推断 `unavailable`；
- 源文件变化后旧解释标过期、重新生成对齐新图〔本地〕：`check_fresh` + 重生成（行号 3→5）；
- 超预算可见截断〔本地〕：22 条事实截到 5 条，省略 17 条可见；
- 断网不外发源码〔本地〕：socket 禁用全流程 + 提示词无源码断言；
- 键盘可读依赖列表与点击回行视图〔浏览器〕：数据形态已就绪，UI 为独立后续任务。

## 边界与未决事项

- 本地模型未选型、未验证真实推理质量；当前交付在无模型时即为完整可用路径（路线图第 28 行"无模型时仍可查图"）。
- 工作区视图与点击跳转 UI、HTTP API 暴露（api/server.py）为独立任务，避免与进行中的前端工作冲突；本轮无前端改动。
- 插件宿主（TASK-024）接入与进程级隔离仍是宿主任务的边界，本模块保持仓库内分析器定位。
- 类属性调用等部分动态场景维持 TASK-032 口径，列未知不猜测。
