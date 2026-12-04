// 离线语音交互状态机（TASK-028 / Issue #36）。
// 纯逻辑、无 Vue 依赖：把识别文本解析为“听写/命令/低置信度选择”，
// 只执行显式注册的动作；确认类动作必须二次确认，停止播报与停止执行分开。
// 音频字节由 VoicePanel/Windows SAPI 处理，本模块只保留文本，不保存音频。

export const VOICE_STATE = {
  IDLE: 'idle',
  LISTENING: 'listening',
  PROCESSING: 'processing',
  SPEAKING: 'speaking',
  STOPPED: 'stopped',
  ERROR: 'error',
}

export const VOICE_ACTIONS = {
  START_LISTENING: 'engine.start_listening',
  STOP_LISTENING: 'engine.stop_listening',
  STOP_SPEAKING: 'engine.stop_speaking',
  STOP_EXECUTION: 'engine.stop_execution',
  REPEAT: 'engine.repeat',
  REVIEW: 'engine.review',
  CONFIRM: 'engine.confirm',
  CORRECT: 'engine.correct',
  SET_RATE: 'engine.set_rate',
  CHOOSE: 'engine.choose',
  OPEN_TASKS: 'ui.open_tasks',
  OPEN_PROJECT: 'ui.open_project',
  OPEN_PALETTE: 'ui.open_palette',
  FILL_CHAT: 'ui.fill_chat',
  NEW_TASK: 'ui.voice_task_new',
}

const PUNCTUATION = /[\s，。！？、；：“”‘’（）【】《》,!?;:"'()\[\]{}<>]/g
const WAKE_WORD = '小助手'
const LOW_CONFIDENCE = 0.6

const COMMANDS = [
  {
    intent: 'stop_execution', action: VOICE_ACTIONS.STOP_EXECUTION, label: '停止执行',
    patterns: [/^(停止|取消|终止)(执行|任务|操作)$/, /^停下$/],
  },
  {
    intent: 'stop_speaking', action: VOICE_ACTIONS.STOP_SPEAKING, label: '停止播报',
    patterns: [/^(停止|打断|关闭)(播报|朗读|说话)$/, /^别说了$/],
  },
  {
    intent: 'repeat', action: VOICE_ACTIONS.REPEAT, label: '重说',
    patterns: [/^(重说|再说一遍|重复一遍|再说一次)$/],
  },
  {
    intent: 'review', action: VOICE_ACTIONS.REVIEW, label: '校对',
    patterns: [/^(校对|核对|检查|读一遍|复述)(一下)?$/],
  },
  {
    intent: 'confirm', action: VOICE_ACTIONS.CONFIRM, label: '确认',
    patterns: [/^(确认|确认提交|提交|可以提交)$/], requiresConfirmation: true,
  },
  {
    intent: 'start_listening', action: VOICE_ACTIONS.START_LISTENING, label: '开始聆听',
    patterns: [/^(开始听|开始语音|启动语音)$/],
  },
  {
    intent: 'stop_listening', action: VOICE_ACTIONS.STOP_LISTENING, label: '结束聆听',
    patterns: [/^(停止听|关闭语音|结束语音)$/],
  },
  {
    intent: 'open_tasks', action: VOICE_ACTIONS.OPEN_TASKS, label: '打开任务',
    patterns: [/^(打开|进入|去)(我的)?任务(面板)?$/],
  },
  {
    intent: 'open_project', action: VOICE_ACTIONS.OPEN_PROJECT, label: '打开项目',
    patterns: [/^(打开|进入)(项目|项目资料)$/],
  },
  {
    intent: 'open_palette', action: VOICE_ACTIONS.OPEN_PALETTE, label: '打开命令面板',
    patterns: [/^(打开|显示)(命令面板|命令)$/],
  },
  {
    intent: 'new_task', action: VOICE_ACTIONS.NEW_TASK, label: '新建任务',
    patterns: [/^(新建|创建|发起)(语音)?任务$/],
  },
  {
    intent: 'correct', action: VOICE_ACTIONS.CORRECT, label: '更正',
    patterns: [/^(更正为|改成|不对(是|应该是)?)(.+)$/],
  },
  {
    intent: 'fill', action: VOICE_ACTIONS.FILL_CHAT, label: '听写',
    patterns: [/^(填写|输入|听写)(.+)$/],
  },
  {
    intent: 'rate', action: VOICE_ACTIONS.SET_RATE, label: '调整语速',
    patterns: [/^语速(调到|设置为|设为)?(.+)$/, /^(慢一点|快一点|正常语速|恢复正常语速)$/],
  },
  {
    intent: 'choice', action: VOICE_ACTIONS.CHOOSE, label: '选择',
    patterns: [/^(选)?第([一二三四五12345])个$/, /^选择(.+)$/],
  },
]

const CHOICE_NUMBERS = { 一: 0, 二: 1, 三: 2, 四: 3, 五: 4, 1: 0, 2: 1, 3: 2, 4: 3, 5: 4 }
const RATE_WORDS = { 慢一点: 0.8, 快一点: 1.25, 正常: 1, 默认: 1 }

export const VOICE_COMMAND_PHRASES = [
  WAKE_WORD,
  ...COMMANDS.map(item => item.label),
]

export function normalizeTranscript(text) {
  return String(text || '').replace(PUNCTUATION, '').toLowerCase()
}

function stripWake(text) {
  const normalized = normalizeTranscript(text)
  if (normalized.startsWith(WAKE_WORD)) {
    return { hadWake: true, text: normalized.slice(WAKE_WORD.length) }
  }
  // 识别结果可能把唤醒词放在中间/后面；只在开头接受，避免把正文里的
  // “小助手”误当成新一轮唤醒。
  const prefixed = normalized.replace(/^(你好)?(欧米|omniable)/, '')
  if (prefixed !== normalized) return { hadWake: true, text: prefixed }
  return { hadWake: false, text: normalized }
}

function parseRate(value) {
  const normalized = normalizeTranscript(value)
  if (RATE_WORDS[normalized] != null) return RATE_WORDS[normalized]
  const match = normalized.match(/^(\d+(?:\.\d+)?)$/)
  if (!match) return null
  const rate = Number(match[1])
  if (!Number.isFinite(rate) || rate < 0.5 || rate > 2) return null
  return rate
}

function matchCommand(normalized) {
  for (const spec of COMMANDS) {
    for (const pattern of spec.patterns) {
      const match = normalized.match(pattern)
      if (!match) continue
      let args = {}
      if (spec.intent === 'correct') {
        const value = String(match[3] || match[2] || '').trim()
        if (!value) continue
        args = { value }
      } else if (spec.intent === 'fill') {
        const value = String(match[2] || '').trim()
        if (!value) continue
        args = { value }
      } else if (spec.intent === 'rate') {
        const rate = parseRate(match[2] || match[1] || normalized)
        if (rate == null) continue
        args = { rate }
      } else if (spec.intent === 'choice') {
        const token = String(match[2] || match[1] || '').trim()
        const index = CHOICE_NUMBERS[token] ?? Number(token) - 1
        if (!Number.isInteger(index) || index < 0 || index > 4) continue
        args = { index }
      }
      return {
        kind: 'command', intent: spec.intent, action: spec.action, label: spec.label,
        args, requiresConfirmation: !!spec.requiresConfirmation,
        matchQuality: 1,
      }
    }
  }
  return null
}

/**
 * 把一条最终识别文本解析成可执行事件。低置信度/相似命令返回选择项，
 * 不直接执行；听写保留原文。没有唤醒词且处于免手持模式时忽略。
 */
export function parseVoiceTranscript(text, options = {}) {
  const raw = String(text || '').trim()
  const confidence = Number.isFinite(options.confidence) ? Math.max(0, Math.min(1, options.confidence)) : 1
  const enabled = options.enabled !== false
  if (!enabled) return { kind: 'ignored', reason: 'disabled', text: raw }

  const wake = stripWake(raw)
  if (options.requireWake && !wake.hadWake) {
    return { kind: 'ignored', reason: 'wake_word_required', text: raw, hadWake: false }
  }
  const normalized = wake.text.trim()
  if (!normalized) return { kind: 'ignored', reason: 'empty', text: raw, hadWake: wake.hadWake }

  const matched = matchCommand(normalized)
  if (matched) {
    const effective = Math.min(confidence, matched.matchQuality)
    if (effective < LOW_CONFIDENCE) {
      return {
        kind: 'choice', text: raw, confidence: effective, hadWake: wake.hadWake,
        choices: COMMANDS.filter(item => item.intent !== 'confirm').slice(0, 3).map(item => ({
          intent: item.intent, label: item.label, action: item.action,
        })),
        reason: 'low_confidence',
      }
    }
    return {
      ...matched, text: raw, confidence: effective, hadWake: wake.hadWake,
    }
  }

  // 听写与命令分开：没有命中命令时保留原文，不把“提交”之类词
  // 误当成命令；调用方拿到的 value 才是可编辑转写。
  if (options.commandOnly) {
    return {
      kind: 'choice', text: raw, confidence, hadWake: wake.hadWake,
      choices: COMMANDS.filter(item => item.intent !== 'confirm').slice(0, 3).map(item => ({
        intent: item.intent, label: item.label, action: item.action,
      })),
      reason: 'similar_command',
    }
  }
  return {
    kind: confidence < LOW_CONFIDENCE ? 'choice' : 'dictation',
    text: raw, value: raw, confidence, hadWake: wake.hadWake,
    choices: confidence < LOW_CONFIDENCE
      ? COMMANDS.filter(item => item.intent !== 'confirm').slice(0, 3).map(item => ({
        intent: item.intent, label: item.label, action: item.action,
      }))
      : [],
    reason: confidence < LOW_CONFIDENCE ? 'low_confidence' : null,
  }
}

export function createVoiceActionRegistry(initial = {}) {
  const actions = new Map(Object.entries(initial))
  return {
    register(id, handler) {
      if (!id || typeof handler !== 'function') throw new Error('语音动作需要 id 和 handler。')
      actions.set(id, handler)
      return this
    },
    get(id) { return actions.get(id) || null },
    has(id) { return actions.has(id) },
    ids() { return [...actions.keys()] },
    async run(id, payload) {
      const handler = actions.get(id)
      if (!handler) throw new Error(`未注册语音动作：${id}`)
      return handler(payload)
    },
  }
}

/**
 * 会话控制器：只调用注册动作；确认动作先进入 pending，低置信度只给
 * 选择项；停止播报与停止执行互不代替。
 */
export function createVoiceSession(options = {}) {
  const actions = options.actions || createVoiceActionRegistry()
  const now = options.now || (() => Date.now())
  const speak = options.speak || (async () => {})
  const stopSpeaking = options.stopSpeaking || (async () => {})
  let state = VOICE_STATE.IDLE
  let listening = false
  let handsFree = false
  let wakeActive = false
  let transcript = ''
  let subtitle = ''
  let lastSpoken = ''
  let rate = Number(options.rate) || 1
  let pendingConfirmation = null
  let choices = []
  let error = null
  let events = []
  const metrics = {
    commands: 0, successes: 0, failures: 0, dictations: 0,
    falseTriggers: 0, stopSamples: [], lastStopLatencyMs: null,
  }

  const pushEvent = (kind, detail = {}) => {
    events.push({ kind, at: now(), ...detail })
    if (events.length > 50) events.shift()
  }

  function snapshot() {
    return {
      state, listening, handsFree, wakeActive, transcript, subtitle, lastSpoken,
      rate, pendingConfirmation, choices, error, metrics: {
        ...metrics, stopSamples: [...metrics.stopSamples],
        successRate: metrics.commands ? metrics.successes / metrics.commands : null,
      },
      events: [...events],
    }
  }

  async function speakText(text) {
    if (!text) return
    state = VOICE_STATE.SPEAKING
    lastSpoken = text
    try {
      await speak(text, { rate })
    } catch (err) {
      error = err.message || String(err)
      state = VOICE_STATE.ERROR
    }
  }

  function startListening({ handsFree: free = false } = {}) {
    listening = true
    handsFree = !!free
    wakeActive = !handsFree
    state = VOICE_STATE.LISTENING
    choices = []
    error = null
    pushEvent('listening_started', { handsFree: handsFree })
  }

  function stopListening() {
    listening = false
    handsFree = false
    wakeActive = false
    state = VOICE_STATE.IDLE
    pendingConfirmation = null
    choices = []
    pushEvent('listening_stopped')
  }

  async function execute(intent, action, args = {}) {
    const handler = actions.get(action)
    if (!handler) {
      metrics.failures += 1
      error = `未注册语音动作：${action}`
      pushEvent('action_missing', { action })
      return { ok: false, error: error }
    }
    try {
      const result = await actions.run(action, { intent, ...args })
      metrics.successes += 1
      state = VOICE_STATE.LISTENING
      pushEvent('action_ok', { intent, action })
      return { ok: true, result }
    } catch (err) {
      metrics.failures += 1
      error = err.message || String(err)
      state = VOICE_STATE.ERROR
      pushEvent('action_failed', { intent, action })
      return { ok: false, error: error }
    }
  }

  async function handleTranscript(text, opts = {}) {
    transcript = String(text || '')
    subtitle = transcript
    error = null
    const receivedAt = now()
    const parsed = parseVoiceTranscript(text, {
      confidence: opts.confidence,
      requireWake: handsFree && !wakeActive,
      commandOnly: opts.commandOnly,
      enabled: opts.enabled,
    })
    if (parsed.hadWake) wakeActive = true
    pushEvent('transcript', { text: transcript, kind: parsed.kind, source: opts.source || 'asr' })
    if (parsed.kind === 'ignored') {
      state = listening ? VOICE_STATE.LISTENING : VOICE_STATE.IDLE
      return { ...parsed, ok: false }
    }
    if (parsed.kind === 'choice') {
      choices = parsed.choices || []
      state = VOICE_STATE.LISTENING
      return { ...parsed, ok: false }
    }
    if (parsed.kind === 'dictation') {
      metrics.dictations += 1
      state = listening ? VOICE_STATE.LISTENING : VOICE_STATE.IDLE
      // 听写是文字通路：即使没有注册 UI 动作，调用方仍可从返回值和
      // snapshot 取得原文；不得因为缺少写入处理器而丢掉转写。
      if (actions.has(VOICE_ACTIONS.FILL_CHAT)) {
        const result = await execute('dictation', VOICE_ACTIONS.FILL_CHAT, {
          value: parsed.value, text: parsed.text,
        })
        return { ...parsed, ...result }
      }
      return { ...parsed, ok: true }
    }

    choices = []
    metrics.commands += 1
    if (parsed.intent === 'start_listening') {
      startListening({ handsFree: true })
      return { ...parsed, ok: true }
    }
    if (parsed.intent === 'stop_listening') {
      stopListening()
      return { ...parsed, ok: true }
    }
    if (parsed.intent === 'stop_speaking') {
      await stopSpeaking()
      state = listening ? VOICE_STATE.LISTENING : VOICE_STATE.IDLE
      pushEvent('speech_interrupted')
      return { ...parsed, ok: true }
    }
    if (parsed.intent === 'repeat') {
      await speakText(lastSpoken)
      return { ...parsed, ok: true }
    }
    if (parsed.intent === 'set_rate') {
      rate = parsed.args.rate
      await execute('set_rate', VOICE_ACTIONS.SET_RATE, parsed.args)
      return { ...parsed, ok: true }
    }
    if (parsed.intent === 'correct') {
      state = listening ? VOICE_STATE.LISTENING : VOICE_STATE.IDLE
      const result = await execute('correct', VOICE_ACTIONS.CORRECT, parsed.args)
      return { ...parsed, ...result }
    }
    if (parsed.requiresConfirmation && !pendingConfirmation) {
      pendingConfirmation = parsed
      state = VOICE_STATE.LISTENING
      await speakText('要确认提交吗？请再说一次“确认”或选择取消。')
      return { ...parsed, ok: false, awaitingConfirmation: true }
    }
    if (parsed.intent === 'confirm' && pendingConfirmation) {
      const pending = pendingConfirmation
      pendingConfirmation = null
      return { ...parsed, ...(await execute(pending.intent, pending.action, pending.args)) }
    }
    if (parsed.intent === 'confirm' && !pendingConfirmation) {
      state = VOICE_STATE.LISTENING
      await speakText('没有待确认的动作。请先说出要提交的内容。')
      return { ...parsed, ok: false, awaitingConfirmation: true }
    }

    const result = await execute(parsed.intent, parsed.action, parsed.args)
    if (parsed.intent === 'stop_execution') {
      const latency = Math.max(0, now() - receivedAt)
      metrics.stopSamples.push(latency)
      metrics.lastStopLatencyMs = latency
      pushEvent('stop_latency', { ms: latency })
    }
    return { ...parsed, ...result }
  }

  return {
    snapshot,
    handleTranscript,
    startListening,
    stopListening,
    async confirm() {
      if (!pendingConfirmation) return { ok: false, error: '没有待确认动作。' }
      const pending = pendingConfirmation
      pendingConfirmation = null
      const result = await execute(pending.intent, pending.action, pending.args)
      return { ok: result.ok, result }
    },
    cancel() {
      pendingConfirmation = null
      choices = []
      state = listening ? VOICE_STATE.LISTENING : VOICE_STATE.IDLE
      pushEvent('cancelled')
      return { ok: true }
    },
    async choose(index) {
      const item = choices[index]
      if (!item) return { ok: false, error: '没有这个选项。' }
      choices = []
      return this.handleTranscript(item.label, { confidence: 1, source: 'choice' })
    },
    async interruptSpeech() {
      await stopSpeaking()
      pushEvent('speech_interrupted')
      state = listening ? VOICE_STATE.LISTENING : VOICE_STATE.IDLE
      return { ok: true }
    },
    setRate(value) {
      const rateValue = Number(value)
      if (!Number.isFinite(rateValue) || rateValue < 0.5 || rateValue > 2) {
        return { ok: false, error: '语速必须在 0.5 到 2.0 之间。' }
      }
      rate = rateValue
      return { ok: true, rate }
    },
    markFalseTrigger() {
      metrics.falseTriggers += 1
      pushEvent('false_trigger')
    },
    getRate() { return rate },
    isListening() { return listening },
    isHandsFree() { return handsFree },
  }
}