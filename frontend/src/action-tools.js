// TASK-021（Issue #29）：工作台只读动作按钮。
//
// 目录与能力开关由 /workspace/actions 下发；执行统一走
// /workspace/actions/{name}，后端与模型 tool_call 共用 dispatch_action。
// 这里只做目录读取、参数表单与结果呈现，不实现第二套动作逻辑。

export const ACTION_FORMS = {
  calculate: [
    { key: 'expression', label: '数学表达式', required: true, placeholder: '365 * 3 + (12 * 30)' },
  ],
  read_file: [
    { key: 'path', label: '文件相对路径', required: true, placeholder: 'notes/plan.md' },
  ],
  list_directory: [
    { key: 'path', label: '目录相对路径（留空为根目录）', placeholder: '.' },
  ],
  get_current_datetime: [],
  search_files: [
    { key: 'pattern', label: '文件名 glob 模式', required: true, placeholder: '*.py' },
    { key: 'path', label: '起始目录（留空为根目录）', placeholder: '.' },
  ],
  search_content: [
    { key: 'pattern', label: '搜索正则', required: true },
    { key: 'path', label: '起始目录（留空为根目录）', placeholder: '.' },
    { key: 'glob', label: '文件名过滤（glob）', placeholder: '*' },
    { key: 'context', label: '上下文行数', type: 'number' },
    { key: 'case_sensitive', label: '区分大小写', type: 'checkbox' },
  ],
}

export function createActionTools(state, request) {
  let loadVersion = 0
  let runVersion = 0

  async function load() {
    const version = ++loadVersion
    state.status = 'loading'
    state.error = null
    try {
      const data = await request('/actions')
      if (version !== loadVersion) return false
      state.enabled = !!data.enabled
      state.items = data.actions || []
      state.status = 'ready'
      return true
    } catch (error) {
      if (version !== loadVersion) return false
      state.error = error.message
      state.status = 'error'
      return false
    }
  }

  async function run(name, args) {
    const version = ++runVersion
    state.running = true
    state.error = null
    state.result = null
    try {
      const data = await request(`/actions/${encodeURIComponent(name)}`, {
        method: 'POST', body: JSON.stringify({ arguments: args }),
      })
      if (version !== runVersion) return false
      state.result = { name, content: data.result ?? '' }
      return true
    } catch (error) {
      if (version !== runVersion) return false
      state.error = error.message
      return false
    } finally {
      if (version === runVersion) state.running = false
    }
  }

  function reset() {
    loadVersion += 1
    runVersion += 1
    state.status = 'idle'
    state.items = []
    state.enabled = false
    state.error = null
    state.result = null
    state.running = false
  }

  return { load, run, reset }
}
