import { readFileSync } from 'node:fs'
import assert from 'node:assert/strict'
import test from 'node:test'
import { createNativeBatch, prepareNativePlan } from '../src/native-order-batch.js'

const template = JSON.parse(readFileSync(new URL('./native-order-template.json', import.meta.url)))
const plan = prepareNativePlan(template, 'productName,quantity\n"虚构收纳盒,蓝色",2\nFictional cup,3\nFictional plate,4')
const verified = { status: 'verified', receiptId: '1'.repeat(32) }

test('native batch accepts slot-mapped CSV and rejects malformed CSV and mismatched template', () => {
  assert.equal(plan.rows[0].values.productName, '虚构收纳盒,蓝色')
  assert.throws(() => prepareNativePlan(template, 'productName,quantity\n"unclosed,2'), /引号/)
  assert.throws(() => prepareNativePlan(template, 'productName,quantity\nbox,0'), /正整数/)
  assert.throws(() => prepareNativePlan({ ...template, formVersionAtRecord: 2 }, 'productName,quantity\nbox,2'), /模板/)
})

test('durable archive keeps receipt, unlatches authorization on restart and never replays uncertain or successful rows', () => {
  const store = new Map(), calls = []
  const storage = { getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value) }
  const batch = () => createNativeBatch({ plan, storage, storageKey: 'archive', runRow(_template, row) {
    calls.push(row.productName)
    assert.match(store.get('archive'), /submitting/)
    if (row.productName === 'Fictional cup') return { status: 'needs_review' }
    return verified
  } })
  const first = batch()
  assert.equal(first.runNext().error, 'not_confirmed')
  assert.equal(first.confirmBatch().ok, true)
  assert.equal(first.runNext().state, 'success')
  assert.equal(first.snapshot().rows[0].stepLedger.at(-1).detail, verified.receiptId)
  assert.equal(first.runNext().state, 'needs_review')
  const resumed = batch()
  assert.equal(resumed.runNext().error, 'not_confirmed')
  assert.equal(resumed.confirmBatch().ok, true)
  assert.equal(resumed.runNext().error, 'awaiting_review')
  assert.equal(resumed.resolveReview({ name: 'test' }, 'r02', { decision: 'rejected' }).ok, true)
  assert.equal(resumed.runNext().state, 'success')
  assert.deepEqual(calls, ['虚构收纳盒,蓝色', 'Fictional cup', 'Fictional plate'])
  assert.equal(resumed.snapshot().rows[0].stepLedger.at(-1).detail, verified.receiptId)
})

test('only explicit before-submit failure is failed; malformed receipts are unknown', () => {
  const before = createNativeBatch({ plan, runRow: () => ({ status: 'not_submitted' }) })
  before.confirmBatch()
  assert.equal(before.runNext().state, 'failed')
  const ambiguous = createNativeBatch({ plan, runRow: () => ({ status: 'verified', receiptId: 'invalid' }) })
  ambiguous.confirmBatch()
  assert.equal(ambiguous.runNext().state, 'needs_review')
})
