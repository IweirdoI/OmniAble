import test from 'node:test'
import assert from 'node:assert/strict'

import {
  ROW_STATE, TEMPLATE_FORMAT, parseCsvRows, validateBatchTemplate,
  createBatchReplay, createSyntheticBatchForm,
} from '../src/batch-replay.js'

const staff = { name: '现场-小魏' }

const template = {
  format: TEMPLATE_FORMAT,
  version: 1,
  templateVersion: 1,
  name: '订单备货批量录入',
  formKey: 'stock-order',
  formVersionAtRecord: 5,
  scope: 'in_app:stock-order',
  steps: [
    { stepId: 's1', kind: 'field', controlKey: 'stock-order.product', fieldType: 'text', slot: 'productName', value: null, preconditions: [] },
    { stepId: 's2', kind: 'field', controlKey: 'stock-order.quantity', fieldType: 'number', slot: 'quantity', value: null, preconditions: [] },
    { stepId: 's3', kind: 'action', actionId: 'submit_form', preconditions: [] },
  ],
}

const CSV = [
  'productName,quantity',
  '收纳盒A,2',
  '相框B,1',
  '杯C,5',
  '收纳盒D,-1',
  '收纳盒E,4',
  '相框F,2',
  '断供商品X,3',
  '杯G,6',
  '收纳盒H,1',
  '相框I,8',
].join('\n')

function makeForm() {
  return createSyntheticBatchForm({
    fields: [
      { controlKey: 'stock-order.product', kind: 'text' },
      { controlKey: 'stock-order.quantity', kind: 'number' },
    ],
    invalidValues: { 'stock-order.quantity': ['-1'] },
    unknownSubmitValues: ['断供商品X'],
  })
}

function makeBatch() {
  const parsed = parseCsvRows(CSV)
  assert.ok(parsed.ok)
  const form = makeForm()
  const batch = createBatchReplay({ template, rows: parsed.rows, form })
  return { batch, form }
}

test('CSV parsing produces ten rows and the template contract validates', () => {
  const parsed = parseCsvRows(CSV)
  assert.ok(parsed.ok)
  assert.equal(parsed.rows.length, 10)
  assert.equal(parsed.rows[0].rowId, 'r01')
  assert.deepEqual(parsed.rows[3].values, { productName: '收纳盒D', quantity: '-1' })
  assert.ok(validateBatchTemplate(template).ok)
  assert.equal(validateBatchTemplate({ format: 'other' }).ok, false)
  assert.equal(parseCsvRows('productName\n"a,1",2').errors.length, 1)
  assert.equal(parseCsvRows('').ok, false)
})

test('precheck, preview and confirm gate the batch before any execution', () => {
  const { batch } = makeBatch()
  const precheck = batch.precheck()
  assert.equal(precheck.ok, true)
  assert.equal(precheck.totalRows, 10)
  assert.ok(precheck.message.includes('预检通过'))

  const preview = batch.preview(2)
  assert.equal(preview.rows.length, 2)
  assert.ok(preview.rows[0].steps[0].includes('productName'))

  assert.equal(batch.runNext().error, 'not_confirmed')
  assert.ok(batch.confirmBatch(staff).ok)
  assert.equal(batch.confirmBatch(staff).error, 'already_confirmed')
})

test('ten-row replay: one invalid row fails per-row, external unknown row stops for review', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  const run = batch.runAll()
  assert.ok(run.ok)

  const counts = batch.snapshot().counts
  // r01-03、r05-06 成功；r04 无效；r07 外部提交结果未知 → 停批待核对；r08-10 未执行。
  assert.deepEqual(counts, { success: 5, failed: 1, needs_review: 1, pending: 3, cancelled: 0 })

  const rows = batch.snapshot().rows
  const r04 = rows.find(row => row.rowId === 'r04')
  assert.equal(r04.state, ROW_STATE.FAILED)
  assert.equal(r04.reason.code, 'invalid_value')
  const r07 = rows.find(row => row.rowId === 'r07')
  assert.equal(r07.state, ROW_STATE.NEEDS_REVIEW)
  assert.equal(r07.reason.code, 'external_result_unknown')
  // 成功、失败、待核对分别可查。
  const byState = state => rows.filter(row => row.state === state).map(row => row.rowId)
  assert.deepEqual(byState(ROW_STATE.SUCCESS), ['r01', 'r02', 'r03', 'r05', 'r06'])
  assert.deepEqual(byState(ROW_STATE.PENDING), ['r08', 'r09', 'r10'])

  // 待核对行阻塞批次，不自动重发。
  assert.equal(batch.runNext().error, 'awaiting_review')
})

test('review confirmed: the remaining rows continue and finish the batch', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  batch.runAll()

  const resolved = batch.resolveReview(staff, 'r07', { decision: 'confirmed' })
  assert.ok(resolved.ok)
  assert.equal(resolved.state, ROW_STATE.SUCCESS)

  const rest = batch.runAll()
  assert.ok(rest.ok)
  assert.deepEqual(batch.snapshot().counts, { success: 9, failed: 1, needs_review: 0, pending: 0, cancelled: 0 })
})

test('review rejected: the unknown row becomes a recorded failure and the batch continues', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  batch.runAll()
  const resolved = batch.resolveReview(staff, 'r07', { decision: 'rejected' })
  assert.equal(resolved.state, ROW_STATE.FAILED)
  batch.runAll()
  assert.deepEqual(batch.snapshot().counts, { success: 8, failed: 2, needs_review: 0, pending: 0, cancelled: 0 })
})

test('duplicate review resolution returns the first decision without flipping state', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  batch.runAll()
  assert.ok(batch.resolveReview(staff, 'r07', { decision: 'confirmed' }).ok)
  const second = batch.resolveReview(staff, 'r07', { decision: 'rejected' })
  assert.equal(second.duplicate, true)
  assert.equal(second.decision, 'confirmed')
  assert.equal(batch.snapshot().rows.find(row => row.rowId === 'r07').state, ROW_STATE.SUCCESS)
})

test('successful rows are never resubmitted after rerun', () => {
  const { batch, form } = makeBatch()
  batch.confirmBatch(staff)
  batch.runAll()
  batch.resolveReview(staff, 'r07', { decision: 'confirmed' })
  batch.runAll()
  // 9 行成功提交各一次（r04 在填写校验就失败，从未提交）。
  assert.equal(form.submittedCount, 9)

  const rerun = batch.runAll()
  assert.ok(rerun.ok)
  assert.equal(rerun.executed.length, 0)
  assert.equal(form.submittedCount, 9)
})

test('mid-batch pause and resume keeps completed rows and never re-executes them', () => {
  const { batch, form } = makeBatch()
  batch.confirmBatch(staff)
  assert.equal(batch.runNext().rowId, 'r01')
  assert.equal(batch.runNext().rowId, 'r02')
  assert.equal(batch.runNext().rowId, 'r03')

  assert.ok(batch.pause(staff).ok)
  assert.equal(batch.runNext().error, 'paused')
  assert.ok(batch.resume(staff).ok)

  const run = batch.runAll()
  assert.ok(run.ok)
  const rows = batch.snapshot().rows
  assert.equal(rows.filter(row => row.state === ROW_STATE.SUCCESS).length, 5)
  assert.equal(batch.runNext().error, 'awaiting_review')
  // 已执行的三行没有被重复执行。
  assert.equal(rows.find(row => row.rowId === 'r01').attempts, 1)
  assert.equal(rows.find(row => row.rowId === 'r02').attempts, 1)
  assert.equal(rows.find(row => row.rowId === 'r03').attempts, 1)

  batch.resolveReview(staff, 'r07', { decision: 'confirmed' })
  batch.runAll()
  assert.equal(form.submittedCount, 9)
})

test('cancel leaves finished rows intact and stops the rest', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  batch.runNext()
  batch.runNext()
  const cancelled = batch.cancelBatch(staff, { reason: 'shift_end' })
  assert.ok(cancelled.ok)
  assert.deepEqual(batch.snapshot().counts, { success: 2, failed: 0, needs_review: 0, pending: 0, cancelled: 8 })
  assert.equal(batch.runNext().error, 'cancelled')
  assert.equal(batch.updateRowValues('r05', { quantity: '1' }).error, 'cancelled_row')
})

test('failed rows can be corrected and retried with fresh authorization', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  batch.runNext() // r01
  batch.runNext() // r02
  batch.runNext() // r03
  batch.runNext() // r04 失败
  assert.equal(batch.snapshot().rows.find(row => row.rowId === 'r04').state, ROW_STATE.FAILED)

  assert.equal(batch.updateRowValues('r01', { quantity: '5' }).error, 'already_success')
  assert.equal(batch.retryRow('r01').error, 'not_retryable')
  // 重试前需重新核对授权与参数；未携带重授权标志直接拒绝。
  assert.equal(batch.updateRowValues('r04', { quantity: '9' }).ok, true)
  assert.equal(batch.retryRow('r04').error, 'reauthorization_required')
  assert.ok(batch.retryRow('r04', { reconfirmed: true, actor: staff }).ok)
  const result = batch.runNext()
  assert.equal(result.rowId, 'r04')
  assert.equal(result.state, ROW_STATE.SUCCESS)
  assert.equal(batch.snapshot().rows.find(row => row.rowId === 'r04').attempts, 2)
})

test('failure after a committed submission turns the row into review, never a blind retry', () => {
  const midTemplate = {
    ...template,
    name: '先提交后补录',
    steps: [
      { stepId: 's1', kind: 'field', controlKey: 'stock-order.product', fieldType: 'text', slot: 'productName', value: null, preconditions: [] },
      { stepId: 's2', kind: 'action', actionId: 'submit_form', preconditions: [] },
      { stepId: 's3', kind: 'field', controlKey: 'stock-order.quantity', fieldType: 'number', slot: 'quantity', value: null, preconditions: [] },
    ],
  }
  const parsed = parseCsvRows('productName,quantity\n正常商品A,-1\n')
  const batch = createBatchReplay({ template: midTemplate, rows: parsed.rows, form: makeForm() })
  batch.confirmBatch(staff)

  const result = batch.runNext()
  assert.equal(result.state, ROW_STATE.NEEDS_REVIEW)
  assert.equal(result.reason.code, 'submitted_then_failed')
  const row = batch.snapshot().rows.find(item => item.rowId === 'r01')
  assert.equal(row.committedSubmissions, 1)
  assert.equal(row.stepLedger.filter(item => item.status === 'submitted').length, 1)

  // 已提交的行禁止直接重试；只能走人工核对。
  assert.equal(batch.retryRow('r01', { reconfirmed: true }).error, 'review_required')
  assert.equal(batch.runNext().error, 'awaiting_review')

  const resolved = batch.resolveReview(staff, 'r01', { decision: 'confirmed' })
  assert.equal(resolved.state, ROW_STATE.SUCCESS)
})

test('retry resumes from the step ledger instead of re-running committed steps', () => {
  const parsed = parseCsvRows('productName,quantity\n收纳盒D,-1\n')
  const batch = createBatchReplay({ template, rows: parsed.rows, form: makeForm() })
  batch.confirmBatch(staff)
  const first = batch.runNext()
  assert.equal(first.state, ROW_STATE.FAILED) // s2 填 -1 被拒；提交动作未到达
  const row = batch.snapshot().rows.find(item => item.rowId === 'r01')
  assert.deepEqual(row.stepLedger.map(item => [item.stepId, item.status]), [['s1', 'ok'], ['s2', 'failed']])
  assert.equal(row.committedSubmissions, 0)

  assert.ok(batch.updateRowValues('r01', { quantity: '7' }).ok)
  assert.ok(batch.retryRow('r01', { reconfirmed: true }).ok)
  const second = batch.runNext()
  assert.equal(second.state, ROW_STATE.SUCCESS)
  // 账本里 s1 仍只有一条 ok 记录：断点续跑没有重复执行已成功步骤。
  const ledger = batch.snapshot().rows.find(item => item.rowId === 'r01').stepLedger
  assert.equal(ledger.filter(item => item.stepId === 's1').length, 1)
  assert.deepEqual(ledger.map(item => [item.stepId, item.status]),
    [['s1', 'ok'], ['s2', 'ok'], ['s3', 'submitted']])
})

test('export and restore rebuild the exact batch state across restarts', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  batch.runNext() // r01 success
  batch.runNext() // r02 success
  batch.runNext() // r03 success
  batch.runNext() // r04 failed
  const exported = batch.exportState()
  assert.equal(exported.rows.find(row => row.rowId === 'r01').state, ROW_STATE.SUCCESS)
  assert.equal(exported.rows.find(row => row.rowId === 'r04').state, ROW_STATE.FAILED)

  // 新引擎实例 + 新表单（模拟服务重启）：状态原样恢复，不把任何行重置为待执行。
  const restored = createBatchReplay({
    template, rows: exported.rows.map(row => ({ rowId: row.rowId, values: row.values })),
    form: makeForm(), savedState: exported,
  })
  const rows = restored.snapshot().rows
  assert.equal(rows.find(row => row.rowId === 'r01').state, ROW_STATE.SUCCESS)
  assert.equal(rows.find(row => row.rowId === 'r04').state, ROW_STATE.FAILED)
  assert.equal(rows.find(row => row.rowId === 'r05').state, ROW_STATE.PENDING)
  assert.equal(rows.find(row => row.rowId === 'r01').stepLedger.length, 3)

  // 恢复后批次回到"未确认"：重启后重新核对授权才继续执行（更安全）。
  assert.equal(restored.runNext().error, 'not_confirmed')
  assert.ok(restored.confirmBatch(staff).ok)
  // 恢复后继续执行：成功行不重跑，从 r05 继续，r07 外部未知停批。
  const run = restored.runAll()
  assert.ok(run.ok)
  assert.equal(run.executed.map(item => item.rowId).join(','), 'r05,r06,r07') // r07 外部未知停批
  assert.equal(restored.snapshot().rows.find(row => row.rowId === 'r01').attempts, 1)

  // 保存时处于 running 的行恢复为待核对（结果未知），不冒充成功。
  const running = {
    ...exported,
    rows: exported.rows.map(row => ({ ...row, state: row.rowId === 'r05' ? ROW_STATE.RUNNING : row.state })),
    cursor: exported.cursor,
  }
  const restoredRunning = createBatchReplay({
    template, rows: exported.rows.map(row => ({ rowId: row.rowId, values: row.values })),
    form: makeForm(), savedState: running,
  })
  const runningRows = restoredRunning.snapshot().rows
  assert.equal(runningRows.find(row => row.rowId === 'r05').state, ROW_STATE.NEEDS_REVIEW)
  assert.equal(runningRows.find(row => row.rowId === 'r05').reason.code, 'interrupted_restart')
  assert.equal(runningRows.find(row => row.rowId === 'r01').state, ROW_STATE.SUCCESS)
})

test('rows missing required slots fail per-row and surface in precheck', () => {
  const parsed = parseCsvRows(CSV)
  const rows = [{ rowId: 'x1', values: { productName: '缺数量' } }, ...parsed.rows]
  const batch = createBatchReplay({ template, rows, form: makeForm() })
  const precheck = batch.precheck()
  assert.equal(precheck.ok, false)
  assert.deepEqual(precheck.rowProblems, [{ rowId: 'x1', missingSlots: ['quantity'] }])

  batch.confirmBatch(staff)
  const result = batch.runNext()
  assert.equal(result.rowId, 'x1')
  assert.equal(result.state, ROW_STATE.FAILED)
  assert.equal(result.reason.code, 'missing_slot')
})

test('form version incompatibility blocks confirmation and execution', () => {
  const form = createSyntheticBatchForm({
    formVersion: 6,
    fields: [{ controlKey: 'stock-order.product', kind: 'text' }, { controlKey: 'stock-order.quantity', kind: 'number' }],
  })
  const parsed = parseCsvRows(CSV)
  const batch = createBatchReplay({ template, rows: parsed.rows, form })
  const precheck = batch.precheck()
  assert.equal(precheck.versionCompatible, false)
  assert.equal(batch.confirmBatch(staff).error, 'version_incompatible')
  assert.equal(batch.runNext().error, 'not_confirmed')
  assert.equal(batch.snapshot().counts.pending, 10)
})

function memoryStorage() {
  const values = new Map()
  return {
    getItem: key => values.has(key) ? values.get(key) : null,
    setItem: (key, value) => values.set(key, String(value)),
  }
}

test('storage restores committed steps and never resubmits after a later failure', () => {
  const midTemplate = {
    ...template,
    steps: [
      { stepId: 's1', kind: 'field', controlKey: 'stock-order.product', fieldType: 'text', slot: 'productName', value: null, preconditions: [] },
      { stepId: 's2', kind: 'action', actionId: 'submit_form', preconditions: [] },
      { stepId: 's3', kind: 'field', controlKey: 'stock-order.quantity', fieldType: 'number', slot: 'quantity', value: null, preconditions: [] },
    ],
  }
  const parsed = parseCsvRows('productName,quantity\n正常商品A,-1\n')
  const storage = memoryStorage()
  const firstForm = makeForm()
  const batch = createBatchReplay({
    template: midTemplate, rows: parsed.rows, form: firstForm,
    storage, storageKey: 'batch-state',
  })
  batch.confirmBatch(staff)
  assert.equal(batch.runNext().reason.code, 'submitted_then_failed')
  assert.equal(firstForm.submittedCount, 1)

  // A fresh engine, as after a restart, must load the persisted row and the
  // committed action. It must not reset the row to pending or submit again.
  const restoredForm = makeForm()
  const restored = createBatchReplay({
    template: midTemplate, rows: parsed.rows, form: restoredForm,
    storage, storageKey: 'batch-state',
  })
  assert.equal(restored.snapshot().rows[0].state, ROW_STATE.NEEDS_REVIEW)
  assert.equal(restored.snapshot().rows[0].committedSubmissions, 1)
  assert.equal(restored.runNext().error, 'not_confirmed')
  assert.ok(restored.confirmBatch(staff).ok)
  assert.equal(restored.runNext().error, 'awaiting_review')
  assert.equal(restoredForm.submittedCount, 0)
  assert.equal(restored.retryRow('r01', { reconfirmed: true }).error, 'review_required')
})

test('successful rows stay successful across a storage-backed new engine', () => {
  const parsed = parseCsvRows(CSV)
  const storage = memoryStorage()
  const firstForm = makeForm()
  const session = createBatchReplay({
    template, rows: parsed.rows, form: firstForm,
    storage, storageKey: 'success-state',
  })
  session.confirmBatch(staff)
  session.runNext()
  assert.equal(session.snapshot().rows[0].state, ROW_STATE.SUCCESS)

  const restoredForm = makeForm()
  const restored = createBatchReplay({
    template, rows: parsed.rows, form: restoredForm,
    storage, storageKey: 'success-state',
  })
  assert.equal(restored.snapshot().rows[0].state, ROW_STATE.SUCCESS)
  assert.ok(restored.confirmBatch(staff).ok)
  const next = restored.runNext()
  assert.equal(next.rowId, 'r02')
  assert.equal(restoredForm.submittedCount, 1)
  assert.equal(firstForm.submittedCount, 1)
})

test('submission intent survives a crash before the receipt is persisted', () => {
  const storage = memoryStorage()
  const rows = parseCsvRows('productName,quantity\n商品A,2').rows
  const form = makeForm()
  let crashedState
  const execute = form.execute.bind(form)
  form.execute = action => {
    const receipt = execute(action)
    crashedState = storage.getItem('crash')
    throw new Error('process stopped after external submit')
  }
  const batch = createBatchReplay({ template, rows, form, storage, storageKey: 'crash' })
  batch.confirmBatch(staff)
  assert.equal(batch.runNext().state, ROW_STATE.NEEDS_REVIEW)
  assert.equal(form.submittedCount, 1)
  storage.setItem('crash', crashedState)
  const nextForm = makeForm()
  const restored = createBatchReplay({ template, rows, form: nextForm, storage, storageKey: 'crash' })
  assert.equal(restored.snapshot().rows[0].state, ROW_STATE.NEEDS_REVIEW)
  restored.confirmBatch(staff)
  assert.equal(restored.runNext().error, 'awaiting_review')
  assert.equal(restored.retryRow('r01', { reconfirmed: true }).error, 'not_retryable')
  assert.equal(nextForm.submittedCount, 0)
  restored.resolveReview(staff, 'r01', { decision: 'confirmed' })
  const reviewed = createBatchReplay({ template, rows, form: makeForm(), storageKey: 'crash', storage: memoryStorage(), savedState: restored.exportState() })
  assert.equal(reviewed.snapshot().rows[0].state, ROW_STATE.SUCCESS)
})

test('failed intent persistence stops before any external submission', () => {
  const storage = memoryStorage()
  const rows = parseCsvRows('productName,quantity\n商品A,2').rows
  const form = makeForm()
  const batch = createBatchReplay({ template, rows, form, storage, storageKey: 'blocked' })
  assert.ok(batch.confirmBatch(staff).ok)
  storage.setItem = () => { throw new Error('disk full') }
  assert.equal(batch.runNext().error, 'persistence_failed')
  assert.equal(form.submittedCount, 0)
  assert.equal(batch.runNext().error, 'persistence_failed')
})

test('failed receipt persistence is reported and restored intent cannot resubmit', () => {
  const storage = memoryStorage()
  const rows = parseCsvRows('productName,quantity\n商品A,2').rows
  const form = makeForm()
  const execute = form.execute.bind(form)
  form.execute = action => {
    const result = execute(action)
    storage.setItem = () => { throw new Error('disk full') }
    return result
  }
  const batch = createBatchReplay({ template, rows, form, storage, storageKey: 'receipt' })
  batch.confirmBatch(staff)
  assert.equal(batch.runNext().error, 'persistence_failed')
  assert.equal(form.submittedCount, 1)
  assert.equal(batch.runNext().error, 'persistence_failed')
  const restored = createBatchReplay({ template, rows, form: makeForm(), storage, storageKey: 'receipt' })
  assert.equal(restored.snapshot().rows[0].state, ROW_STATE.NEEDS_REVIEW)
})

test('a stale instance stops before submitting a previously committed row', () => {
  const storage = memoryStorage()
  const rows = parseCsvRows('productName,quantity\n商品A,2').rows
  const staleForm = makeForm()
  const stale = createBatchReplay({ template, rows, form: staleForm, storage, storageKey: 'shared' })
  const firstForm = makeForm()
  const first = createBatchReplay({ template, rows, form: firstForm, storage, storageKey: 'shared' })
  assert.ok(stale.confirmBatch(staff).ok)
  const reopened = createBatchReplay({ template, rows, form: firstForm, storage, storageKey: 'shared' })
  assert.ok(reopened.confirmBatch(staff).ok)
  assert.equal(reopened.runNext().state, ROW_STATE.SUCCESS)
  assert.equal(stale.runNext().error, 'persistence_failed')
  assert.equal(firstForm.submittedCount, 1)
  assert.equal(staleForm.submittedCount, 0)
  assert.equal(first.confirmBatch(staff).error, 'persistence_failed')
})

test('retry refills edited fields even when another row changed the form', () => {
  const rows = parseCsvRows('productName,quantity\n旧值,-1\n第二行,3').rows
  const form = makeForm()
  const batch = createBatchReplay({ template, rows, form })
  assert.ok(batch.confirmBatch(staff).ok)
  assert.equal(batch.runNext().state, ROW_STATE.FAILED)
  assert.equal(batch.runNext().state, ROW_STATE.SUCCESS)
  assert.ok(batch.updateRowValues('r01', { productName: '更正值', quantity: '2' }).ok)
  assert.ok(batch.retryRow('r01', { reconfirmed: true }).ok)
  assert.equal(batch.runNext().state, ROW_STATE.SUCCESS)
  assert.equal(form.controls['stock-order.product'].value, '更正值')
})

test('restore rejects changed batch, template, form version and row identity before execution', () => {
  const rows = parseCsvRows(CSV).rows
  const batch = createBatchReplay({ template, rows, form: makeForm(), batchId: 'batch-A' })
  batch.confirmBatch(staff)
  batch.runNext()
  const savedState = batch.exportState()
  const variants = [
    { batchId: 'batch-B' },
    { template: { ...template, templateVersion: 2 } },
    { form: { ...makeForm(), formVersion: 6 } },
    { rows: rows.slice().reverse() },
    { rows: rows.map((row, i) => i ? row : { ...row, values: { ...row.values, quantity: '99' } }) },
    { rows: rows.slice(1) },
  ]
  for (const variant of variants) {
    assert.throws(() => createBatchReplay({ template, rows, form: makeForm(), batchId: 'batch-A', savedState, ...variant }), /恢复存档/)
  }
})

test('invalid or unreadable durable archives never fall back to a fresh batch', () => {
  const rows = parseCsvRows(CSV).rows
  for (const raw of ['{broken', '{}', JSON.stringify({ schema: 'other', state: {} })]) {
    const storage = { getItem: () => raw, setItem: () => assert.fail('must not overwrite archive') }
    assert.throws(() => createBatchReplay({ template, rows, form: makeForm(), storage, storageKey: 'saved' }), /无法读取有效批次存档/)
  }
  assert.throws(() => createBatchReplay({ template, rows, form: makeForm(), storage: { getItem() { throw new Error('denied') } }, storageKey: 'saved' }), /无法读取有效批次存档/)
})

test('duplicate rows and malformed ledgers cannot silently replace execution records', () => {
  const rows = parseCsvRows(CSV).rows
  assert.throws(() => createBatchReplay({ template, rows: [rows[0], rows[0]], form: makeForm() }), /身份/)
  const batch = createBatchReplay({ template, rows, form: makeForm() })
  const savedState = batch.exportState()
  for (const mutate of [
    saved => { delete saved.binding },
    saved => { saved.rows[0].state = 'bogus' },
    saved => { saved.rows[0].stepLedger = [{ stepId: 'unknown', status: 'submitted' }] },
    saved => { saved.rows[0].committedSubmissions = 1 },
    saved => { saved.cursor = 999 },
  ]) {
    const broken = structuredClone(savedState)
    mutate(broken)
    assert.throws(() => createBatchReplay({ template, rows, form: makeForm(), savedState: broken }), /恢复存档/)
  }
})

test('manual review stays idempotent after export and restore', () => {
  const rows = parseCsvRows('productName,quantity\n断供商品X,3').rows
  const batch = createBatchReplay({ template, rows, form: makeForm() })
  batch.confirmBatch(staff)
  batch.runNext()
  batch.resolveReview(staff, 'r01', { decision: 'confirmed' })
  const restored = createBatchReplay({ template, rows, form: makeForm(), savedState: batch.exportState() })
  const result = restored.resolveReview(staff, 'r01', { decision: 'rejected' })
  assert.equal(result.duplicate, true)
  assert.equal(result.decision, 'confirmed')
  assert.equal(restored.snapshot().rows[0].state, ROW_STATE.SUCCESS)
})
