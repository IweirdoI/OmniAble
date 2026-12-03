# CodeArts 岗位练习实现与验收记录

本轮在华为云码道 CodeArts Agent IDE 中使用界面显示的 GLM-5.3，以公开主线 `b1db036a35e0367127f37778e9ba998393ca117f` 导出的前端副本开展开发。主仓维护者检查差异后接入，在实际工作台复跑。工具会话保留在本机，仓库记录任务、文件和可复跑证据。

## 订单入口与复核修复

任务输入包括两项验收条件。旧来源已经有回执时，更新来源后再次提交要先提示重核，并保留旧回执。同一版本重复确认防重。三个订单岗位入口要打开同一份练习，并把焦点放在相应标题。旧入口仍进入订单文件。

CodeArts 在副本写入 `ProjectLibrary.js`、`order-verification.js`、`subtitle-correction.js`、`outbound-expression.js`、`project-library.css` 及 `project-library-browser.cjs`。实现调整判断顺序，增加工作入口、程序化焦点和浏览器回归。集成时补上资料不完整时的可读提示及焦点回退，并调整触控按钮尺寸。

## 备货缺货接管

以独立任务把 [TASK-051](https://github.com/IweirdoI/OmniAble/issues/93) 交给同一 IDE。输入是现有 `stock-simulation.js` 状态机、固定订单和验收路径。要求复用现有状态机，提供开始确认、停止和恢复、缺货后人工选择与确认、最终清单，并维持前端本地模拟。CodeArts 写入 `StockPractice.js`、`stock-practice.css`，另在开发副本中加入单独挂载与浏览器检查。

集成时把组件接入「项目资料」，补上键盘焦点转移和返回入口后的状态保留。验收发现选择有效替代品后再切到库存不足的选项，旧选择仍可能有效。最终把确认条件绑定到当前选项，并在实际工作台的浏览器测试中覆盖该路径。独立挂载仅用于开发，最终验收采用工作台入口。

## 独立验收

2026-12-02 在 Windows 11 / Node.js 22.16.0 / Python 3.12.9 验收。前端用 Vite 和 Edge，隔离 API 用进程内记忆、hash 和合成模型。运行指令如下。

```powershell
# 从仓库根目录启动隔离 API
./.venv/Scripts/python.exe frontend/tests/serve_api.py

# 从 frontend 目录在另一个终端启动工作台
$env:VITE_API_TARGET = 'http://127.0.0.1:18086'
node node_modules/vite/bin/vite.js --configLoader runner --host 127.0.0.1 --port 5197 --strictPort

# 从仓库根目录运行浏览器回归
$env:FRONTEND_TEST_URL = 'http://127.0.0.1:5197'
node frontend/tests/project-library-browser.cjs
node frontend/tests/commands-browser.cjs
```

- `npm test` 137 项通过，`npm run build` 通过。
- 项目资料浏览器回归通过，覆盖原有资料流程、来源更新后的复核和旧回执、三个入口的焦点、同一订单练习复用和零业务写请求。
- 390 px 浏览器窗口中用键盘走通备货。停止和恢复保留进度，缺货停在人工决定，库存不足的替代项无法确认，有库存的替代项经确认才写入清单（3/3 项完成）。终态无法反复操作，返回后再进入仍保留结果，练习没有发出业务写请求。
- 指令面板、扫描交互、实时区域公告和拒绝确认浏览器回归通过。`scripts/windows_offline_acceptance.py` 四条合成组件探针通过，真实物理断网、讲述人和单开关硬件仍由 TASK-035 的现场路径验收。
- 此次验收使用工作台本地练习数据。机械臂真机、真实用户试用和 AgentArts 云运行各自需要现场证据。
