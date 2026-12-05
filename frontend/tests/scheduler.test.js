import assert from 'node:assert/strict'
import test from 'node:test'
import { createScheduler, scheduleSummary, OUTCOME_LABELS } from '../src/scheduler.js'

const state = () => ({
  status: 'idle', tasks: [], selectedId: '', history: [], historyStatus: 'idle',
  historyError: null, preview: null, previewStatus: 'idle', previewError: null,
  authorizations: [], error: null, notice: '', busy: false,
})

const task = (id, action = 'calculate', extra = {}) => ({
  id, user_id: 'alice', action, schedule_kind: 'interval',
  schedule: { every_seconds: 60 }, enabled: true, action_version: null, ...extra,
})

const fire = (outcome = 'executed') => ({
  task_id: 't1', fire_key: 't1@2026-12-04T10:00:00+08:00',
  fired_at: '2026-12-04T10:00:01+08:00', outcome, detail: null, run_id: 'run-1',
})

test('load reads tasks and authorizations with the active user', async () => {
  const s = state()
  const paths = []
  const scheduler = createScheduler(s, async (path) => {
    paths.push(path)
    if (path.includes('/authorizations/')) {
      return { authorizations: [{ action: 'calculate', granted: true, source: 'default' }] }
    }
    return { tasks: [task('t1')] }
  }, () => 'alice')
  assert.equal(await scheduler.load(), true)
  assert.deepEqual(paths, [
    '/agent/scheduler/tasks/alice',
    '/agent/scheduler/authorizations/alice',
  ])
  assert.equal(s.status, 'ready')
  assert.equal(s.tasks[0].id, 't1')
  assert.equal(s.authorizations[0].action, 'calculate')
})

test('failed load reports an error instead of faking an empty list', async () => {
  const s = state()
  const scheduler = createScheduler(s, async () => { throw new Error('offline') }, () => 'alice')
  assert.equal(await scheduler.load(), false)
  assert.equal(s.status, 'error')
  assert.equal(s.error, 'offline')
  assert.deepEqual(s.tasks, [])
})

test('load without a user does not call the API', async () => {
  const s = state()
  let calls = 0
  const scheduler = createScheduler(s, async () => { calls += 1 }, () => '')
  assert.equal(await scheduler.load(), false)
  assert.equal(calls, 0)
  assert.match(s.error, /用户 ID/)
})

test('select loads the history and preview; an older history response is discarded', async () => {
  const s = state()
  let release
  const gate = new Promise(resolve => { release = resolve })
  let historyCalls = 0
  const scheduler = createScheduler(s, async (path) => {
    if (path.endsWith('/preview')) return { task_id: 't2', next_fire_at: '2026-12-04T11:00:00+08:00' }
    historyCalls += 1
    if (historyCalls === 1) {
      await gate
      return { history: [fire('executed')] }
    }
    return { history: [fire('waiting_confirmation')] }
  }, () => 'alice')
  const first = scheduler.select('t1')
  const second = scheduler.select('t2')
  release()
  assert.equal(await first, false, '过期历史不得写入状态')
  assert.equal(await second, true)
  assert.equal(s.selectedId, 't2')
  assert.equal(s.history[0].outcome, 'waiting_confirmation')
  assert.equal(s.preview.next_fire_at, '2026-12-04T11:00:00+08:00')
  assert.equal(s.previewStatus, 'ready')
})

test('confirm obtains the host token then posts the decision', async () => {
  const s = state()
  s.selectedId = 't1'
  const calls = []
  const scheduler = createScheduler(s, async (path, options = {}) => {
    calls.push([path, options.method || 'GET', options.body])
    if (path.includes('/confirmation-token?')) {
      return { fire_key: 't1@2026-12-04T10:00:00+08:00', decision_token: 'tok-1' }
    }
    if (path.endsWith('/confirm')) {
      return { outcome: 'executed', run_id: 'run-9', detail: null }
    }
    if (path.includes('/authorizations/')) return { authorizations: [] }
    if (path.endsWith('/history')) return { history: [fire('executed')] }
    return { tasks: [task('t1')] }
  }, () => 'alice')
  assert.equal(await scheduler.confirm('t1@2026-12-04T10:00:00+08:00'), true)
  assert.deepEqual(calls.slice(0, 2), [
    ['/agent/scheduler/tasks/alice/t1/confirmation-token?fire_key='
      + encodeURIComponent('t1@2026-12-04T10:00:00+08:00'), 'GET', undefined],
    ['/agent/scheduler/tasks/alice/t1/confirm', 'POST',
      JSON.stringify({ fire_key: 't1@2026-12-04T10:00:00+08:00',
        decision_token: 'tok-1' })],
  ])
  assert.equal(s.notice, `已确认：${OUTCOME_LABELS.executed}`)
  assert.equal(s.busy, false)
  assert.equal(s.history[0].outcome, 'executed')
})

test('confirm never posts a decision when the host token is refused', async () => {
  const s = state()
  s.selectedId = 't1'
  const calls = []
  const scheduler = createScheduler(s, async (path) => {
    calls.push(path)
    if (path.includes('/confirmation-token?')) throw new Error('宿主凭据无效')
    throw new Error(`unexpected request: ${path}`)
  }, () => 'alice')
  assert.equal(await scheduler.confirm('t1@2026-12-04T10:00:00+08:00'), false)
  assert.deepEqual(calls, [
    `/agent/scheduler/tasks/alice/t1/confirmation-token?fire_key=${
      encodeURIComponent('t1@2026-12-04T10:00:00+08:00')}`,
  ])
  assert.equal(s.error, '宿主凭据无效')
  assert.equal(s.busy, false)
})

test('revoking authorization pauses tasks and reports the count', async () => {
  const s = state()
  s.selectedId = 't1'
  const calls = []
  const scheduler = createScheduler(s, async (path, options = {}) => {
    calls.push([path, options.method || 'GET', options.body])
    if (path.includes('/authorizations/') && options.method === 'POST') {
      return { action: 'calculate', granted: false, paused_tasks: 2 }
    }
    if (path.includes('/authorizations/')) return { authorizations: [] }
    if (path.endsWith('/history')) return { history: [] }
    return { tasks: [task('t1', 'calculate', { enabled: false })] }
  }, () => 'alice')
  assert.equal(await scheduler.setAuthorization('calculate', false), true)
  assert.deepEqual(calls[0], [
    '/agent/scheduler/authorizations/alice/calculate', 'POST',
    JSON.stringify({ granted: false }),
  ])
  assert.match(s.notice, /撤销授权/)
  assert.match(s.notice, /暂停 2 个任务/)
  assert.equal(s.tasks[0].enabled, false)
})

test('pause uses the task endpoint and a failed mutation keeps the error', async () => {
  const s = state()
  let mode = 'ok'
  const paths = []
  const scheduler = createScheduler(s, async (path) => {
    paths.push(path)
    if (mode === 'fail') throw new Error('task not found')
    if (path.endsWith('/pause')) return { enabled: false }
    if (path.includes('/authorizations/')) return { authorizations: [] }
    return { tasks: [task('t1')] }
  }, () => 'alice')
  assert.equal(await scheduler.setEnabled('t1', false), true)
  assert.equal(paths[0], '/agent/scheduler/tasks/alice/t1/pause')
  assert.equal(s.notice, '任务已暂停')
  mode = 'fail'
  assert.equal(await scheduler.setEnabled('t1', false), false)
  assert.equal(s.error, 'task not found')
})

test('schedule summaries distinguish once, interval and daily', () => {
  assert.equal(scheduleSummary({ schedule_kind: 'once', schedule: { at: '2026-12-04T10:00:00+08:00' } }),
    '2026-12-04T10:00:00+08:00')
  assert.equal(scheduleSummary({ schedule_kind: 'interval', schedule: { every_seconds: 90 } }),
    '每 90 秒')
  assert.equal(scheduleSummary({ schedule_kind: 'daily', schedule: { time: '09:30', tz: 'Asia/Shanghai' } }),
    '09:30 · Asia/Shanghai')
})