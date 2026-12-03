// 按模板批量录入与逐行核对原型（TASK-030 / Issue #38）
// CSV → 预检必填项 → 预览前几行 → 确认本批目标/记录数 → 按行执行 → 暂停/取消/核对/继续。
// 每行独立状态机（pending/success/failed/needs_review/cancelled）；成功行永不重复提交；
// 外部提交结果未知转待核对，经人工确认后才继续；中途关闭并恢复不重跑已完成行。
// 语义对齐：TASK-022 运行记录（幂等、恢复跳过已完成步骤、结果未知转人工）、
// TASK-029 流程模板 mokoa.flow-template/v1（PR #84 定义的格式契约）。
// 纯逻辑、无 vue 依赖、不接 UI；真实批量回放落运行记录（TASK-022），契约见 docs/BATCH_REPLAY.md。

export const TEMPLATE_FORMAT = 'mokoa.flow-template'
export const STATE_FORMAT = 'mokoa.batch-replay-state/v1'

export const ROW_STATE = {
  PENDING: 'pending',
  RUNNING: 'running',
  SUCCESS: 'success',
  FAILED: 'failed',
  NEEDS_REVIEW: 'needs_review',
  CANCELLED: 'cancelled',
}

const fail = (error, message) => ({ ok: false, error, message })
const canonical = value => JSON.stringify(value, (_, item) => safeObject(item)
  ? Object.fromEntries(Object.entries(item).sort(([a], [b]) => a.localeCompare(b))) : item)
const safeObject = value => value && typeof value === 'object' && !Array.isArray(value) ? value : null

// 模板最小校验：mokoa.flow-template/v1 契约（完整格式见 docs/FLOW_TEMPLATE.md，PR #84）。
// PR #84 合入后可与其 validateTemplate 整理为单一来源。
export function validateBatchTemplate(template) {
  if (!template || template.format !== TEMPLATE_FORMAT) return fail('invalid_template', '模板缺少 mokoa.flow-template 格式标识。')
  if (template.version !== 1) return fail('invalid_template', '模板 schema 版本必须是 1。')
  if (!Array.isArray(template.steps) || !template.steps.length) return fail('invalid_template', '模板缺少步骤。')
  if (!Number.isInteger(template.formVersionAtRecord)) return fail('invalid_template', '模板缺少录制时表单版本。')
  return { ok: true }
}

// 简易 CSV：首行表头 = 参数槽名；支持双引号包裹与引号转义；空行跳过。
export function parseCsvRows(csvText, { rowIdPrefix = 'r' } = {}) {
  const lines = String(csvText || '').replace(/\r\n?/g, '\n').split('\n').filter(line => line.trim().length)
  if (!lines.length) return fail('empty_csv', 'CSV 内容为空。')
  const parseLine = (line) => {
    const cells = []
    let current = ''
    let quoted = false
    for (let index = 0; index < line.length; index += 1) {
      const char = line[index]
      if (quoted) {
        if (char === '"' && line[index + 1] === '"') {
          current += '"'
          index += 1
        } else if (char === '"') {
          quoted = false
        } else {
          current += char
        }
      } else if (char === '"') {
        quoted = true
      } else if (char === ',') {
        cells.push(current.trim())
        current = ''
      } else {
        current += char
      }
    }
    cells.push(current.trim())
    return cells
  }
  const headers = parseLine(lines[0])
  if (headers.some(header => !header)) return fail('invalid_header', 'CSV 表头存在空列名。')
  const rows = []
  const errors = []
  for (let index = 1; index < lines.length; index += 1) {
    const cells = parseLine(lines[index])
    if (cells.length !== headers.length) {
      errors.push({ line: index + 1, detail: `列数 ${cells.length} 与表头 ${headers.length} 不一致。` })
      continue
    }
    const values = {}
    headers.forEach((header, position) => { values[header] = cells[position] })
    rows.push({ rowId: `${rowIdPrefix}${String(index).padStart(2, '0')}`, values })
  }
  return { ok: true, rows, errors }
}

// 虚构业务表单夹具：逐行执行的真实目标；支持注入无效值与"外部提交结果未知"。
export function createSyntheticBatchForm({
  formKey = 'stock-order',
  formVersion = 5,
  fields,
  actions = ['submit_form'],
  invalidValues = {},
  unknownSubmitValues = [],
} = {}) {
  const controls = {}
  for (const item of fields) {
    controls[item.controlKey] = { kind: item.kind || 'text', value: null, exists: true }
  }
  const unknownSet = new Set(unknownSubmitValues)
  let submittedCount = 0
  return {
    formKey,
    formVersion,
    controls,
    get submittedCount() {
      return submittedCount
    },
    focus(controlKey) {
      return controls[controlKey]?.exists ? { ok: true } : { ok: false, reason: 'no_control' }
    },
    fill(controlKey, value) {
      const control = controls[controlKey]
      if (!control || !control.exists) return { ok: false, reason: 'no_control' }
      if (control.kind === 'password') return { ok: false, reason: 'sensitive_control' }
      const invalid = invalidValues[controlKey]
      if (Array.isArray(invalid) && invalid.includes(value)) {
        return { ok: false, reason: 'invalid_value', message: `${controlKey} 的取值 ${value} 未通过表单校验。` }
      }
      control.value = value
      return { ok: true }
    },
    execute(actionId) {
      if (!actions.includes(actionId)) return { ok: false, reason: 'unknown_action' }
      const product = controls[`${formKey}.product`]?.value
      submittedCount += 1
      if (product != null && unknownSet.has(product)) {
        // 外部系统受理但回执未到：结果未知，不冒充成功/失败。
        return { ok: true, external: true, resultUnknown: true, submitted: submittedCount }
      }
      return { ok: true, submitted: submittedCount }
    },
    // 每行之间复位字段值；提交计数保留在批次层面用于审计。
    reset() {
      for (const control of Object.values(controls)) control.value = null
    },
  }
}

const missingSlotsFor = (template, values) => {
  const missing = []
  for (const step of template.steps) {
    // CSV 空单元格（空字符串）与缺键同样视为未提供。
    const value = values[step.slot]
    if (step.kind === 'field' && step.slot != null && (value == null || value === '')) {
      missing.push(step.slot)
    }
  }
  return [...new Set(missing)]
}

export function createBatchReplay({
  template, rows, form, now = () => Date.now(), savedState = null,
  storage = null, storageKey = null, batchId = storageKey,
} = {}) {
  const check = validateBatchTemplate(template)
  if (!check.ok) throw new Error(check.message)
  if (!Array.isArray(rows) || !rows.length) throw new Error('批量回放需要至少一行数据。')
  if (!form) throw new Error('批量回放需要目标表单。')
  if (rows.some(row => typeof row.rowId !== 'string' || !row.rowId || !safeObject(row.values)) || new Set(rows.map(row => row.rowId)).size !== rows.length) throw new Error('批次行身份无效或重复。')
  template = JSON.parse(JSON.stringify(template))
  const binding = { batchId, template, formKey: form.formKey, formVersion: form.formVersion }

  const state = new Map(rows.map(row => [row.rowId, {
    rowId: row.rowId,
    values: { ...(row.values || {}) },
    state: ROW_STATE.PENDING,
    reason: null,
    attempts: 0,
    submittedAt: null,
    // 步骤级账本：记录每步已发生的事实（ok/submitted/result_unknown/failed），
    // 重试从断点续跑；已提交动作永不重复执行。
    stepLedger: [],
    committedSubmissions: 0,
  }]))
  const order = rows.map(row => row.rowId)
  const events = []
  const durableStorage = storage || (
    storageKey && typeof globalThis !== 'undefined' ? globalThis.localStorage : null
  )
  let persistenceError = null
  let confirmed = false
  let paused = false
  let cancelled = false
  let awaitingReview = null
  let cursor = 0
  let storedRaw = null

  // 跨重启恢复块：定义见下方 helpers 之后（依赖 rowState/log）。
  const applySavedState = (saved) => {
    const invalid = () => { throw new Error('恢复存档无效或与批次、模板、表单版本及行数据不匹配；请人工核对，禁止重新执行。') }
    if (!safeObject(saved) || canonical(saved.binding) !== canonical(binding) || !Array.isArray(saved.rows) || saved.rows.length !== rows.length || !Number.isInteger(saved.cursor) || saved.cursor < 0 || saved.cursor > rows.length) invalid()
    for (let index = 0; index < rows.length; index += 1) {
      const item = saved.rows[index]
      if (!safeObject(item) || item.rowId !== rows[index].rowId || canonical(item.values) !== canonical(rows[index].values) || !Object.values(ROW_STATE).includes(item.state) || !Number.isInteger(item.attempts) || item.attempts < 0 || !Number.isInteger(item.committedSubmissions) || item.committedSubmissions < 0 || !Array.isArray(item.stepLedger)) invalid()
      if (item.resolvedDecision && (!['confirmed', 'rejected'].includes(item.resolvedDecision) || item.state !== (item.resolvedDecision === 'confirmed' ? ROW_STATE.SUCCESS : ROW_STATE.FAILED))) invalid()
      const stepIds = new Set()
      for (const entry of item.stepLedger) {
        const step = template.steps.find(step => step.stepId === entry?.stepId)
        if (!step || stepIds.has(entry.stepId) || !(step.kind === 'action' ? ['submitting', 'submitted', 'result_unknown', 'failed'] : ['ok', 'failed']).includes(entry.status)) invalid()
        stepIds.add(entry.stepId)
      }
      if (item.committedSubmissions !== item.stepLedger.filter(entry => ['submitted', 'result_unknown'].includes(entry.status)).length) invalid()
    }
    for (const item of saved.rows) {
      const row = state.get(item.rowId)
      if (!row) continue
      row.values = { ...(item.values || {}) }
      row.attempts = item.attempts || 0
      row.submittedAt = item.submittedAt || null
      row.stepLedger = Array.isArray(item.stepLedger) ? item.stepLedger.map(entry => ({ ...entry })) : []
      row.committedSubmissions = item.committedSubmissions || 0
      row.reason = item.reason || null
      row.resolvedDecision = item.resolvedDecision || null
      row.resolvedBy = item.resolvedBy || null
      if (item.state === ROW_STATE.RUNNING || item.stepLedger.some(entry => entry.status === 'submitting')) {
        // 保存时正在执行的行：结果未知，转待核对，不冒充成功也不盲目重跑。
        row.state = ROW_STATE.NEEDS_REVIEW
        row.reason = { code: 'interrupted_restart', message: '服务重启时该行正在执行；结果未知，等待人工核对，不会自动重跑。' }
      } else {
        row.state = item.state
      }
    }
    cursor = 0
    cancelled = saved.cancelled === true
    const stillWaiting = order.find(rowId => rowState(rowId).state === ROW_STATE.NEEDS_REVIEW && !rowState(rowId).resolvedDecision)
    if (stillWaiting) awaitingReview = stillWaiting
    log('batch_restored', `${saved.rows.length} 行状态已恢复`)
  }

  const log = (kind, detail) => events.push({ kind, detail, at: now() })
  const rowState = rowId => state.get(rowId)
  const counts = () => {
    const result = { success: 0, failed: 0, needs_review: 0, pending: 0, cancelled: 0 }
    for (const item of state.values()) result[item.state] += 1
    return result
  }

  const readStoredState = () => {
    if (!storageKey) return null
    try {
      storedRaw = durableStorage.getItem(storageKey)
      if (storedRaw === null) return null
      const parsed = JSON.parse(storedRaw)
      if (!safeObject(parsed) || parsed.schema !== STATE_FORMAT || !safeObject(parsed.state)) throw new Error('invalid archive')
      return parsed.state
    } catch {
      throw new Error('无法读取有效批次存档；请恢复存储并人工核对，禁止当作新批次重跑。')
    }
  }

  // 跨重启恢复：按导出的状态原样重建；保存时处于 running 的行视为
  // 中断——转待核对（结果未知），不冒充成功也不盲目重跑（TASK-022 语义）。
  const storedState = readStoredState()
  if (savedState !== null && storedState !== null && canonical(savedState) !== canonical(storedState)) {
    throw new Error('已保存的批次记录较新，请从存储重新读取和核对。')
  }
  const restoredState = savedState ?? storedState
  if (restoredState !== null) {
    applySavedState(restoredState)
  }

  // 单行执行：从步骤账本断点续跑，行内失败不拖垮整批。
  // 已提交的动作步骤永不重复执行；提交之后再失败 → 整行结果未知（转待核对）。
  function executeRow(rowId) {
    const row = rowState(rowId)
    row.state = ROW_STATE.RUNNING
    row.attempts += 1
    const missing = missingSlotsFor(template, row.values)
    if (missing.length) {
      row.state = ROW_STATE.FAILED
      row.reason = { code: 'missing_slot', message: `缺少必填槽位取值：${missing.join('、')}。` }
      return { ok: true, rowId, state: row.state, reason: row.reason }
    }
    const settled = new Set(
      row.stepLedger.filter(item => item.status !== 'failed').map(item => item.stepId),
    )
    // 每步只保留当前状态：重试覆盖原 failed 记录，账本不含历史重复项。
    const record = (stepId, status, detail = '') => {
      row.stepLedger = row.stepLedger.filter(item => item.stepId !== stepId)
      row.stepLedger.push({ stepId, status, detail, at: now() })
    }
    const failRow = (code, message) => {
      // 提交已发生而后续步骤失败：整行结果未知，转人工核对，绝不盲目重试。
      if (row.committedSubmissions > 0) {
        row.state = ROW_STATE.NEEDS_REVIEW
        row.reason = { code: 'submitted_then_failed', message: `已提交 ${row.committedSubmissions} 次动作后出现失败（${code}）；结果未知，等待人工核对。` }
        awaitingReview = rowId
        return { ok: true, rowId, state: row.state, reason: row.reason, batchStopped: true }
      }
      row.state = ROW_STATE.FAILED
      row.reason = { code, message }
      return { ok: true, rowId, state: row.state, reason: row.reason }
    }
    for (let index = 0; index < template.steps.length; index += 1) {
      const step = template.steps[index]
      if (settled.has(step.stepId)) continue
      if (step.kind === 'field') {
        const value = step.slot != null ? row.values[step.slot] : step.value
        if (!form.focus(step.controlKey).ok) {
          record(step.stepId, 'failed', 'focus_drift')
          return failRow('focus_drift', `第 ${index + 1} 步无法定位控件 ${step.controlKey}。`)
        }
        const filled = form.fill(step.controlKey, value)
        if (!filled.ok) {
          record(step.stepId, 'failed', filled.reason)
          return failRow(filled.reason, filled.message || `第 ${index + 1} 步填写 ${step.controlKey} 失败。`)
        }
        record(step.stepId, 'ok')
      } else if (step.kind === 'action') {
        // Save intent before any external effect; an interrupted intent requires review.
        record(step.stepId, 'submitting')
        if (!persistState()) return persistenceError
        let executed
        try {
          executed = form.execute(step.actionId)
          if (typeof executed?.ok !== 'boolean') throw new Error('invalid action receipt')
        } catch {
          row.state = ROW_STATE.NEEDS_REVIEW
          row.reason = { code: 'action_result_unknown', message: '动作中断，提交结果未知，需人工核对。' }
          awaitingReview = rowId
          return { ok: true, rowId, state: row.state, reason: row.reason, batchStopped: true }
        }
        if (!executed.ok) {
          record(step.stepId, 'failed', executed.reason)
          return failRow('action_failed', `动作 ${step.actionId} 执行失败（${executed.reason}）。`)
        }
        // 动作一旦执行即产生外部副作用：记入已提交账本。
        row.committedSubmissions += 1
        row.submittedAt = now()
        record(step.stepId, executed.external && executed.resultUnknown ? 'result_unknown' : 'submitted', executed.receiptId || '')
        if (executed.external && executed.resultUnknown) {
          row.state = ROW_STATE.NEEDS_REVIEW
          row.reason = { code: 'external_result_unknown', message: '外部系统已受理但回执未到；结果未知，等待人工核对。' }
          awaitingReview = rowId
          return { ok: true, rowId, state: row.state, reason: row.reason, batchStopped: true }
        }
      }
    }
    row.state = ROW_STATE.SUCCESS
    return { ok: true, rowId, state: ROW_STATE.SUCCESS }
  }

  function nextRunnable() {
    while (cursor < order.length) {
      const row = rowState(order[cursor])
      if (row.state === ROW_STATE.PENDING) return order[cursor]
      cursor += 1
    }
    return null
  }

  function precheck() {
    const mismatch = form.formKey !== template.formKey || form.formVersion !== template.formVersionAtRecord
    const rowProblems = order.map(rowId => ({
      rowId,
      missingSlots: missingSlotsFor(template, rowState(rowId).values),
    })).filter(item => item.missingSlots.length)
    return {
      ok: !mismatch && rowProblems.length === 0,
      versionCompatible: !mismatch,
      expected: { formKey: template.formKey, formVersion: template.formVersionAtRecord },
      actual: { formKey: form.formKey, formVersion: form.formVersion },
      rowProblems,
      totalRows: order.length,
      message: mismatch
        ? `表单版本不兼容：模板录制于 v${template.formVersionAtRecord}，当前 v${form.formVersion}。`
        : rowProblems.length
          ? `${rowProblems.length} 行缺少必填槽位取值；执行时这些行会失败，可先补全。`
          : `预检通过：${order.length} 行、${template.steps.length} 步/行。`,
    }
  }

  const serializeState = () => ({
    binding: JSON.parse(JSON.stringify(binding)),
    cancelled,
    rows: order.map(rowId => {
      const item = rowState(rowId)
      return {
        rowId: item.rowId,
        state: item.state,
        values: { ...item.values },
        reason: item.reason,
        attempts: item.attempts,
        submittedAt: item.submittedAt,
        resolvedDecision: item.resolvedDecision || null,
        resolvedBy: item.resolvedBy || null,
        stepLedger: item.stepLedger.map(entry => ({ ...entry })),
        committedSubmissions: item.committedSubmissions,
      }
    }),
    cursor,
  })

  const persistState = () => {
    if (persistenceError) return false
    if (!durableStorage || !storageKey) return true
    try {
      if (durableStorage.getItem(storageKey) !== storedRaw) {
        throw new Error('batch state changed')
      }
      const next = JSON.stringify({ schema: STATE_FORMAT, state: serializeState() })
      durableStorage.setItem(storageKey, next)
      storedRaw = next
      return true
    } catch {
      confirmed = false
      paused = true
      persistenceError = fail('persistence_failed', '保存批次状态失败，已停止执行；恢复存储并重新加载后核对提交结果。')
      log('persistence_failed', persistenceError.message)
      return false
    }
  }

  return {
    // 预检：表单版本兼容 + 每行必填槽位检查，执行前把问题摆到桌面上。
    precheck,

    // 预览前几行的映射结果。
    preview(limit = 3) {
      return {
        ok: true,
        total: order.length,
        rows: order.slice(0, limit).map(rowId => {
          const row = rowState(rowId)
          return {
            rowId,
            values: { ...row.values },
            missingSlots: missingSlotsFor(template, row.values),
            steps: template.steps.map((step, index) =>
              step.kind === 'field'
                ? `${index + 1}. 填写 ${step.controlKey} ← ${step.slot != null ? `槽 ${step.slot} = ${row.values[step.slot] ?? '（缺）'}` : `常量 ${JSON.stringify(step.value)}`}`
                : `${index + 1}. 执行动作 ${step.actionId}`),
          }
        }),
      }
    },

    // 确认本批目标与记录数；确认前不执行任何行。
    confirmBatch(actor) {
      if (confirmed) return fail('already_confirmed', '本批已确认。')
      const report = precheck()
      if (!report.versionCompatible) {
        return fail('version_incompatible', report.message)
      }
      confirmed = true
      log('batch_confirmed', `${actor?.name || 'local_user'} 确认 ${report.totalRows} 行`)
      if (!persistState()) return persistenceError
      return { ok: true, totalRows: report.totalRows, message: `已确认本批：${report.totalRows} 行；可开始逐行执行。` }
    },

    // 执行下一行；返回 null 表示没有可执行行。
    runNext() {
      if (persistenceError) return persistenceError
      if (!confirmed) return fail('not_confirmed', '请先预检并确认本批目标与记录数。')
      if (cancelled) return fail('cancelled', '本批已取消，剩余行不再执行。')
      if (paused) return fail('paused', '本批已暂停；恢复后继续。')
      if (awaitingReview) {
        return fail('awaiting_review', `行 ${awaitingReview} 结果未知，等待人工核对后再继续。`)
      }
      if (form.formKey !== binding.formKey || form.formVersion !== binding.formVersion) {
        confirmed = false
        return fail('version_incompatible', '表单已变化，执行已停止。')
      }
      const rowId = nextRunnable()
      if (rowId == null) return null
      const result = executeRow(rowId)
      cursor += 1
      if (result.batchStopped) log('batch_stopped_for_review', rowId)
      if (!persistState()) return persistenceError
      return result
    },

    // 连续执行直到批次结束、暂停/取消、或遇到待核对行。
    runAll() {
      const executed = []
      for (;;) {
        const result = this.runNext()
        if (result === null) break
        if (!result.ok) return { ...result, executed }
        executed.push(result)
        if (result.batchStopped) break
      }
      return { ok: true, executed, counts: counts() }
    },

    pause(actor) {
      if (cancelled) return fail('cancelled', '本批已取消。')
      paused = true
      log('batch_paused', actor?.name || 'staff')
      if (!persistState()) return persistenceError
      return { ok: true, message: '本批已暂停；已完成行不会重跑，恢复后从未完成行继续。' }
    },

    resume(actor) {
      if (!paused) return fail('not_paused', '本批不在暂停中。')
      paused = false
      log('batch_resumed', actor?.name || 'staff')
      if (!persistState()) return persistenceError
      return { ok: true, message: '本批已恢复；从未完成行继续，成功行不重复提交。' }
    },

    // 取消：剩余行标记 cancelled；已成功/失败/待核对行保留事实。
    cancelBatch(actor, { reason } = {}) {
      if (cancelled) return fail('cancelled', '本批已取消。')
      cancelled = true
      for (const item of state.values()) {
        if (item.state === ROW_STATE.PENDING) item.state = ROW_STATE.CANCELLED
      }
      log('batch_cancelled', reason || actor?.name || 'staff')
      if (!persistState()) return persistenceError
      return { ok: true, counts: counts(), message: '本批已取消；剩余行标记为已取消，已完成行保留记录。' }
    },

    // 待核对的行经人工核对：确认结果成立（继续）或结果未成立（转失败）。
    resolveReview(actor, rowId, { decision } = {}) {
      const row = rowState(rowId)
      if (!row) return fail('unknown_row', `没有行 ${rowId}。`)
      // 幂等先于状态守卫：核对生效后行状态已前进，重复提交仍返回首次结论。
      if (row.resolvedDecision) {
        return { ok: true, duplicate: true, decision: row.resolvedDecision, message: '该行已有核对结论；重复提交返回同一结果。' }
      }
      if (row.state !== ROW_STATE.NEEDS_REVIEW) {
        return fail('not_awaiting', `行 ${rowId} 不在待核对状态。`)
      }
      if (decision !== 'confirmed' && decision !== 'rejected') {
        return fail('invalid_decision', '核对结论只能是 confirmed（结果成立）或 rejected（结果未成立）。')
      }
      if (decision === 'confirmed') {
        for (const entry of row.stepLedger) {
          if (entry.status === 'submitting') { entry.status = 'submitted'; row.committedSubmissions += 1 }
        }
      }
      if (decision === 'rejected') row.stepLedger = row.stepLedger.filter(entry => entry.status !== 'submitting')
      row.resolvedDecision = decision
      row.resolvedBy = actor?.name || 'staff'
      row.state = decision === 'confirmed' ? ROW_STATE.SUCCESS : ROW_STATE.FAILED
      row.reason = {
        code: decision === 'confirmed' ? 'review_confirmed' : 'review_rejected',
        message: decision === 'confirmed' ? '人工核对确认外部结果成立。' : '人工核对确认外部结果未成立。',
      }
      awaitingReview = order.find(id => rowState(id).state === ROW_STATE.NEEDS_REVIEW) ?? null
      log('review_resolved', `${rowId} -> ${decision}`)
      if (!persistState()) return persistenceError
      return { ok: true, rowId, state: row.state, message: `行 ${rowId} 核对完成（${decision}）；可继续执行剩余行。` }
    },

    // 修改失败行的输入后重试；成功行与待核对行不允许改值。
    updateRowValues(rowId, values) {
      const row = rowState(rowId)
      if (!row) return fail('unknown_row', `没有行 ${rowId}。`)
      if (row.state === ROW_STATE.SUCCESS) return fail('already_success', '成功行不重复提交，也不能改值。')
      if (row.state === ROW_STATE.NEEDS_REVIEW) return fail('awaiting_review', '待核对行先经人工核对，再决定后续。')
      if (row.state === ROW_STATE.CANCELLED) return fail('cancelled_row', '已取消行不再执行。')
      if (cancelled) return fail('cancelled', '本批已取消。')
      row.values = { ...row.values, ...(values || {}) }
      if (row.state === ROW_STATE.PENDING) confirmed = false
      if (!persistState()) return persistenceError
      return { ok: true, values: { ...row.values }, message: `行 ${rowId} 输入已更新；可重试。` }
    },

    retryRow(rowId, { reconfirmed = false, actor } = {}) {
      if (cancelled) return fail('cancelled', '本批已取消。')
      const row = rowState(rowId)
      if (!row) return fail('unknown_row', `没有行 ${rowId}。`)
      if (row.state === ROW_STATE.SUCCESS) {
        return fail('not_retryable', '成功行不重复提交，也无法重试。')
      }
      if (row.committedSubmissions > 0) {
        return fail('review_required', `行 ${rowId} 已有 ${row.committedSubmissions} 次已提交动作；请先经人工核对，不能直接重试。`)
      }
      if (row.state !== ROW_STATE.FAILED) {
        return fail('not_retryable', `行 ${rowId} 状态为 ${row.state}，只有失败行可重试。`)
      }
      // 重试前重新核对授权与参数：调用方必须显式确认本轮重试已获授权。
      if (!reconfirmed) {
        return fail('reauthorization_required', '重试前需重新核对授权与参数；请携带 reconfirmed: true 再次发起。')
      }
      row.state = ROW_STATE.PENDING
      row.reason = null
      row.stepLedger = []
      row.resolvedDecision = null
      row.resolvedBy = null
      const index = order.indexOf(rowId)
      if (index < cursor) cursor = index
      log('row_retried', `${rowId} by ${actor?.name || 'staff'} (reconfirmed)`)
      if (!persistState()) return persistenceError
      return { ok: true, rowId, message: `行 ${rowId} 已重新排队（第 ${row.attempts + 1} 次执行）；已完成的步骤与成功行不受影响。` }
    },

    // 跨重启恢复的导出：行状态、步骤账本与游标原样带走。
    exportState: serializeState,

    snapshot() {
      return {
        confirmed,
        paused,
        cancelled,
        awaitingReview,
        counts: counts(),
        rows: order.map(rowId => {
          const item = rowState(rowId)
          return {
            rowId: item.rowId,
            state: item.state,
            reason: item.reason,
            attempts: item.attempts,
            values: { ...item.values },
            stepLedger: item.stepLedger.map(entry => ({ ...entry })),
            committedSubmissions: item.committedSubmissions,
          }
        }),
        events: [...events],
      }
    },
  }
}
