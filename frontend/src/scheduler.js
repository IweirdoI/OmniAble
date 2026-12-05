// TASK-031 workbench entry: scheduled-task history, waiting confirmations and
// unattended-action authorization. The backend is the source of truth; this
// module only mirrors responses and never invents a success result.

export const OUTCOME_LABELS = Object.freeze({
  missed: '错过（仅记录）',
  waiting_confirmation: '等待确认',
  pending: '进行中',
  executed: '已执行',
  failed: '失败',
  skipped: '已跳过',
  needs_review: '待核对',
  scheduler_error: '调度异常',
})

export const OUTCOME_TONES = Object.freeze({
  missed: 'muted',
  waiting_confirmation: 'wait',
  pending: 'muted',
  executed: 'ok',
  failed: 'error',
  skipped: 'muted',
  needs_review: 'warn',
  scheduler_error: 'error',
})

export const SCHEDULE_LABELS = Object.freeze({
  once: '一次',
  interval: '周期',
  daily: '每日',
})

export function scheduleSummary(task) {
  const schedule = task.schedule || {}
  if (task.schedule_kind === 'once') return schedule.at || '一次'
  if (task.schedule_kind === 'interval') {
    const seconds = Number(schedule.every_seconds)
    return Number.isFinite(seconds) ? `每 ${seconds} 秒` : '周期'
  }
  if (task.schedule_kind === 'daily') {
    return `${schedule.time || '--:--'}${schedule.tz ? ` · ${schedule.tz}` : ''}`
  }
  return task.schedule_kind || '—'
}

export function createScheduler(state, request, getUser = () => '') {
  let loadVersion = 0
  let historyVersion = 0
  let previewVersion = 0
  let mutationVersion = 0

  const user = () => String(getUser() || '').trim()

  async function load() {
    const userId = user()
    if (!userId) {
      state.error = '请先填写用户 ID'
      return false
    }
    const version = ++loadVersion
    state.status = 'loading'
    state.error = null
    try {
      const [taskData, authData] = await Promise.all([
        request(`/agent/scheduler/tasks/${encodeURIComponent(userId)}`),
        request(`/agent/scheduler/authorizations/${encodeURIComponent(userId)}`),
      ])
      if (version !== loadVersion) return false
      state.tasks = Array.isArray(taskData.tasks) ? taskData.tasks : []
      state.authorizations = Array.isArray(authData.authorizations) ? authData.authorizations : []
      if (state.selectedId && !state.tasks.some(task => task.id === state.selectedId)) {
        state.selectedId = ''
        state.history = []
        state.preview = null
        state.previewStatus = 'idle'
      }
      state.status = 'ready'
      return true
    } catch (error) {
      if (version !== loadVersion) return false
      state.status = 'error'
      state.error = error.message
      return false
    }
  }

  async function loadHistory(taskId = state.selectedId) {
    const userId = user()
    if (!userId || !taskId) return false
    const version = ++historyVersion
    state.historyStatus = 'loading'
    state.historyError = null
    try {
      const data = await request(
        `/agent/scheduler/tasks/${encodeURIComponent(userId)}/${encodeURIComponent(taskId)}/history`)
      if (version !== historyVersion) return false
      state.history = Array.isArray(data.history) ? data.history : []
      state.historyStatus = 'ready'
      return true
    } catch (error) {
      if (version !== historyVersion) return false
      state.historyStatus = 'error'
      state.historyError = error.message
      return false
    }
  }

  async function loadPreview(taskId = state.selectedId) {
    const userId = user()
    if (!userId || !taskId) return false
    const version = ++previewVersion
    state.previewStatus = 'loading'
    state.previewError = null
    try {
      const data = await request(
        `/agent/scheduler/tasks/${encodeURIComponent(userId)}/${encodeURIComponent(taskId)}/preview`)
      if (version !== previewVersion) return false
      state.preview = data
      state.previewStatus = 'ready'
      return true
    } catch (error) {
      if (version !== previewVersion) return false
      state.preview = null
      state.previewStatus = 'error'
      state.previewError = error.message
      return false
    }
  }

  async function select(taskId) {
    state.selectedId = taskId
    state.history = []
    state.preview = null
    return Promise.all([loadHistory(taskId), loadPreview(taskId)]).then(([history]) => history)
  }

  async function confirm(fireKey) {
    const userId = user()
    if (!userId || !state.selectedId || !fireKey) return false
    const version = ++mutationVersion
    state.busy = true
    state.error = null
    state.notice = ''
    try {
      // 高影响确认由可信宿主完成：先领取本触发的一次性凭据，再随
      // 决定提交（TASK-020 语义）；未验证的调用方在第一步即被拒绝。
      const base = `/agent/scheduler/tasks/${encodeURIComponent(userId)}/${encodeURIComponent(state.selectedId)}`
      const tokenData = await request(
        `${base}/confirmation-token?fire_key=${encodeURIComponent(fireKey)}`)
      const data = await request(`${base}/confirm`,
        { method: 'POST', body: JSON.stringify({
          fire_key: fireKey, decision_token: tokenData.decision_token,
        }) })
      if (version !== mutationVersion) return false
      state.notice = `已确认：${OUTCOME_LABELS[data.outcome] || data.outcome}`
      await loadHistory(state.selectedId)
      await load()
      return true
    } catch (error) {
      if (version !== mutationVersion) return false
      state.error = error.message
      return false
    } finally {
      if (version === mutationVersion) state.busy = false
    }
  }

  async function setAuthorization(action, granted) {
    const userId = user()
    if (!userId || !action) return false
    const version = ++mutationVersion
    state.busy = true
    state.error = null
    state.notice = ''
    try {
      const data = await request(
        `/agent/scheduler/authorizations/${encodeURIComponent(userId)}/${encodeURIComponent(action)}`,
        { method: 'POST', body: JSON.stringify({ granted: Boolean(granted) }) })
      if (version !== mutationVersion) return false
      state.notice = data.granted
        ? `已授权无人值守：${action}`
        : `已撤销授权：${action}${data.paused_tasks ? `（暂停 ${data.paused_tasks} 个任务）` : ''}`
      await load()
      if (state.selectedId) {
        await loadHistory(state.selectedId)
        await loadPreview(state.selectedId)
      }
      return true
    } catch (error) {
      if (version !== mutationVersion) return false
      state.error = error.message
      return false
    } finally {
      if (version === mutationVersion) state.busy = false
    }
  }

  async function setEnabled(taskId, enabled) {
    const userId = user()
    if (!userId || !taskId) return false
    const version = ++mutationVersion
    state.busy = true
    state.error = null
    state.notice = ''
    try {
      await request(
        `/agent/scheduler/tasks/${encodeURIComponent(userId)}/${encodeURIComponent(taskId)}/${enabled ? 'resume' : 'pause'}`,
        { method: 'POST' })
      if (version !== mutationVersion) return false
      state.notice = enabled ? '任务已恢复' : '任务已暂停'
      await load()
      if (state.selectedId) await loadPreview(state.selectedId)
      return true
    } catch (error) {
      if (version !== mutationVersion) return false
      state.error = error.message
      return false
    } finally {
      if (version === mutationVersion) state.busy = false
    }
  }

  async function remove(taskId) {
    const userId = user()
    if (!userId || !taskId) return false
    const version = ++mutationVersion
    state.busy = true
    state.error = null
    state.notice = ''
    try {
      await request(
        `/agent/scheduler/tasks/${encodeURIComponent(userId)}/${encodeURIComponent(taskId)}`,
        { method: 'DELETE' })
      if (version !== mutationVersion) return false
      if (state.selectedId === taskId) {
        state.selectedId = ''
        state.history = []
        state.preview = null
        state.previewStatus = 'idle'
      }
      state.notice = '任务已删除'
      await load()
      return true
    } catch (error) {
      if (version !== mutationVersion) return false
      state.error = error.message
      return false
    } finally {
      if (version === mutationVersion) state.busy = false
    }
  }

  function reset() {
    loadVersion += 1
    historyVersion += 1
    previewVersion += 1
    mutationVersion += 1
    state.status = 'idle'
    state.tasks = []
    state.selectedId = ''
    state.history = []
    state.historyStatus = 'idle'
    state.historyError = null
    state.preview = null
    state.previewStatus = 'idle'
    state.previewError = null
    state.authorizations = []
    state.error = null
    state.notice = ''
    state.busy = false
  }

  return { load, loadHistory, select, confirm, setAuthorization, setEnabled, remove, reset }
}