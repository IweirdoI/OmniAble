# 离线普通话语音操控与可打断播报

状态：TASK-028 / Issue #36 原型接入。Windows SAPI 的真实离线合成/识别链路已接通；
真实麦克风、噪声、发音差异和断网现场仍待目标机验收，不能用浏览器文字回退或合成 WAV
探针代替。

## 1 交付边界

- **离线引擎**：Windows `System.Speech`（SAPI）通过
  [`scripts/voice/windows_sapi.ps1`](../scripts/voice/windows_sapi.ps1) 在内存中完成
  PCM WAV ↔ 文本；不依赖网络或云端语音服务。
- **对话层**：[`frontend/src/voice-control.js`](../frontend/src/voice-control.js)
  区分听写与命令，处理唤醒/免手持、重说、更正、低置信度候选、字幕、语速、打断播报、
  停止执行和确认门。
- **界面**：[`frontend/src/VoicePanel.js`](../frontend/src/VoicePanel.js) 提供麦克风录音、
  字幕、文字/键盘回退、语速、选择项、停止按钮和本轮指标。
- **语音任务写入**：语音“新建任务”打开草稿；听写进入目标/资料，“校对”只回读；
  “确认”需要第二次明确确认后才 `POST /agent/tasks` 创建真实任务；“停止执行”会暂停
  已创建任务。该链路使用产品任务 API，不绕过确认门。
- **接口**：[`api/voice.py`](../api/voice.py) 提供能力查询、识别和合成；音频只在请求
  内存中传递，不写磁盘、不写日志。
- **未交付**：真实 USB/蓝牙麦克风矩阵、不同方言/语速发音人、Windows 断网真机结果、
  真实任务成功率/误触发/停止延迟分布。它们保持验收缺口，不用模拟结果替代。

## 2 本地使用

Windows 11 / Windows PowerShell 5.1，已安装中文 SAPI 语音（例如
`Microsoft Huihui Desktop`）。启动本地 API 与前端后：

1. 打开“语音”；首次使用麦克风时由浏览器请求权限。
2. 普通“开始聆听”是按住式流程：说完点“停止并识别”。
3. “免手持”先要求说唤醒词“小助手”，检测到停顿后自动停止录音并识别；同一会话内
   后续命令可省略唤醒词。
4. 任何时刻都可以用“文字/键盘替代”输入同一句话；无麦克风、权限被拒或 SAPI 不可用时
   此通路不受影响。
5. “停止播报”只取消当前音频；“停止执行”才向已注册执行动作发出停止请求，并在指标里
   记录从收到命令到动作完成的延迟。

能力自检：

```powershell
./.venv/Scripts/python.exe -c "from src.voice.windows_sapi import SapiEngine; e=SapiEngine(); print(e.capabilities()); print(e.voices())"
```

真实离线回路探针（合成 WAV → 识别，不依赖麦克风）：

```powershell
./.venv/Scripts/python.exe -c "from src.voice.windows_sapi import SapiEngine; e=SapiEngine(); w=e.synthesize('打开任务')['audio']; print(e.transcribe_wav(w, phrases=['打开任务','停止执行','确认提交']))"
```

## 3 命令与安全语义

| 输入示例 | 解释 |
|---|---|
| 小助手，打开任务 / 打开项目 / 打开命令面板 | 只调用已注册的界面动作 |
| 停止执行 / 停止任务 / 停下 | 发出停止执行，记录延迟；不自动重发 |
| 停止播报 / 别说了 / 打断 | 只取消当前音频播放 |
| 重说 / 再说一遍 | 重播上一条播报 |
| 新建任务 | 打开语音任务草稿；后续听写依次进入目标和资料 |
| 校对 / 检查 / 读一遍 | 只回读目标和资料，不创建任务 |
| 确认（在语音任务草稿中） | 第一次只建立待确认；第二次才创建真实任务 |
| 停止执行 | 草稿阶段取消；已创建任务则调用任务暂停，不自动重发 |
| 更正为…… / 改成…… / 不对，是…… | 保留更正文本，进入可编辑文字通路 |
| 填写…… / 输入…… / 听写…… | 听写，不自动提交任何写入 |
| 语速调到 1.5 / 慢一点 / 快一点 | 调整本地面板语速；SAPI 映射到 -10..10 |
| 第二个 / 选择…… | 低置信度或相似命令的选择项 |

- **误识别不写入**：低置信度（ASR 置信度低于 0.6）只返回候选，不调用动作；“确认”
  首次只建立 pending，不执行写入。
- **相似命令**：“停止播报 / 停止执行 / 停止聆听”分别处理，不互相代替。
- **命令与听写分离**：未命中命令的文本按听写保存到可编辑输入框；命令模式无法确认
  时不静默转成写入。
- **始终有文字/键盘通路**：面板内文字输入直接调用同一解析器；无 mic/SAPI 时仍能完成
  打开、听写、更正、停止等可安全操作。

## 4 音频与数据边界

- 浏览器录音只在内存 `MediaRecorder` Blob → `AudioContext` PCM → 16-bit WAV →
  base64；不写 localStorage/IndexedDB/文件。
- SAPI 脚本通过 `MemoryStream` 读写 WAV；不创建临时音频文件。
- API 限制：WAV ≤ 2 MB、播报文本 ≤ 500 字、命令候选 ≤ 64 条；不记录音频或请求正文
  到日志。
- 音频识别文本进入界面后与业务字段分开；删除流程需同时清除转写和派生上下文，后续
  接入任务存储时按 DATA_RETENTION 处理。
- 非 Windows、缺少 PowerShell/System.Speech 或没有中文语音时，能力接口返回明确原因，
  前端保留文字通路，不伪造成功。

## 5 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/voice/capabilities` | 引擎是否可用、平台、原因；不可用也返回 200 |
| GET | `/voice/voices` | 已安装 SAPI 语音（名称/区域/启用） |
| POST | `/voice/transcribe` | `{audio_base64, phrases[], locale}` → 文本、置信度、候选 |
| POST | `/voice/speak` | `{text, rate, locale}` → WAV base64，前端播放并打断 |

识别和合成都可能返回 503（引擎/平台不可用）、422（输入不合法）、502（SAPI 失败）；
错误只含可读原因，不回传音频。

## 6 验证记录

2026-12-04，Windows 11 / Python 3.12 / Node 24.14 / Edge：

- `tests/test_voice_api.py`：**8 passed**。含注入 runner 的 API/错误路径、输入上限、
  无中文 voice 的 200/unavailable 探测、非 Windows 503，以及 **真实 Windows SAPI**
  合成 `打开任务` 后用同一 WAV 识别，输出完全一致、置信度 **0.993**、音频
  **74974 bytes**；音频未落盘。
- `frontend/tests/voice-control.test.js`：**14 passed**（命令/听写、相似命令、低置信度、
  二次确认、停止播报/执行分离、停止延迟、字幕、免手持、误触发指标）。
- `frontend/tests/voice-audio.test.js`：**3 passed**（WAV 头/采样、base64、边界）。
- `frontend/tests/voice-browser.cjs`：**6 场景通过**（文字回退、已注册打开任务、听写进入
  编辑框、语音任务创建/校对/二次确认/停止暂停真实任务、语速/停止按钮、375px 面板）；
  CI 无麦克风，不把浏览器文本回退当语音验收。
- 额外本机探针：用 SAPI 合成 `打开任务` WAV，作为 Edge 假麦克风输入；浏览器
  `MediaRecorder` → AudioContext WAV → `/voice/transcribe` → SAPI，识别后成功打开任务
  工作台（`MIC_PROBE_OK`）。这是合成音频的端到端链路，不是人声麦克风/噪声/口音验收。
- `vite build` 通过；全量前端单测 **166 passed**；`workbench-browser`、`commands-browser`、
  `tasks-browser` 回归通过。

### 尚未测得

- 真实麦克风采集、USB/蓝牙设备切换、系统权限拒绝后的恢复。
- 环境噪声、相似命令、不同普通话发音/语速/口音的任务成功率、误触发和停止延迟分布。
- 物理断网、无中文 SAPI 模型、真实 Windows 辅助技术组合。
- 真实外部业务系统写入与任务步骤执行；当前已注册动作覆盖打开任务/项目/命令面板、
  听写、语音任务创建/暂停，外部提交仍沿用 TASK-020/TASK-022 的确认与运行记录契约。
- 以上缺口保持 TASK-028 为 `review`，不以合成 WAV 或浏览器文字路径冒充真机验收。