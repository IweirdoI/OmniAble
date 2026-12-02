import { createBatchReplay, parseCsvRows } from './batch-replay.js'

export const NATIVE_PLAN_SCHEMA = 'omniable.native-order-batch/v1'
export const NATIVE_PLAN_LIMIT = 128 * 1024
const fieldSlots = { 'native-order.product': 'productName', 'native-order.quantity': 'quantity' }

function checkedTemplate(input) {
  const fields = [
    { stepId: 's1', kind: 'field', controlKey: 'native-order.product', slot: 'productName', preconditions: [] },
    { stepId: 's2', kind: 'field', controlKey: 'native-order.quantity', slot: 'quantity', preconditions: [] },
    { stepId: 's3', kind: 'action', actionId: 'submit_form', preconditions: [] },
  ]
  if (input?.format !== 'mokoa.flow-template' || input.version !== 1 || input.formKey !== 'native-order' ||
      input.formVersionAtRecord !== 1 || input.scope !== 'windows_uia:native-order' ||
      !Array.isArray(input.steps) || input.steps.length !== fields.length ||
      !fields.every((expected, i) => Object.entries(expected).every(([key, value]) =>
        key === 'preconditions' ? Array.isArray(input.steps[i]?.[key]) && input.steps[i][key].length === 0
          : input.steps[i]?.[key] === value))) {
    throw new Error('请选择从原生合成订单表单录制的 v1 模板。')
  }
  return { format: input.format, version: 1, formKey: 'native-order', formVersionAtRecord: 1,
    scope: 'windows_uia:native-order', steps: fields }
}

export function validateNativePlan(input) {
  if (input?.schema !== NATIVE_PLAN_SCHEMA || !Array.isArray(input.rows) || !input.rows.length || input.rows.length > 100) {
    throw new Error('批次应包含 1 到 100 条虚构订单。')
  }
  const template = checkedTemplate(input.template)
  const rows = input.rows.map((row, i) => {
    const rowId = `r${String(i + 1).padStart(2, '0')}`
    const { productName, quantity } = row?.values || {}
    if (row?.rowId !== rowId || typeof productName !== 'string' || !productName.trim() ||
        !/^[^|\r\n\u0000-\u001f]{1,100}$/u.test(productName) || typeof quantity !== 'string' || !/^[1-9]\d{0,3}$/.test(quantity)) {
      throw new Error(`第 ${i + 1} 行需要商品名（1–100 字）和正整数数量（1–9999）。`)
    }
    return { rowId, values: { productName, quantity } }
  })
  return { schema: NATIVE_PLAN_SCHEMA, template, rows }
}

export function prepareNativePlan(template, csv) {
  const lines = csv.replace(/^\uFEFF/, '').split(/\r?\n/)
  if (lines[0]?.trim() !== 'productName,quantity') throw new Error('CSV 表头应为 productName,quantity。')
  for (const [index, line] of lines.entries()) {
    if (index > 0 && line.trim() && !/^(?:"(?:[^"]|"")*"|[^,"]*),[^,"]*$/u.test(line)) throw new Error(`CSV 第 ${index + 1} 行的列数或引号不正确。`)
  }
  const result = parseCsvRows(lines.join('\n'))
  if (!result.ok || result.errors.length) throw new Error(result.message || 'CSV 列数不一致。')
  return validateNativePlan({ schema: NATIVE_PLAN_SCHEMA, template, rows: result.rows })
}

export function createNativeBatch({ plan, runRow, storage, storageKey }) {
  plan = validateNativePlan(plan)
  let values = {}
  const form = {
    formKey: 'native-order', formVersion: 1,
    focus(controlKey) { return { ok: Object.hasOwn(fieldSlots, controlKey) } },
    fill(controlKey, value) { values[fieldSlots[controlKey]] = value; return { ok: true } },
    execute(actionId) {
      const row = values
      values = {}
      if (actionId !== 'submit_form' || !row.productName || !row.quantity) throw new Error('Native action arguments missing.')
      const result = runRow(plan.template, row)
      if (result?.status === 'verified' && /^[0-9a-f]{32}$/.test(result.receiptId)) {
        return { ok: true, receiptId: result.receiptId }
      }
      if (result?.status === 'not_submitted') return { ok: false, reason: 'native_stopped_before_submit' }
      // Lost transport or an ambiguous native response leaves the persisted intent unresolved.
      throw new Error('Native receipt unavailable.')
    },
  }
  return createBatchReplay({ ...plan, form, storage, storageKey })
}
