export const taskStatus = {
  ready: '待执行', running: '执行中', waiting_user: '等待你决定', suspended: '已暂停',
  completed: '已完成', failed: '失败', pending: '待执行', done: '已完成', unknown: '结果未知',
  skipped: '已跳过', blocked: '已阻止',
}

export function createTaskWorkspace(state, request, storage) {
  let generation = 0
  let controlPromise = null, controlFailed = false
  const key = () => `omniable.task-request.v1:${state.user}`
  const path = (id = state.task?.id) => `/agent/tasks/${encodeURIComponent(state.user)}/${encodeURIComponent(id)}`
  Object.assign(state, { user: '', items: [], total: 0, offset: 0, task: null, busy: false, executing: false, controlBusy: false, error: '', uncertain: null, readable: false })
  const remember = value => {
    try {
      if (!storage) throw new Error('storage unavailable')
      if (value) storage.setItem(key(), JSON.stringify(value))
      else storage.removeItem(key())
      state.uncertain = value
      return true
    } catch {
      state.error = '无法保存本机执行状态，已停止操作。请恢复浏览器存储后刷新并核对结果。'
      state.uncertain = value || { action: 'storage' }
      return false
    }
  }
  async function read(id = state.task?.id, offset = state.offset) {
    const epoch = generation
    const user = state.user
    const list = await request(`/agent/tasks/${encodeURIComponent(user)}?offset=${offset}&limit=20`)
    const detail = id ? await request(`/agent/tasks/${encodeURIComponent(user)}/${encodeURIComponent(id)}`) : null
    if (epoch !== generation) return false
    state.items = list.items
    state.total = list.total
    state.offset = offset
    if (detail) state.task = detail.task
    state.readable = true
    return true
  }
  async function refresh(id, offset) {
    if (!state.user || state.busy || state.controlBusy) return false
    const epoch = generation
    state.busy = true
    state.error = ''
    try { return await read(id, offset) }
    catch (error) {
      if (epoch === generation) { state.error = `读取失败：${error.message}`; state.readable = false }
      return false
    } finally { if (epoch === generation) state.busy = false }
  }
  function canAcknowledge() {
    if (!state.uncertain || state.busy || state.controlBusy || !state.readable) return false
    const id = state.uncertain.taskId
    return !id || (state.task?.id === id && state.task.status !== 'running')
  }
  return {
    setUser(user) {
      generation++
      controlPromise = null; controlFailed = false
      Object.assign(state, { user, items: [], total: 0, offset: 0, task: null, busy: false, executing: false, controlBusy: false, error: '', uncertain: null, readable: false })
      try {
        const value = storage?.getItem(key())
        state.uncertain = value ? JSON.parse(value) : null
      } catch { state.uncertain = { action: 'storage' }; state.error = '本机执行状态无法读取，请核对服务器记录。' }
    },
    refresh,
    async open(id) { return refresh(id) },
    async interrupt(action) {
      if (!['suspend', 'takeover'].includes(action) || !state.task || state.controlBusy || !state.executing) return false
      const epoch = generation
      state.controlBusy = true
      controlPromise = (async () => { try {
        const result = await request(`${path()}/${action}`, { method: 'POST' })
        if (epoch !== generation) return false
        state.task = result.task
        return true
      } catch (error) {
        if (epoch === generation) {
          controlFailed = true
          state.error = `暂停或接管未确认：${error.message}。请刷新核对，不会自动重发。`
          state.readable = false
          if (!state.uncertain) remember({ action, taskId: state.task.id })
        }
        return false
      } finally { if (epoch === generation) state.controlBusy = false } })()
      return controlPromise
    },
    async mutate(action, body, stepId) {
      if (state.busy || state.controlBusy || state.uncertain || !state.user) return false
      if (action !== 'create' && (!state.task || !state.readable)) return false
      const epoch = generation
      const id = state.task?.id
      const target = action === 'create' ? '/agent/tasks'
        : stepId ? `${path(id)}/steps/${encodeURIComponent(stepId)}/${action}` : `${path(id)}/${action}`
      // A persisted intent survives a lost response or page reload. Never replay POST automatically.
      if (!remember({ action, taskId: action === 'create' ? null : id })) return false
      state.busy = true
      state.executing = action === 'run'
      controlPromise = null; controlFailed = false
      state.error = ''
      try {
        const result = await request(target, { method: 'POST', ...(body ? { body: JSON.stringify(body) } : {}) })
        if (epoch !== generation) return false
        state.executing = false
        if (controlPromise) await controlPromise
        if (epoch !== generation) return false
        const taskId = result.task?.id || id
        if (!remember({ action, taskId })) return false
        if (!await read(taskId, 0)) return false
        if (controlFailed) return false
        return remember(null)
      } catch (error) {
        if (epoch === generation) {
          state.error = `请求未确认：${error.message}。请读取并核对结果，页面不会自动重发。`
          state.readable = false
        }
        return false
      } finally { if (epoch === generation) { state.busy = false; state.executing = false } }
    },
    canAcknowledge,
    acknowledge() {
      if (!canAcknowledge()) return false
      return remember(null)
    },
    dispose() { generation++ },
  }
}
