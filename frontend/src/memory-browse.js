// TASK-014：已保存记忆浏览（只读、分页、筛选），独立于本轮聊天召回。
// 状态与请求封装独立于 Vue 可单测；过期响应丢弃（操作号守卫）。
// 契约：GET /memories/{user}（offset/limit/筛选，稳定创建时间倒序；
// total 超浏览上限返回 400 要求细化筛选，文案原样展示）；
// GET /memories/{user}/{id}（详情，跨用户/不存在 404）。

export const MEMORY_TYPES = [
  ['', '全部类型'],
  ['preference', '偏好'],
  ['knowledge', '知识（聚合）'],
  ['tool_call', '工具调用'],
  ['document_chunk', '文档片段'],
  ['project_context', '项目上下文'],
  ['feedback', '反馈'],
]

export const MEMORY_SOURCES = [
  ['', '全部来源'],
  ['chat', '对话'],
  ['manual', '手动'],
  ['document', '文档'],
  ['tool_result', '工具结果'],
  ['conversation', '会话沉淀'],
]

const mapItem = (item) => ({
  id: item.memory_id || item.id,
  type: item.memory_type || 'unknown',
  source: item.source || '',
  scene: item.scene_id || '',
  version: item.version ?? 1,
  latest: item.is_latest !== false,
  content: item.content || '',
  createdAt: item.created_at || '',
})

export function createMemoryBrowser(state, request, now = () => '') {
  let listVersion = 0
  let detailVersion = 0

  function reset() {
    listVersion += 1
    detailVersion += 1
    state.status = 'idle'
    state.items = []
    state.total = 0
    state.offset = 0
    state.error = null
    state.updatedAt = null
    state.detail = null
  }

  // 列表：offset=0 重置分页；offset>0 追加（加载更多）。过期响应丢弃。
  async function load(user, filters = {}, { offset = 0, limit = 20 } = {}) {
    const version = ++listVersion
    if (offset === 0) state.status = 'loading'
    try {
      const params = new URLSearchParams({ offset: String(offset), limit: String(limit) })
      for (const [key, value] of Object.entries(filters)) {
        if (value !== '' && value !== null && value !== undefined) params.set(key, String(value))
      }
      const data = await request(
        `/memories/${encodeURIComponent(user)}?${params.toString()}`)
      if (version !== listVersion) return false
      const mapped = (data.items || []).map(mapItem)
      state.items = offset === 0 ? mapped : [...state.items, ...mapped]
      state.total = data.total ?? state.items.length
      state.offset = offset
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

  const loadMore = (user, filters = {}) =>
    load(user, filters, { offset: state.items.length })

  // 详情：被更新的打开取代时返回 null（调用方不得回填）。
  async function openDetail(user, memoryId) {
    const version = ++detailVersion
    try {
      const data = await request(
        `/memories/${encodeURIComponent(user)}/${encodeURIComponent(memoryId)}`)
      if (version !== detailVersion) return null
      const record = data.memory || {}
      state.detail = { ...mapItem(record), raw: record, updatedAt: now() }
      return state.detail
    } catch (error) {
      if (version !== detailVersion) return null
      throw error
    }
  }

  function closeDetail() {
    detailVersion += 1
    state.detail = null
  }

  return { reset, load, loadMore, openDetail, closeDetail }
}