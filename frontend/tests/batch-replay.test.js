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

test('failed rows can be corrected and retried without touching successful rows', () => {
  const { batch } = makeBatch()
  batch.confirmBatch(staff)
  batch.runNext() // r01
  batch.runNext() // r02
  batch.runNext() // r03
  batch.runNext() // r04 失败
  assert.equal(batch.snapshot().rows.find(row => row.rowId === 'r04').state, ROW_STATE.FAILED)

  assert.equal(batch.updateRowValues('r01', { quantity: '5' }).error, 'already_success')
  assert.equal(batch.retryRow('r01').error, 'not_retryable')

  assert.ok(batch.updateRowValues('r04', { quantity: '9' }).ok)
  assert.ok(batch.retryRow('r04').ok)
  const result = batch.runNext()
  assert.equal(result.rowId, 'r04')
  assert.equal(result.state, ROW_STATE.SUCCESS)
  assert.equal(batch.snapshot().rows.find(row => row.rowId === 'r04').attempts, 2)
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
