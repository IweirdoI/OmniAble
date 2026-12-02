# 流程录制与可编辑参数化模板

状态：TASK-029 / [Issue #37](https://github.com/IweirdoI/OmniAble/issues/37) 的模板格式与纯逻辑原型（`frontend/src/flow-recorder.js`）。范围是**应用内表单**（工作台内合成表单，[桌面扩展路线图](DESKTOP_AGENT_ROADMAP.md) 第 26 行）；系统表单与原生窗口归 TASK-036。不接 UI、不接真机。

## 1 目标与范围

对应验收句：**在合成表单录一次，模板能预览和修改，换一行输入可重放；焦点漂移、控件消失或版本不兼容时停下；密码字段、原始键流、无关窗口和剪贴板内容不入模板。**

交付四件：`mokoa.flow-template/v1` 模板格式（第 2 节）、录制器（第 3 节）、模板编辑器（第 5 节）、单行重放器（第 4 节）。UI 接线与批量回放（TASK-030）为独立后续任务。

## 2 模板格式

```json
{
  "format": "mokoa.flow-template",
  "version": 1,
  "templateVersion": 2,
  "name": "订单备货录入",
  "formKey": "stock-order",
  "formVersionAtRecord": 5,
  "scope": "in_app:stock-order",
  "recordedBy": "远程-小林",
  "steps": [
    { "stepId": "s1", "kind": "field", "controlKey": "stock-order.product",
      "fieldType": "text", "slot": "productName", "value": null, "preconditions": [] },
    { "stepId": "s2", "kind": "field", "controlKey": "stock-order.quantity",
      "fieldType": "number", "slot": null, "value": 3, "preconditions": [] },
    { "stepId": "s3", "kind": "action", "actionId": "submit_form", "preconditions": [] }
  ]
}
```

字段说明：

| 字段 | 含义 |
|---|---|
| `format` / `version` | 格式标识与 schema 版本，重放前校验 |
| `templateVersion` | 模板自身版本，编辑保存时递增，与表单版本无关 |
| `formKey` / `formVersionAtRecord` | 录制目标与录制时表单版本，重放的前置条件 |
| `scope` | 录制范围（应用内表单），对用户可见 |
| `steps[].controlKey` | 控件语义标识（路线图第 41 行：优先保存控件语义，不可靠定位就停） |
| `steps[].actionId` | 动作 ID，命名对齐 [动作目录](../src/agent/actions.py)（`Action`，actions.py:57-73） |
| `steps[].slot` / `value` | 参数槽（变化字段，重放由每行提供）或常量（沿用录制值） |
| `steps[].preconditions` | 步骤级前置条件，已预留；语义随 TASK-030 评审 |

## 3 录制与隐私边界

- 用户**明确**开始/暂停/继续/结束；未开始时事件被拒，暂停期间事件不进入模板。
- 录制范围 `in_app:<formKey>` 随状态返回，对用户可见；范围外控件只计数量。
- 结构性排除（只留计数、不含内容）：**密码字段、原始键流、剪贴板内容、无关窗口**。引擎只接受提交后的字段值（`field_commit`）；键流事件直接排除。
- 模板属于数据保留契约的 `template` 类别：工作区归属、显式保存、**与执行授权分开存放**、默认不进长期记忆（`src/security/retention.py:95`、[DATA_RETENTION.md](DATA_RETENTION.md) 第 20 行、`retention.py:132` 默认不摄入清单）。保存模板不等于批准任何一次写入（路线图第 9 行）；重放模板不能继承上次批准，授权绑定随 TASK-030 评审。

## 4 单行重放与停止条件

命令录制事件必须携带当前表单的 `formKey`。重放开始后，动作步骤通过调用方传入的
`approveAction` 检查当次授权，无授权会停在该步骤。授权由宿主交互提供，模板不保存授权。

换一行输入重放：槽值由该行提供，常量字段沿用录制值。任何前置不满足即**停在可识别状态**——报告原因、停在第几步、已执行步数；已执行步骤如实保留，不出假回执：

| 停止原因 | 触发 |
|---|---|
| `version_incompatible` | `formKey` 或表单版本与录制时不一致；执行 0 步 |
| `control_missing` | 控件消失或被移除 |
| `focus_drift` | 焦点无法可靠定位到目标控件（漂移/弹窗抢占）——不猜目标 |
| `missing_slot` | 本行缺少某参数槽的取值 |
| `sensitive_control` | 纵深防御：模板被篡改混入敏感控件时重放拒绝 |
| `action_failed` | 表单动作执行失败 |

## 5 模板编辑器

预览（步骤列表、槽名、版本、未保存标记）、删除/移动步骤、字段映射 `mapSlot`/`unmapSlot`（常量 ↔ 参数槽）、重命名、保存（递增 `templateVersion`）。修改发生在工作副本，保存才生效。

## 6 复用点与去向

| 元素 | 复用 / 去向 |
|---|---|
| 动作 ID | TASK-021 动作目录（`src/agent/actions.py:57-73`） |
| 模板存储 | `template` 类别：工作区归属、与执行授权分开（`retention.py:95`） |
| 重放执行记录 | TASK-022 运行记录与幂等语义，TASK-030 批量回放时接入 |
| 控件定位语义 | 路线图第 41 行（UI Automation 语义优先） |
| 记录模板 | [Linnea 的 TASK-035](TEAM_STATUS.md) 合成办公场景可基于本格式 |
| 批量录入 | TASK-030（按模板批量录入并核对每行提交结果） |
| 原生窗口 | [TASK-036 合成原生表单](NATIVE_ORDER_PRACTICE.md) |

## 7 验收样例

标注：〔本地〕`node --test` 已覆盖（11 条）；〔浏览器〕UI 接线后补回归。

- **F1 明确录制生命周期与范围可见**〔本地〕
- **F2 隐私排除**〔本地〕：密码/键流/剪贴板/范围外均不入模板，只有计数报告
- **F3 暂停与继续**〔本地〕
- **F4 编辑器**〔本地〕：预览、删改、映射、命名、版本递增
- **F5 换一行重放成功**〔本地〕：槽值生效、常量沿用
- **F6 版本不兼容停止**〔本地〕：0 步执行
- **F7 控件消失停止**〔本地〕：如实报告已执行步数
- **F8 焦点漂移停止**〔本地〕
- **F9 缺槽值与篡改防御**〔本地〕
- **F10 UI 接线**〔浏览器〕：录制/编辑界面与键盘回归，独立后续任务

## 8 边界与未决事项

- 录制的事件源由应用显式喂入；UI 接线时需定义表单事件桥（哪些控件可录、`field_commit` 的产生时机）。
- 步骤级前置条件字段已预留，语义待 TASK-030 评审；表单版本升级后的模板迁移策略未定。
- 模板落盘位置未定（工作区 scope），落盘实现不得进入长期记忆摄入管线。
- 原生窗口录制与控件定位归 TASK-036；语音触发归 TASK-028。
