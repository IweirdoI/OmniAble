# 按模板批量录入与逐行核对

状态：TASK-030 / [Issue #38](https://github.com/IweirdoI/OmniAble/issues/38) 的纯逻辑原型（`frontend/src/batch-replay.js`）。首个闭环按交付要求取 **CSV + 虚构业务表单**；模板消费 [mokoa.flow-template/v1](FLOW_TEMPLATE.md)（TASK-029，PR #84 定义的格式契约）。不接 UI、不接真机。

## 1 目标与范围

对应验收句：**录一行后回放十行；含一行无效、一行外部提交结果未知、中途关闭并恢复。成功、失败、待核对分别可查；不重复提交已成功行，不确定行经核对再继续。**

交付五件：CSV 解析（表头 = 参数槽映射）、预检（版本兼容 + 每行必填槽位）、预览（前几行映射）、确认门（确认本批目标/记录数后才可执行）、逐行执行引擎（暂停/取消/核对/继续/改值重试）。

不做的事：UI 接线（独立后续任务，交互按 [ORDER_VERIFICATION.md](ORDER_VERIFICATION.md) 无障碍模式）；外部桌面录入归 TASK-036；持久化恢复走 TASK-022 运行记录（本原型为会话内 close/resume 语义）。

## 2 批量流程

```text
CSV → parseCsvRows → precheck（版本 + 必填槽位）→ preview(前 n 行) → confirmBatch
  → runNext/runAll 按行执行 → 遇外部结果未知 → needs_review 停批
  → resolveReview(confirmed/rejected) → 继续剩余行
任意时刻：pause/resume（中途关闭并恢复）、cancelBatch（剩余行标记取消）、
          updateRowValues + retryRow（改值重试失败行）
```

## 3 每行状态机与查询

| 状态 | 含义 |
|---|---|
| `pending` | 未执行；批次取消后变 `cancelled` |
| `success` | 全部步骤执行且提交回执明确 |
| `failed` | 行内失败（无效值/缺槽位/控件问题/动作失败），`reason.code` 可定位 |
| `needs_review` | 外部系统受理但回执未到——**不冒充成功/失败**，等待人工核对 |

`snapshot()` 按 `success / failed / needs_review / pending / cancelled` 分别给出计数与逐行明细（状态、原因、执行次数、输入值）——"成功、失败、待核对分别可查"。

## 4 关键语义

- **确认门**：未 `confirmBatch` 不得执行；确认固定"本批 N 行"的记录数预期。跨重启恢复后批次回到"未确认"，需重新核对授权才继续执行。
- **步骤级账本**：每行记录逐步事实（`ok / submitted / result_unknown / failed`，每步只保留当前状态）；重试从账本断点续跑，已提交动作与已成功步骤永不重复执行。
- **逐行隔离**：一行失败不拖垮整批；失败行记录原因后继续后续行。
- **不重复提交**：成功行在恢复、重跑、重试任何路径下都不会再次执行（测试断言表单提交计数恰好 9 = 10 行 − 1 行填写校验即失败）。
- **区分结果未知**：两类情况都转 `needs_review` 并停批——外部"已受理、回执未到"（`external_result_unknown`）与"已提交动作后后续步骤失败"（`submitted_then_failed`）；`resolveReview(confirmed/rejected)` 给出结论后才继续，重复核对返回首次结论（幂等）。
- **改值重试 + 重授权**：失败行 `updateRowValues` 修正后 `retryRow` 必须携带 `reconfirmed: true`（重试前重新核对授权与参数）；已提交动作的行拒绝直接重试（`review_required`），只能走人工核对；成功行不可改值、不可重试。
- **跨重启恢复**：`exportState()` 导出逐行状态/账本/游标；可传 `savedState`，也可传 `storage` + `storageKey` 自动持久化并在新引擎实例中恢复。不把任何行重置为待执行；保存时正在执行的行视为中断，转 `needs_review`（`interrupted_restart`）。
- **暂停/取消**：暂停恢复后从未完成行继续；取消把剩余行标记 `cancelled`，已完成行保留事实。

## 4.1 复审整改对照（2026-11-30）

复审意见（Clerk 记录，086f74d 复审）→ 本轮修复：

| 复审发现 | 修复 |
|---|---|
| 提交动作成功后，后续字段定位失败，整行被标失败，重试会再次提交 | 步骤级账本：已提交动作记入 `committedSubmissions`；提交后再失败整行转 `needs_review`（`submitted_then_failed`），重试被拒（`review_required`） |
| 新引擎实例把行恢复成待执行 | `exportState()` + `savedState`，或 `storage` + `storageKey` 自动持久化；已提交账本/行状态原样恢复；running 行转 `needs_review`（`interrupted_restart`）；恢复后需重新确认 |
| 区分结果未知 | `external_result_unknown` 与 `submitted_then_failed` 均转待核对并停批，不冒充成功/失败 |
| 重试前重新核对授权与参数 | `retryRow` 必须携带 `reconfirmed: true`；账本断点续跑，改值须经 `updateRowValues` |

## 5 复用与去向

| 元素 | 复用 / 去向 |
|---|---|
| 模板格式 | [mokoa.flow-template/v1](FLOW_TEMPLATE.md)（TASK-029 / PR #84）；本模块内置最小校验，合入后与其 `validateTemplate` 整理为单一来源 |
| 幂等与恢复语义 | TASK-022 运行记录（`src/agent/run_store.py`）：恢复跳过已完成步骤、外部结果未知转人工核对 |
| CSV 行映射 | "表格行映射"对接范围；表头即参数槽 |
| 批量执行记录 | 正式实现落 TASK-022 运行记录（每行一个步骤组），本原型用最小事件日志 |
| 外部桌面录入 | [TASK-036 Windows 原生表单练习](NATIVE_ORDER_PRACTICE.md) 复用该引擎、意图和恢复模型 |
| UI 接线 | 独立后续任务（预检/预览/确认/逐行状态表格） |

## 6 验收对照

- 录一行后回放十行〔本地〕：CSV 十行、模板三步/行全部走通；
- 一行无效〔本地〕：`quantity = -1` 被表单校验拒绝，该行 `failed/invalid_value`，其余行不受影响；
- 一行外部提交结果未知〔本地〕：转 `needs_review` 并停批，不冒充成功/失败；
- 中途关闭并恢复〔本地〕：执行 3 行后暂停/恢复，已完成行 `attempts` 恒为 1；
- 成功、失败、待核对分别可查〔本地〕：`snapshot().counts` 与逐行明细；
- 不重复提交已成功行〔本地〕：`submittedCount` 恰为 9，重跑零提交；
- 不确定行经核对再继续〔本地〕：`resolveReview` 两种结论 + 幂等。

`node --test` 共 17 条（新增 14 + 复审整改 3），全部通过。

## 7 边界与未决事项

- CSV 解析覆盖引号包裹/转义/空单元格（空值视为缺槽位）；多表头重复、编码异常等复杂输入的容错在 UI 接线时评审。
- 会话内 pause/resume 是内存态；跨重启恢复按 TASK-022 运行记录实现，落盘位置与恢复界面为后续任务。
- 外部提交的"回执未到"由表单夹具模拟；真实外部的查询/对账接口在接入真实业务时定义。
- 批量执行的任务级确认（一次确认覆盖整批）与逐行授权的关系，随 [通用任务委托设计](ASSISTANT_DESIGN.md) 的执行确认契约评审。

### 2026-12-01：提交意图与存储失败保护

配置 storage/storageKey 时，动作执行前先保存 `submitting` 步骤及 running 行状态。进程在外部提交与回执保存之间中断后，恢复为待核对，不能自动再次提交；动作抛错也视为结果未知。人工核对结果不成立后，才清除未确认的提交意图并允许按原授权流程重试。

状态写入失败会返回 `persistence_failed`，停止本实例后续执行；保存意图失败不会调用外部动作，回执保存失败也不会冒称执行已可靠落盘。恢复存储后需重新加载并核对结果。未配置持久化的内存模式仍不提供跨进程恢复保证。

Windows 验证：`node --test --test-isolation=none tests/batch-replay.test.js` 20 项通过；前端全量 112 项通过，`npm run build` 通过。只使用合成表单，没有向真实业务系统提交。复审所提批次/模板/表单版本和行身份的恢复校验仍待补齐；本次不宣称 TASK-030 全部验收完成。


### 2026-12-01：恢复绑定校验

导出状态包含批次标识（batchId，默认使用 storageKey）、完整模板快照、表单键和版本。恢复时按顺序核对行 ID 与参数值，并校验游标、行状态、步骤账本和提交计数。不匹配或损坏时抛出明确错误，保留原存档；不能以空批次继续。人工核对结论也随状态导出，重启后重复核对仍返回原结论。

兼容性：旧存档缺少绑定信息时拒绝自动恢复，须人工核对后使用新格式。调用方应提供稳定且唯一的 batchId/storageKey；仅内存模式不提供跨进程身份保证。恢复需传入当前预期行数据（包括已授权的修订），不同参数不能套用旧执行记录。本轮专项 24 项、全量前端 116 项测试通过；仍仅为合成表单原型。

存储中出现更新记录时，旧实例会停止写入和提交。此检查适用于顺序写入的旧页面，
真实业务跨窗口并发仍需要宿主事务和外部幂等键。改值重试会重新填入该行全部字段，
以适应表单被其他行修改或重启重新加载的情况。
