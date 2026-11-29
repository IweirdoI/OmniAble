// 按模板批量录入与逐行核对原型（TASK-030 / Issue #38）
// CSV → 预检必填项 → 预览前几行 → 确认本批目标/记录数 → 按行执行 → 暂停/取消/核对/继续。
// 每行独立状态机（pending/success/failed/needs_review/cancelled）；成功行永不重复提交；
// 外部提交结果未知转待核对，经人工确认后才继续；中途关闭并恢复不重跑已完成行。
// 语义对齐：TASK-022 运行记录（幂等、恢复跳过已完成步骤、结果未知转人工）、
// TASK-029 流程模板 mokoa.flow-template/v1（PR #84 定义的格式契约）。
// 纯逻辑、无 vue 依赖、不接 UI；真实批量回放落运行记录（TASK-022），契约见 docs/BATCH_REPLAY.md。

export const TEMPLATE_FORMAT = 'mokoa.flow-template'

export const ROW_STATE = {
  PENDING: 'pending',
  RUNNING: 'running',
  SUCCESS: 'success',
  FAILED: 'failed',
  NEEDS_REVIEW: 'needs_review',
  CANCELLED: 'cancelled',
}

const fail = (error, message) => ({ ok: false, error, message })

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

export function createBatchReplay({ template, rows, form, now = () => Date.now() } = {}) {
  const check = validateBatchTemplate(template)
  if (!check.ok) throw new Error(check.message)
  if (!Array.isArray(rows) || !rows.length) throw new Error('批量回放需要至少一行数据。')
  if (!form) throw new Error('批量回放需要目标表单。')

  const state = new Map(rows.map(row => [row.rowId, {
    rowId: row.rowId,
    values: { ...(row.values || {}) },
    state: ROW_STATE.PENDING,
    reason: null,
    attempts: 0,
    submittedAt: null,
  }]))
  const order = rows.map(row => row.rowId)
  const events = []
  let confirmed = false
  let paused = false
  let cancelled = false
  let awaitingReview = null
  let cursor = 0

  const log = (kind, detail) => events.push({ kind, detail, at: now() })
  const rowState = rowId => state.get(rowId)
  const counts = () => {
    const result = { success: 0, failed: 0, needs_review: 0, pending: 0, cancelled: 0 }
    for (const item of state.values()) result[item.state] += 1
    return result
  }

  // 单行执行：从模板步骤走一遍，行内失败不拖垮整批。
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
    for (let index = 0; index < template.steps.length; index += 1) {
      const step = template.steps[index]
      if (step.kind === 'field') {
        const value = step.slot != null ? row.values[step.slot] : step.value
        if (!form.focus(step.controlKey).ok) {
          row.state = ROW_STATE.FAILED
          row.reason = { code: 'focus_drift', message: `第 ${index + 1} 步无法定位控件 ${step.controlKey}。` }
          return { ok: true, rowId, state: row.state, reason: row.reason }
        }
        const filled = form.fill(step.controlKey, value)
        if (!filled.ok) {
          row.state = ROW_STATE.FAILED
          row.reason = { code: filled.reason, message: filled.message || `第 ${index + 1} 步填写 ${step.controlKey} 失败。` }
          return { ok: true, rowId, state: row.state, reason: row.reason }
        }
      } else if (step.kind === 'action') {
        const executed = form.execute(step.actionId)
        if (!executed.ok) {
          row.state = ROW_STATE.FAILED
          row.reason = { code: 'action_failed', message: `动作 ${step.actionId} 执行失败（${executed.reason}）。` }
          return { ok: true, rowId, state: row.state, reason: row.reason }
        }
        row.submittedAt = now()
        if (executed.external && executed.resultUnknown) {
          // 外部系统受理但回执未到：结果未知，不冒充成功/失败。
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
      return { ok: true, totalRows: report.totalRows, message: `已确认本批：${report.totalRows} 行；可开始逐行执行。` }
    },

    // 执行下一行；返回 null 表示没有可执行行。
    runNext() {
      if (!confirmed) return fail('not_confirmed', '请先预检并确认本批目标与记录数。')
      if (cancelled) return fail('cancelled', '本批已取消，剩余行不再执行。')
      if (paused) return fail('paused', '本批已暂停；恢复后继续。')
      if (awaitingReview) {
        return fail('awaiting_review', `行 ${awaitingReview} 结果未知，等待人工核对后再继续。`)
      }
      const rowId = nextRunnable()
      if (rowId == null) return null
      const result = executeRow(rowId)
      cursor += 1
      if (result.batchStopped) log('batch_stopped_for_review', rowId)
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
      return { ok: true, message: '本批已暂停；已完成行不会重跑，恢复后从未完成行继续。' }
    },

    resume(actor) {
      if (!paused) return fail('not_paused', '本批不在暂停中。')
      paused = false
      log('batch_resumed', actor?.name || 'staff')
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
      row.resolvedDecision = decision
      row.resolvedBy = actor?.name || 'staff'
      row.state = decision === 'confirmed' ? ROW_STATE.SUCCESS : ROW_STATE.FAILED
      row.reason = {
        code: decision === 'confirmed' ? 'review_confirmed' : 'review_rejected',
        message: decision === 'confirmed' ? '人工核对确认外部结果成立。' : '人工核对确认外部结果未成立。',
      }
      awaitingReview = null
      log('review_resolved', `${rowId} -> ${decision}`)
      return { ok: true, rowId, state: row.state, message: `行 ${rowId} 核对完成（${decision}）；可继续执行剩余行。` }
    },

    // 修改失败行的输入后重试；成功行与待核对行不允许改值。
    updateRowValues(rowId, values) {
      const row = rowState(rowId)
      if (!row) return fail('unknown_row', `没有行 ${rowId}。`)
      if (row.state === ROW_STATE.SUCCESS) return fail('already_success', '成功行不重复提交，也不能改值。')
      if (row.state === ROW_STATE.NEEDS_REVIEW) return fail('awaiting_review', '待核对行先经人工核对，再决定后续。')
      if (row.state === ROW_STATE.CANCELLED) return fail('cancelled_row', '已取消行不再执行。')
      row.values = { ...row.values, ...(values || {}) }
      return { ok: true, values: { ...row.values }, message: `行 ${rowId} 输入已更新；可重试。` }
    },

    retryRow(rowId) {
      const row = rowState(rowId)
      if (!row) return fail('unknown_row', `没有行 ${rowId}。`)
      if (row.state !== ROW_STATE.FAILED) {
        return fail('not_retryable', `行 ${rowId} 状态为 ${row.state}，只有失败行可重试。`)
      }
      row.state = ROW_STATE.PENDING
      row.reason = null
      const index = order.indexOf(rowId)
      if (index < cursor) cursor = index
      return { ok: true, rowId, message: `行 ${rowId} 已重新排队（第 ${row.attempts + 1} 次执行）；成功行不受影响。` }
    },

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
          }
        }),
        events: [...events],
      }
    },
  }
}
