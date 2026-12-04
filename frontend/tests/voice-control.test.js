import test from 'node:test'
import assert from 'node:assert/strict'

import {
  createVoiceActionRegistry,
  createVoiceSession,
  parseVoiceTranscript,
  VOICE_ACTIONS,
  VOICE_STATE,
} from '../src/voice-control.js'

test('separates commands from dictation and strips the wake word', () => {
  assert.equal(parseVoiceTranscript('停止播报').intent, 'stop_speaking')
  assert.equal(parseVoiceTranscript('打开任务').action, VOICE_ACTIONS.OPEN_TASKS)
  assert.equal(parseVoiceTranscript('新建任务').action, VOICE_ACTIONS.NEW_TASK)
  assert.equal(parseVoiceTranscript('停止播报').intent, 'stop_speaking')
  assert.equal(parseVoiceTranscript('停止执行').intent, 'stop_execution')
  const dictated = parseVoiceTranscript('把客户名称改为蓝色收纳盒')
  assert.equal(dictated.kind, 'dictation')
  assert.equal(dictated.value, '把客户名称改为蓝色收纳盒')
  assert.equal(dictated.value.includes('打开任务'), false)
  const woken = parseVoiceTranscript('小助手，打开任务', { requireWake: true })
  assert.equal(woken.hadWake, true)
  assert.equal(woken.intent, 'open_tasks')
  assert.equal(parseVoiceTranscript('打开任务', { requireWake: true }).kind, 'ignored')
})

test('similar commands never fall through to each other', () => {
  assert.equal(parseVoiceTranscript('停止播报').intent, 'stop_speaking')
  assert.equal(parseVoiceTranscript('停止执行').intent, 'stop_execution')
  assert.equal(parseVoiceTranscript('停止听').intent, 'stop_listening')
  assert.equal(parseVoiceTranscript('确认').requiresConfirmation, true)
})

test('low confidence returns choices without executing a command', () => {
  const parsed = parseVoiceTranscript('打开任务', { confidence: 0.3 })
  assert.equal(parsed.kind, 'choice')
  assert.equal(parsed.reason, 'low_confidence')
  assert.ok(parsed.choices.length > 0)
  assert.equal(parsed.choices.some(item => item.intent === 'confirm'), false)
})

test('command-only mode refuses to silently treat an unknown phrase as dictation', () => {
  const parsed = parseVoiceTranscript('打开那个东西', { commandOnly: true })
  assert.equal(parsed.kind, 'choice')
  assert.equal(parsed.reason, 'similar_command')
})

test('correction, rate and choice are explicit intents', () => {
  assert.equal(parseVoiceTranscript('更正为蓝色收纳盒').args.value, '蓝色收纳盒')
  assert.equal(parseVoiceTranscript('语速调到1.5').args.rate, 1.5)
  assert.equal(parseVoiceTranscript('慢一点').args.rate, 0.8)
  assert.equal(parseVoiceTranscript('第二个').args.index, 1)
})

test('controller only runs registered actions', async () => {
  const calls = []
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.OPEN_TASKS]: async () => { calls.push('tasks') },
  })
  const session = createVoiceSession({ actions: registry })
  const result = await session.handleTranscript('打开任务')
  assert.equal(result.ok, true)
  assert.deepEqual(calls, ['tasks'])
  const missing = await session.handleTranscript('打开项目')
  assert.equal(missing.ok, false)
  assert.match(missing.error, /未注册语音动作/)
})

test('低置信度只生成选择项，不调用写入动作', async () => {
  let writes = 0
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.CONFIRM]: async () => { writes += 1 },
  })
  const session = createVoiceSession({ actions: registry })
  const result = await session.handleTranscript('确认提交', { confidence: 0.2 })
  assert.equal(result.kind, 'choice')
  assert.equal(writes, 0)
  assert.equal(session.snapshot().pendingConfirmation, null)
})

test('提交动作需要第二次明确确认，第一次不会执行', async () => {
  let writes = 0
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.CONFIRM]: async () => { writes += 1; return { written: true } },
  })
  const session = createVoiceSession({
    actions: registry, speak: async () => {},
  })
  const first = await session.handleTranscript('确认提交')
  assert.equal(first.awaitingConfirmation, true)
  assert.equal(writes, 0)
  assert.ok(session.snapshot().pendingConfirmation)
  const second = await session.handleTranscript('确认')
  assert.equal(second.ok, true)
  assert.equal(writes, 1)
  assert.equal(session.snapshot().pendingConfirmation, null)
})

test('确认没有待确认动作时也不会直接提交', async () => {
  let writes = 0
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.CONFIRM]: async () => { writes += 1 },
  })
  const session = createVoiceSession({ actions: registry, speak: async () => {} })
  const result = await session.handleTranscript('确认')
  assert.equal(result.ok, false)
  assert.equal(writes, 0)
})

test('停止播报与停止执行走不同动作，并记录停止延迟', async () => {
  const calls = []
  let clock = 1000
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.STOP_SPEAKING]: async () => { calls.push('speech') },
    [VOICE_ACTIONS.STOP_EXECUTION]: async () => { calls.push('execution') },
  })
  const session = createVoiceSession({
    actions: registry, now: () => { clock += 25; return clock },
    stopSpeaking: async () => { calls.push('speech-callback') },
  })
  await session.handleTranscript('停止播报')
  assert.deepEqual(calls, ['speech-callback'])
  await session.handleTranscript('停止执行')
  const snapshot = session.snapshot()
  assert.ok(calls.includes('execution'))
  assert.equal(snapshot.metrics.stopSamples.length, 1)
  assert.ok(snapshot.metrics.lastStopLatencyMs >= 0)
})

test('听写保留原文并交给文字通路，不生成音频字段', async () => {
  const values = []
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.FILL_CHAT]: async payload => { values.push(payload.value) },
  })
  const session = createVoiceSession({ actions: registry })
  await session.handleTranscript('客户要蓝色收纳盒两件', { source: 'text' })
  assert.deepEqual(values, ['客户要蓝色收纳盒两件'])
  const snapshot = session.snapshot()
  assert.equal(snapshot.subtitle, '客户要蓝色收纳盒两件')
  assert.equal(JSON.stringify(snapshot).includes('audio'), false)
  assert.equal(snapshot.metrics.dictations, 1)
})

test('语速和字幕状态可更新，键盘/文字输入始终可用', async () => {
  const session = createVoiceSession()
  assert.equal(session.setRate(1.25).ok, true)
  assert.equal(session.getRate(), 1.25)
  assert.equal(session.setRate(3).ok, false)
  await session.handleTranscript('文字代替语音', { confidence: 1, source: 'text' })
  assert.equal(session.snapshot().transcript, '文字代替语音')
  assert.equal(session.snapshot().state, VOICE_STATE.IDLE)
})

test('免手持模式先要求唤醒词，唤醒后同一会话可连续命令', async () => {
  let opened = 0
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.OPEN_TASKS]: async () => { opened += 1 },
  })
  const session = createVoiceSession({ actions: registry })
  session.startListening({ handsFree: true })
  assert.equal((await session.handleTranscript('打开任务')).kind, 'ignored')
  assert.equal((await session.handleTranscript('小助手打开任务')).ok, true)
  assert.equal((await session.handleTranscript('停止听')).ok, true)
  assert.equal(opened, 1)
})

test('低置信度选择项可以重说，误触发计入指标', async () => {
  const registry = createVoiceActionRegistry({
    [VOICE_ACTIONS.OPEN_TASKS]: async () => true,
    [VOICE_ACTIONS.STOP_EXECUTION]: async () => true,
  })
  const session = createVoiceSession({ actions: registry })
  const choice = await session.handleTranscript('打开任务', { confidence: 0.2 })
  assert.equal(choice.kind, 'choice')
  const picked = await session.choose(0)
  assert.equal(picked.ok, true)
  session.markFalseTrigger()
  assert.equal(session.snapshot().metrics.falseTriggers, 1)
})