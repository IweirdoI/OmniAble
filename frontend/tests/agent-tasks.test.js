import assert from 'node:assert/strict'
import test from 'node:test'
import { createTaskBoard, STEP_LABELS, TASK_STATUS_LABELS, MODE_LABELS } from '../src/agent-tasks.js'

const state = () => ({ status: 'idle', items: [], total: 0, error: null, updatedAt: null, detail: null })

const task = (id, status = 'ready', counts = { pending: 3 }) => ({
  id, user_id: 'alice', kind: 'life_schedule', goal: '目标' + id, mode: 'step',
  status, draft: {}, scope: [],
  steps: [{ step_id: 's1', name: '步骤', action: 'local:noop', args: {},
    status: 'pending', external: true, confirmed_at: null, confirmed_scope: null,
    run_record_id: null, result: null, error_code: null }],
  step_counts: counts,
})

test('load populates the list and normalizes steps/counts', async () => {
  const s = state()
  const paths = []
  const board = createTaskBoard(s, async (path) => {
    paths.push(path)
    return { total: 1, offset: 0, limit: 50, items: [task('a')] }
  }, () => '10:00')
  assert.equal(await board.load('alice'), true)
  assert.equal(paths[0], '/agent/tasks/alice?offset=0&limit=50')
  assert.equal(s.status, 'ready')
  assert.equal(s.items[0].stepCounts.pending, 3)
  assert.equal(s.items[0].steps[0].external, true)
  assert.equal(s.updatedAt, '10:00')
})

test('failed initial load reports error instead of faking an empty list', async () => {
  const s = state()
  const board = createTaskBoard(s, async () => { throw new Error('offline') })
  assert.equal(await board.load('alice'), false)
  assert.equal(s.status, 'error')
  assert.equal(s.error, 'offline')
  assert.deepEqual(s.items, [])
})

test('an older list response is discarded once a newer load started', async () => {
  const s = state()
  let release
  const gate = new Promise((resolve) => { release = resolve })
  let call = 0
  const board = createTaskBoard(s, async () => {
    call += 1
    if (call === 1) {
      await gate
      return { total: 1, offset: 0, limit: 50, items: [task('old')] }
    }
    return { total: 0, offset: 0, limit: 50, items: [] }
  })
  const first = board.load('alice')
  const second = board.load('alice')
  release()
  assert.equal(await first, false, '过期响应不得写入状态')
  assert.equal(await second, true)
  assert.deepEqual(s.items, [])
})

test('open stores the detail and a superseded open resolves null', async () => {
  const s = state()
  let release
  const gate = new Promise((resolve) => { release = resolve })
  let call = 0
  const board = createTaskBoard(s, async (path) => {
    call += 1
    if (call === 1) {
      await gate
      return { task: task('old') }
    }
    return { task: task('new') }
  })
  const first = board.open('alice', 'old')
  const second = board.open('alice', 'new')
  release()
  assert.equal(await first, null, '被取代的详情不得回填面板')
  const detail = await second
  assert.equal(detail.task.id, 'new')
  assert.equal(board.currentDetail().goal, '目标new')
})

test('task actions refresh the stored detail; superseded actions return null', async () => {
  const s = state()
  const board = createTaskBoard(s, async (path, options = {}) => {
    if (path.endsWith('/run')) {
      assert.equal(options.method, 'POST')
      return { step: { step_id: 's1', status: 'done' } }
    }
    return { task: task('a', 'completed') }
  }, () => '11:00')
  await board.open('alice', 'a')
  await board.runStep('alice', 'a', 's1')
  assert.equal(board.currentDetail().status, 'completed')
  assert.equal(board.currentDetail().steps[0].status, 'done', '步骤响应应合并进详情')
  assert.equal(s.detail.updatedAt, '11:00', '详情时间戳随步骤操作刷新')
})

test('reset clears state and invalidates in-flight loads', async () => {
  const s = state()
  let release
  const gate = new Promise((resolve) => { release = resolve })
  const board = createTaskBoard(s, async () => {
    await gate
    return { total: 1, offset: 0, limit: 50, items: [task('a')] }
  })
  const pending = board.load('alice')
  board.reset()
  release()
  assert.equal(await pending, false)
  assert.deepEqual(s.items, [])
  assert.equal(s.status, 'idle')
})

test('updateDraft posts the user-scoped draft payload', async () => {
  let captured = null
  const board = createTaskBoard(state(), async (path, options) => {
    captured = { path, body: JSON.parse(options.body) }
    return { task: task('a') }
  })
  await board.updateDraft('alice', 'a', { note: '补充说明' })
  assert.ok(captured.path.endsWith('/tasks/alice/a/draft'))
  assert.deepEqual(captured.body, { user_id: 'alice', draft: { note: '补充说明' } })
})

test('create posts an explicit delegation scope and recover is user-scoped', async () => {
  const calls = []
  const board = createTaskBoard(state(), async (path, options) => {
    calls.push({ path, body: options.body ? JSON.parse(options.body) : null })
    return path.endsWith('/recover') ? { recovered: [] } : { task: task('a') }
  })
  await board.create('alice', {
    kind: 'life_schedule', goal: '整理日程', mode: 'delegate', payload: {},
    scope: ['生成日程草稿', '外发前单独确认'],
  })
  await board.recover('alice')
  assert.deepEqual(calls[0].body.scope, ['生成日程草稿', '外发前单独确认'])
  assert.equal(calls[0].body.mode, 'delegate')
  assert.ok(calls[1].path.endsWith('/tasks/alice/recover'))
  assert.equal(calls[1].body, null)
})

test('labels cover every task/step/mode value', () => {
  for (const key of ['ready', 'running', 'waiting_user', 'suspended', 'completed', 'failed']) {
    assert.ok(TASK_STATUS_LABELS[key], '缺少任务状态文案：' + key)
  }
  for (const key of ['pending', 'running', 'done', 'failed', 'unknown', 'skipped', 'blocked']) {
    assert.ok(STEP_LABELS[key], '缺少步骤状态文案：' + key)
  }
  for (const key of ['assist', 'step', 'delegate']) {
    assert.ok(MODE_LABELS[key], '缺少协助程度文案：' + key)
  }
})
