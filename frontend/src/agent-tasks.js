// 通用任务面板状态与操作（TASK-042 二轮 / Issue #62），独立于 Vue 可单测。
// 语义对齐 api/server.py 任务端点与 docs/AGENT_TASKS.md 状态机：
// 列表/创建/详情/步骤执行/外发确认/unknown 核对/暂停/恢复/接管/草稿补充；
// 过期响应一律丢弃（操作号守卫），切换用户/任务后旧请求不回填。
// 409 门控拒绝（外发未确认、unknown 未核对、暂停）原样上抛，由调用方
// 如实展示——requestApi 已把 {code, message} 结构化拒绝转为可读文案，
// 这里不再二次包装。

const mapTask = (task) => ({
  ...task,
  stepCounts: task.step_counts || {},
  steps: (task.steps || []).map((s) => ({ ...s, external: !!s.external })),
})

export function createTaskBoard(state, request, now = () => '') {
  let listVersion = 0
  let detailVersion = 0

  function reset() {
    listVersion += 1
    detailVersion += 1
    state.status = 'idle'
    state.items = []
    state.total = 0
    state.error = null
    state.updatedAt = null
    state.detail = null
  }

  // 列表：offset=0 重置分页；offset>0 追加。
  async function load(user, { offset = 0, limit = 50 } = {}) {
    const version = ++listVersion
    if (offset === 0) state.status = 'loading'
    try {
      const data = await request(
        `/agent/tasks/${encodeURIComponent(user)}?offset=${offset}&limit=${limit}`)
      if (version !== listVersion) return false
      state.items = offset === 0 ? data.items.map(mapTask) : [...state.items, ...data.items.map(mapTask)]
      state.total = data.total
      state.status = 'ready'
      state.error = null
      state.updatedAt = now()
      return true
    } catch (error) {
      if (version !== listVersion) return false
      state.error = error.message
      if (offset === 0) state.status = state.items.length ? 'stale' : 'error'
      return false
    }
  }

  async function create(user, { kind, goal, mode, payload, scope = [] }) {
    const data = await request('/agent/tasks', {
      method: 'POST',
      body: JSON.stringify({ user_id: user, kind, goal, mode, payload, scope }),
    })
    return mapTask(data.task)
  }

  // 重启恢复：遗留 running 任务转 suspended，未决步骤转 unknown，再载入列表。
  async function recover(user) {
    return request(`/agent/tasks/${encodeURIComponent(user)}/recover`, { method: 'POST' })
  }

  // 详情：被更新的打开取代时返回 null（调用方不得回填）。
  async function open(user, taskId) {
    const version = ++detailVersion
    try {
      const data = await request(
        `/agent/tasks/${encodeURIComponent(user)}/${encodeURIComponent(taskId)}`)
      if (version !== detailVersion) return null
      state.detail = { task: mapTask(data.task), updatedAt: now() }
      return state.detail
    } catch (error) {
      if (version !== detailVersion) return null
      throw error
    }
  }

  function currentDetail() {
    return state.detail?.task || null
  }

  // 以下操作都以 detail 打开为前提；成功后用响应刷新 detail。
  async function _taskAction(user, taskId, path, body) {
    const version = detailVersion
    const data = await request(
      `/agent/tasks/${encodeURIComponent(user)}/${encodeURIComponent(taskId)}${path}`,
      body === undefined ? { method: 'POST' }
        : { method: 'POST', body: JSON.stringify(body) })
    if (version !== detailVersion) return null
    if (data?.task) {
      state.detail = { task: mapTask(data.task), updatedAt: now() }
    } else if (data?.step) {
      // 步骤响应：合并进已打开详情的对应步骤（服务端不回整个任务）
      state.detail.updatedAt = now()
      const detail = state.detail.task
      detail.steps = detail.steps.map((s) =>
        s.step_id === data.step.step_id ? { ...s, ...data.step, external: !!s.external } : s)
    }
    return data
  }

  const suspend = (user, taskId) => _taskAction(user, taskId, '/suspend')
  const resume = (user, taskId) => _taskAction(user, taskId, '/resume')
  const takeover = (user, taskId) => _taskAction(user, taskId, '/takeover')
  const runStep = (user, taskId, stepId) =>
    _taskAction(user, taskId, `/steps/${encodeURIComponent(stepId)}/run`)
  const confirmStep = (user, taskId, stepId) =>
    _taskAction(user, taskId, `/steps/${encodeURIComponent(stepId)}/confirm`)
  const reviewStep = (user, taskId, stepId) =>
    _taskAction(user, taskId, `/steps/${encodeURIComponent(stepId)}/review`)

  async function updateDraft(user, taskId, draft) {
    return _taskAction(user, taskId, '/draft', { user_id: user, draft })
  }

  return {
    reset, load, create, recover, open, currentDetail,
    suspend, resume, takeover, runStep, confirmStep, reviewStep, updateDraft,
  }
}

// 步骤状态的可读文案与可执行动作提示（display 口径，供面板与读屏一致）。
export const STEP_LABELS = {
  pending: '待执行', running: '执行中', done: '已完成', failed: '已失败',
  unknown: '结果未知 · 待核对', skipped: '已跳过', blocked: '需先确认',
}

export const TASK_STATUS_LABELS = {
  ready: '待继续', running: '执行中', waiting_user: '等待用户',
  suspended: '已暂停', completed: '已完成', failed: '已失败',
}

export const MODE_LABELS = { assist: '提示协助', step: '分步协作', delegate: '授权代办' }
