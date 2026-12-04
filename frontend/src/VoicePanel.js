import { onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { requestApi } from './ingestion.js'
import {
  createVoiceActionRegistry,
  createVoiceSession,
  VOICE_ACTIONS,
  VOICE_COMMAND_PHRASES,
} from './voice-control.js'
import { base64ToBytes, blobToWav, bytesToBase64 } from './voice-audio.js'
import './voice.css'

export default {
  name: 'VoicePanel',
  props: {
    live: { type: Boolean, default: false },
    user: { type: String, default: '' },
    onConfirm: { type: Function, default: null },
  },
  emits: ['close', 'command', 'stop-execution', 'dictation', 'review', 'task-created'],
  setup(props, { emit }) {
    const state = reactive({
      state: 'idle', listening: false, handsFree: false, transcript: '', subtitle: '',
      lastSpoken: '', rate: 1, pendingConfirmation: null, choices: [], error: null,
      metrics: { commands: 0, successes: 0, failures: 0, dictations: 0, falseTriggers: 0, stopSamples: [], lastStopLatencyMs: null, successRate: null },
    })
    const textFallback = ref('')
    const notice = ref('')
    const capability = ref(null)
    const recording = ref(false)
    const processing = ref(false)
    const closeButton = ref(null)
    const taskDraft = reactive({
      active: false, goal: '', text: '', status: 'idle', task: null, error: '',
    })
    let stream = null
    let recorder = null
    let chunks = []
    let currentAudio = null
    let currentResolve = null
    let vadTimer = null
    let vadContext = null
    let vadAnalyser = null
    let vadSpeech = false
    let vadSilenceAt = null
    let closed = false

    function resetTaskDraft() {
      taskDraft.active = false
      taskDraft.goal = ''
      taskDraft.text = ''
      taskDraft.status = 'idle'
      taskDraft.task = null
      taskDraft.error = ''
    }

    function startTaskDraft() {
      resetTaskDraft()
      taskDraft.active = true
      notice.value = '语音任务草稿已打开：先说目标，再说补充资料，最后说“校对”和“确认”。'
      return { ok: true }
    }

    function fillTaskDraft(value) {
      const text = String(value || '').trim()
      if (!text) return { ok: false, error: '没有可写入的任务文本。' }
      if (!taskDraft.active) {
        resetTaskDraft()
        taskDraft.active = true
      }
      if (!taskDraft.goal) taskDraft.goal = text
      else taskDraft.text = taskDraft.text ? `${taskDraft.text}\n${text}` : text
      notice.value = taskDraft.goal
        ? `任务目标：${taskDraft.goal}。说“校对”核对，说“确认”创建。`
        : '请继续说明任务目标。'
      return { ok: true }
    }

    function reviewTaskDraft() {
      if (!taskDraft.goal) return { ok: false, error: '还没有任务目标，无法校对。' }
      notice.value = `校对：目标「${taskDraft.goal}」；资料「${taskDraft.text || '未填写'}」。确认后才会创建任务。`
      return { ok: true, goal: taskDraft.goal, text: taskDraft.text }
    }

    async function createVoiceTask() {
      if (!props.live) return { ok: false, error: '未连接 API，无法创建任务。' }
      if (!props.user) return { ok: false, error: '缺少当前用户，无法创建任务。' }
      if (!taskDraft.goal) return { ok: false, error: '还没有任务目标，无法确认。' }
      taskDraft.status = 'creating'
      taskDraft.error = ''
      try {
        const data = await requestApi('/agent/tasks', {
          method: 'POST',
          body: JSON.stringify({
            user_id: props.user,
            kind: 'life_schedule',
            goal: taskDraft.goal,
            mode: 'step',
            payload: taskDraft.text ? { text: taskDraft.text } : {},
            scope: [],
          }),
        })
        if (!data?.task?.id) throw new Error('任务创建响应缺少 id。')
        taskDraft.task = data.task
        taskDraft.status = 'created'
        taskDraft.active = false
        notice.value = `任务已创建：${data.task.id}。可在任务工作台继续校对或执行。`
        emit('task-created', data.task)
        return { ok: true, task: data.task }
      } catch (error) {
        taskDraft.status = 'error'
        taskDraft.error = error.message
        notice.value = `任务创建失败：${error.message}`
        return { ok: false, error: error.message }
      }
    }

    async function stopVoiceTask() {
      if (taskDraft.active) {
        const hadGoal = Boolean(taskDraft.goal)
        resetTaskDraft()
        notice.value = hadGoal ? '已取消语音任务草稿，未创建任何任务。' : '语音任务草稿已关闭。'
        return { ok: true, cancelled: true }
      }
      if (taskDraft.task?.id && taskDraft.status === 'created') {
        try {
          await requestApi(`/agent/tasks/${encodeURIComponent(props.user)}/${encodeURIComponent(taskDraft.task.id)}/suspend`, { method: 'POST' })
          taskDraft.status = 'suspended'
          notice.value = `任务 ${taskDraft.task.id} 已暂停；已创建的计划不会自动重发。`
          return { ok: true, suspended: true }
        } catch (error) {
          notice.value = `暂停任务失败：${error.message}`
          return { ok: false, error: error.message }
        }
      }
      emit('stop-execution')
      return { ok: true, delegated: true }
    }

    const actionHandlers = {
      [VOICE_ACTIONS.NEW_TASK]: async () => startTaskDraft(),
      [VOICE_ACTIONS.FILL_CHAT]: async ({ value }) => {
        if (taskDraft.active) return fillTaskDraft(value)
        textFallback.value = value
        emit('dictation', value)
        return { ok: true }
      },
      [VOICE_ACTIONS.CORRECT]: async ({ value }) => {
        if (taskDraft.active) return fillTaskDraft(value)
        textFallback.value = value
        emit('dictation', value)
        return { ok: true }
      },
      [VOICE_ACTIONS.STOP_EXECUTION]: async () => stopVoiceTask(),
      [VOICE_ACTIONS.OPEN_TASKS]: async () => { emit('command', 'open_tasks'); return { ok: true } },
      [VOICE_ACTIONS.OPEN_PROJECT]: async () => { emit('command', 'open_project'); return { ok: true } },
      [VOICE_ACTIONS.OPEN_PALETTE]: async () => { emit('command', 'open_palette'); return { ok: true } },
      [VOICE_ACTIONS.REVIEW]: async () => {
        if (taskDraft.active || taskDraft.goal) return reviewTaskDraft()
        emit('review')
        return { ok: true }
      },
      [VOICE_ACTIONS.SET_RATE]: async () => ({ ok: true }),
      [VOICE_ACTIONS.CONFIRM]: async () => {
        if (taskDraft.active || taskDraft.goal) return createVoiceTask()
        if (props.onConfirm) return props.onConfirm()
        return { ok: false, error: '没有待确认的外发或任务动作。' }
      },
    }
    const registry = createVoiceActionRegistry(actionHandlers)

    const session = createVoiceSession({
      actions: registry,
      speak: speakText,
      stopSpeaking,
      now: () => Date.now(),
    })

    function sync() {
      Object.assign(state, session.snapshot())
      if (state.pendingConfirmation) notice.value = '确认动作尚未执行，请再点“确认”或按文字确认。'
    }

    function sapiRate() {
      return Math.max(-10, Math.min(10, Math.round((Number(state.rate) - 1) * 10)))
    }

    async function speakText(text) {
      if (!props.live) {
        notice.value = '未连接 API：语音播报不可用，文字流程继续。'
        return
      }
      try {
        const data = await requestApi('/voice/speak', {
          method: 'POST',
          body: JSON.stringify({ text, rate: sapiRate(), locale: 'zh-CN' }),
        })
        if (!data.audio_base64) throw new Error('语音合成没有返回音频。')
        const bytes = base64ToBytes(data.audio_base64)
        const url = URL.createObjectURL(new Blob([bytes], { type: 'audio/wav' }))
        stopAudio()
        await new Promise((resolve, reject) => {
          currentResolve = resolve
          currentAudio = new Audio(url)
          currentAudio.onended = () => { URL.revokeObjectURL(url); currentAudio = null; currentResolve = null; resolve() }
          currentAudio.onerror = () => { URL.revokeObjectURL(url); currentAudio = null; currentResolve = null; reject(new Error('播报播放失败。')) }
          currentAudio.play().catch(reject)
        })
      } catch (error) {
        notice.value = `语音播报不可用：${error.message}。已保留字幕和文字通路。`
      }
    }

    function stopAudio() {
      if (currentAudio) {
        currentAudio.pause()
        currentAudio = null
      }
      if (currentResolve) {
        const resolve = currentResolve
        currentResolve = null
        resolve()
      }
    }

    async function stopSpeaking() {
      stopAudio()
      if (window.speechSynthesis) window.speechSynthesis.cancel()
    }

    async function runTranscript(text, confidence = 1, source = 'text') {
      if (!String(text || '').trim()) return
      processing.value = true
      try {
        const result = await session.handleTranscript(text, { confidence, source })
        sync()
        if (result.kind === 'choice') notice.value = '识别不够确定，请选择一个目标或改用文字。'
        else if (result.awaitingConfirmation) notice.value = '需要再次确认，尚未提交任何写入。'
        else if (result.ok === false && result.error) notice.value = result.error
        else if (result.intent === 'stop_speaking') notice.value = '已停止播报；执行状态未被改变。'
        else if (result.intent === 'stop_execution') notice.value = '已发出停止执行请求。'
      } finally {
        processing.value = false
      }
    }

    async function submitText() {
      const text = textFallback.value.trim()
      if (!text) return
      await runTranscript(text, 1, 'text')
      textFallback.value = ''
    }

    async function startMic(handsFree = false) {
      if (recording.value) return
      if (!props.live) { notice.value = '请先连接本地 API。'; return }
      if (!navigator.mediaDevices?.getUserMedia) {
        notice.value = '此浏览器没有麦克风接口；请使用文字输入，流程不中断。'
        return
      }
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true })
        chunks = []
        const preferred = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus']
        const mimeType = preferred.find(type => window.MediaRecorder?.isTypeSupported?.(type)) || ''
        recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined)
        recorder.ondataavailable = event => { if (event.data?.size) chunks.push(event.data) }
        recorder.onstop = () => {
          const blob = new Blob(chunks, { type: recorder?.mimeType || 'audio/webm' })
          chunks = []
          stream?.getTracks().forEach(track => track.stop())
          stream = null
          const auto = state.handsFree
          processBlob(blob, auto)
        }
        recorder.start()
        recording.value = true
        session.startListening({ handsFree })
        sync()
        notice.value = handsFree
          ? '免手持聆听中：先说“小助手”唤醒，停顿后自动识别。'
          : '聆听中，说完点“停止并识别”。'
        if (handsFree) startVad()
      } catch (error) {
        notice.value = `麦克风不可用：${error.message}。请用文字输入继续。`
        await stopMic()
      }
    }

    async function stopMic() {
      if (!recording.value) return
      recording.value = false
      stopVad()
      session.stopListening()
      sync()
      const active = recorder
      recorder = null
      if (active && active.state !== 'inactive') active.stop()
      else {
        stream?.getTracks().forEach(track => track.stop())
        stream = null
      }
    }

    async function stopForAuto() {
      if (!recording.value) return
      recording.value = false
      const active = recorder
      recorder = null
      stopVad()
      if (active && active.state !== 'inactive') active.stop()
    }

    async function processBlob(blob, auto) {
      processing.value = true
      try {
        const wav = await blobToWav(blob)
        const data = await requestApi('/voice/transcribe', {
          method: 'POST',
          body: JSON.stringify({
            audio_base64: bytesToBase64(wav),
            phrases: VOICE_COMMAND_PHRASES,
            locale: 'zh-CN',
          }),
        })
        if (!data.text) {
          notice.value = '没有识别到可执行文本；请重说或改用文字。'
        } else {
          await runTranscript(data.text, data.confidence, 'asr')
        }
      } catch (error) {
        notice.value = `识别不可用：${error.message}。请用文字输入继续。`
      } finally {
        processing.value = false
        if (auto && state.handsFree && !closed) {
          setTimeout(() => { if (state.handsFree && !closed) startMic(true) }, 250)
        }
      }
    }

    function startVad() {
      stopVad()
      const AudioContextClass = window.AudioContext || window.webkitAudioContext
      if (!AudioContextClass || !stream) return
      vadContext = new AudioContextClass()
      const source = vadContext.createMediaStreamSource(stream)
      vadAnalyser = vadContext.createAnalyser()
      vadAnalyser.fftSize = 512
      source.connect(vadAnalyser)
      const data = new Uint8Array(vadAnalyser.fftSize)
      vadSpeech = false
      vadSilenceAt = null
      vadTimer = setInterval(() => {
        if (!vadAnalyser) return
        vadAnalyser.getByteTimeDomainData(data)
        let sum = 0
        for (const value of data) sum += ((value - 128) / 128) ** 2
        const rms = Math.sqrt(sum / data.length)
        if (rms > 0.035) { vadSpeech = true; vadSilenceAt = null }
        else if (vadSpeech && rms < 0.012) {
          if (!vadSilenceAt) vadSilenceAt = Date.now()
          else if (Date.now() - vadSilenceAt > 1200) stopForAuto()
        }
      }, 100)
    }

    function stopVad() {
      if (vadTimer) clearInterval(vadTimer)
      vadTimer = null
      if (vadContext) vadContext.close().catch(() => {})
      vadContext = null
      vadAnalyser = null
      vadSpeech = false
      vadSilenceAt = null
    }

    async function confirm() {
      const result = await session.confirm()
      sync()
      notice.value = result.ok ? '已确认并交给已注册动作。' : (result.error || '没有待确认动作。')
    }

    async function confirmTask() {
      processing.value = true
      try {
        await createVoiceTask()
        sync()
      } finally {
        processing.value = false
      }
    }

    function cancelTask() {
      resetTaskDraft()
      notice.value = '已取消语音任务草稿，未创建任何任务。'
    }

    async function choose(index) {
      const result = await session.choose(index)
      sync()
      if (!result.ok && result.error) notice.value = result.error
    }

    async function changeRate() {
      const value = Number(state.rate)
      const result = session.setRate(value)
      if (!result.ok) notice.value = result.error
      sync()
    }

    async function stopExecution() {
      await runTranscript('停止执行', 1, 'button')
    }

    async function markFalseTrigger() {
      session.markFalseTrigger()
      sync()
      notice.value = '已记为误触发；不会执行任何写入。'
    }

    async function close() {
      closed = true
      await stopMic()
      stopAudio()
      stopVad()
      emit('close')
    }

    onMounted(async () => {
      closeButton.value?.focus?.()
      if (!props.live) {
        notice.value = '未连接本地 API：可使用文字通路；麦克风和离线语音引擎需连接后测试。'
        return
      }
      try {
        capability.value = await requestApi('/voice/capabilities')
        if (!capability.value.available) notice.value = `离线语音引擎不可用：${capability.value.reason || '未知原因'}。文字通路仍可用。`
      } catch (error) {
        notice.value = `离线语音能力查询失败：${error.message}。文字通路仍可用。`
      }
    })

    onBeforeUnmount(() => {
      closed = true
      stopMic()
      stopAudio()
      stopVad()
    })

    return {
      state, notice, capability, recording, processing, textFallback, closeButton, taskDraft,
      startMic, stopMic, submitText, stopExecution, stopSpeaking, confirm, choose,
      reviewTaskDraft, confirmTask, cancelTask,
      changeRate, markFalseTrigger, close, commands: VOICE_COMMAND_PHRASES,
      hasChoices: () => state.choices.length > 0,
    }
  },
  template: `
    <div class="voice-backdrop" @click.self="close">
      <section class="voice-panel" role="dialog" aria-modal="true" aria-labelledby="voice-title" data-testid="voice-panel">
        <header class="voice-head">
          <div><span class="section-kicker">TASK-028 · Windows SAPI</span><h2 id="voice-title">离线语音操控</h2></div>
          <button ref="closeButton" class="voice-close" type="button" data-testid="voice-close" aria-label="关闭语音面板" @click="close">×</button>
        </header>
        <p class="voice-caption">听写与命令分开；命令只调用已注册动作。确认类动作需要第二次确认，原文和文字通路始终保留。</p>
        <p v-if="notice" class="voice-notice" role="status" aria-live="polite" data-testid="voice-notice">{{ notice }}</p>
        <p v-if="capability && !capability.available" class="voice-warning" role="alert">语音引擎不可用：{{ capability.reason }}</p>

        <div class="voice-actions">
          <button class="secondary-button" type="button" data-testid="voice-ptt" :disabled="!live || recording || processing" @click="startMic(false)">开始聆听</button>
          <button class="secondary-button" type="button" data-testid="voice-hands-free" :disabled="!live || recording || processing" @click="startMic(true)">免手持</button>
          <button class="secondary-button" type="button" data-testid="voice-stop-mic" :disabled="!recording" @click="stopMic">停止并识别</button>
          <button class="ghost-button" type="button" data-testid="voice-stop-execution" :disabled="processing" @click="stopExecution">停止执行</button>
          <button class="ghost-button" type="button" data-testid="voice-stop-speaking" @click="stopSpeaking">停止播报</button>
        </div>

        <section class="voice-subtitle" aria-live="polite" aria-atomic="true" data-testid="voice-subtitle">
          <span class="voice-label">字幕</span>
          <p>{{ state.subtitle || '等待语音或文字输入…' }}</p>
        </section>

        <section v-if="taskDraft.active || taskDraft.goal || taskDraft.task" class="voice-task-draft" data-testid="voice-task-draft">
          <header>
            <b>语音任务草稿</b>
            <span>{{ taskDraft.status === 'created' ? '已创建' : taskDraft.status === 'suspended' ? '已暂停' : taskDraft.status === 'creating' ? '创建中' : '未提交' }}</span>
          </header>
          <label for="voice-task-goal">任务目标（可编辑）</label>
          <input id="voice-task-goal" data-testid="voice-task-goal" v-model="taskDraft.goal" :disabled="taskDraft.status === 'creating' || taskDraft.status === 'created'" />
          <label for="voice-task-text">补充资料（可编辑）</label>
          <textarea id="voice-task-text" data-testid="voice-task-text" v-model="taskDraft.text" rows="2" :disabled="taskDraft.status === 'creating' || taskDraft.status === 'created'"></textarea>
          <p class="voice-task-status" role="status" data-testid="voice-task-status">
            {{ taskDraft.status === 'created' ? '任务已创建：' + taskDraft.task.id + '；说“停止执行”可暂停。' : taskDraft.status === 'suspended' ? '任务已暂停：' + taskDraft.task.id + '。' : '确认前不会创建任务或写入业务记录。' }}
          </p>
          <div class="voice-actions">
            <button class="ghost-button" type="button" data-testid="voice-task-review" :disabled="taskDraft.status === 'creating' || !taskDraft.goal" @click="reviewTaskDraft">校对</button>
            <button class="secondary-button" type="button" data-testid="voice-task-confirm" :disabled="taskDraft.status === 'creating' || taskDraft.status === 'created' || !taskDraft.goal" @click="confirmTask">确认创建</button>
            <button class="text-button" type="button" data-testid="voice-task-cancel" @click="cancelTask">取消草稿</button>
          </div>
        </section>

        <div v-if="state.pendingConfirmation" class="voice-confirm" role="alert">
          <b>待确认：{{ state.pendingConfirmation.label }}</b>
          <p>尚未写入。请检查目标后再次确认。</p>
          <button class="secondary-button" type="button" data-testid="voice-confirm" @click="confirm">确认</button>
        </div>

        <div v-if="state.choices.length" class="voice-choices" data-testid="voice-choices" role="group" aria-label="低置信度候选">
          <b>识别不确定，请选择：</b>
          <button v-for="(item, index) in state.choices" :key="item.intent" type="button" class="ghost-button" @click="choose(index)">{{ index + 1 }}. {{ item.label }}</button>
          <button type="button" class="text-button" @click="markFalseTrigger">这是误识别</button>
        </div>

        <form class="voice-fallback" @submit.prevent="submitText">
          <label for="voice-text-fallback">文字/键盘替代（始终可用）</label>
          <div class="voice-fallback-row">
            <input id="voice-text-fallback" data-testid="voice-text-fallback" v-model="textFallback" autocomplete="off" placeholder="例如：打开任务；或直接输入要听写的内容" />
            <button class="secondary-button" type="submit" data-testid="voice-text-submit" :disabled="processing || !textFallback.trim()">提交文字</button>
          </div>
        </form>

        <div class="voice-rate">
          <label for="voice-rate">播报语速 {{ Number(state.rate).toFixed(2) }}×</label>
          <input id="voice-rate" data-testid="voice-rate" v-model.number="state.rate" type="range" min="0.5" max="2" step="0.05" @change="changeRate" />
          <small>也会影响 SAPI 合成；停止播报不改变执行状态。</small>
        </div>

        <dl class="voice-metrics" aria-label="本轮语音指标">
          <div><dt>命令成功</dt><dd>{{ state.metrics.successes }} / {{ state.metrics.commands }}</dd></div>
          <div><dt>听写</dt><dd>{{ state.metrics.dictations }}</dd></div>
          <div><dt>误触发</dt><dd>{{ state.metrics.falseTriggers }}</dd></div>
          <div><dt>最近停止延迟</dt><dd>{{ state.metrics.lastStopLatencyMs == null ? '未测' : state.metrics.lastStopLatencyMs + ' ms' }}</dd></div>
        </dl>
        <p class="voice-boundary">原始音频只在内存中转换和识别，不落盘；真实麦克风、噪声与断网真机结果需在目标 Windows 设备另行记录。</p>
      </section>
    </div>
  `,
}