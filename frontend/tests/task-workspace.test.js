import test from 'node:test'
import assert from 'node:assert/strict'
import { createTaskWorkspace } from '../src/task-workspace.js'

const memory = () => {
  const data = new Map()
  return { getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key) }
}
const task = { id: 't1', goal: '合成任务', status: 'ready', steps: [] }
const response = path => path.includes('?') ? { items: [task], total: 1 } : { task }

test('opening and refreshing tasks only reads existing state, never recovers or runs', async () => {
  const calls = [], state = {}
  const client = createTaskWorkspace(state, async (path, options) => { calls.push([path, options]); return response(path) }, memory())
  client.setUser('u /1')
  await client.refresh()
  await client.open('t1')
  assert.equal(state.task.id, 't1')
  assert.ok(calls.every(([path, options]) => path.startsWith('/agent/tasks/u%20%2F1') && !options))
})

test('lost POST receipt persists a marker and never automatically retries across reload', async () => {
  const storage = memory(), state = {}, calls = []
  const request = async (path, options) => {
    calls.push([path, options?.method || 'GET'])
    if (options) throw new Error('connection lost after acceptance')
    return response(path)
  }
  const client = createTaskWorkspace(state, request, storage)
  client.setUser('u1')
  assert.equal(await client.mutate('create', { user_id: 'u1' }), false)
  assert.ok(state.uncertain)
  assert.equal(await client.mutate('create', {}), false)
  const restoredState = {}, restored = createTaskWorkspace(restoredState, request, storage)
  restored.setUser('u1')
  await restored.refresh()
  assert.ok(restoredState.uncertain)
  assert.equal(calls.filter(([, method]) => method === 'POST').length, 1)
  assert.ok(restored.acknowledge())
  assert.equal(restoredState.uncertain, null)
  assert.equal(calls.filter(([, method]) => method === 'POST').length, 1)
})

test('unavailable storage blocks mutations before sending a request', async () => {
  let calls = 0
  const state = {}, storage = { getItem: () => null, setItem() { throw new Error('quota exceeded') } }
  const client = createTaskWorkspace(state, async () => { calls++; return { task } }, storage)
  client.setUser('u1')
  assert.equal(await client.mutate('create', {}), false)
  assert.equal(calls, 0)
  assert.match(state.error, /已停止/)
})

test('a lost receipt can only be acknowledged after reading the affected task', async () => {
  const storage = memory(), state = {}
  storage.setItem('omniable.task-request.v1:u1', JSON.stringify({ action: 'run', taskId: 't1' }))
  let affectedStatus = 'running'
  const client = createTaskWorkspace(state, async path => {
    if (path.includes('?')) return { items: [task], total: 1 }
    if (path.endsWith('/t1')) return { task: { ...task, status: affectedStatus } }
    return { task: { ...task, id: 't2' } }
  }, storage)
  client.setUser('u1')
  await client.open('t2')
  assert.equal(client.acknowledge(), false)
  await client.open('t1')
  assert.equal(client.acknowledge(), false)
  affectedStatus = 'waiting_user'
  await client.open('t1')
  assert.equal(client.acknowledge(), true)
})

test('late list responses cannot cross user boundaries', async () => {
  const state = {}
  let release
  const client = createTaskWorkspace(state, () => new Promise(resolve => { release = resolve }), memory())
  client.setUser('u1')
  const pending = client.refresh()
  client.setUser('u2')
  release({ items: [task], total: 1 })
  await pending
  assert.equal(state.user, 'u2')
  assert.deepEqual(state.items, [])
  assert.equal(state.busy, false)
})

test('successful mutation needs a fresh read before clearing its pending marker', async () => {
  const calls = [], storage = memory(), state = {}
  const client = createTaskWorkspace(state, async (path, options) => {
    calls.push([path, options?.method || 'GET'])
    if (options) assert.ok(storage.getItem('omniable.task-request.v1:u1'))
    return response(path)
  }, storage)
  client.setUser('u1')
  assert.equal(await client.mutate('create', { user_id: 'u1' }), true)
  assert.deepEqual(calls.map(([, method]) => method), ['POST', 'GET', 'GET'])
  assert.equal(state.task.id, 't1')
  assert.equal(state.uncertain, null)
})

test('confirmed response followed by failed refresh stays blocked and is not resent', async () => {
  const storage = memory(), state = {}
  let posts = 0
  const client = createTaskWorkspace(state, async (path, options) => {
    if (options) { posts++; return { task } }
    throw new Error('offline')
  }, storage)
  client.setUser('u1')
  assert.equal(await client.mutate('create', {}), false)
  assert.equal(state.uncertain.taskId, 't1')
  assert.equal(client.acknowledge(), false)
  assert.equal(await client.mutate('create', {}), false)
  assert.equal(posts, 1)
})

test('switching user during a mutation preserves old user intent without publishing its result', async () => {
  const storage = memory(), state = {}
  let release
  const client = createTaskWorkspace(state, () => new Promise(resolve => { release = resolve }), storage)
  client.setUser('u1')
  const pending = client.mutate('create', { user_id: 'u1' })
  client.setUser('u2')
  release({ task })
  await pending
  assert.equal(state.task, null)
  assert.equal(state.uncertain, null)
  assert.ok(storage.getItem('omniable.task-request.v1:u1'))
})

test('a busy task does not send duplicate decisions', async () => {
  const state = {}, storage = memory()
  let resolvePost, count = 0
  const client = createTaskWorkspace(state, async (path, options) => {
    if (options) { count++; return new Promise(resolve => { resolvePost = resolve }) }
    return response(path)
  }, storage)
  client.setUser('u1')
  await client.open('t1')
  const pending = client.mutate('suspend')
  assert.equal(await client.mutate('suspend'), false)
  resolvePost({ task })
  await pending
  assert.equal(count, 1)
})

for (const fail of [false, true]) test(`pause during execution preserves run receipt and interruption uncertainty (${fail})`, async () => {
  const state = {}, calls = []
  let finishRun
  const client = createTaskWorkspace(state, async (path, options) => {
    calls.push(path)
    if (path.endsWith('/run')) return new Promise(resolve => { finishRun = resolve })
    if (path.endsWith('/suspend')) {
      if (fail) throw new Error('lost pause receipt')
      return { task: { ...task, status: 'suspended' } }
    }
    return response(path)
  }, memory())
  client.setUser('u1')
  await client.open('t1')
  const running = client.mutate('run', null, 'collect')
  assert.equal(state.executing, true)
  assert.equal(await client.interrupt('suspend'), !fail)
  assert.equal(state.uncertain.action, 'run')
  finishRun({ step: {} })
  assert.equal(await running, !fail)
  assert.equal(!!state.uncertain, fail)
  assert.equal(calls.filter(path => path.endsWith('/run')).length, 1)
  assert.equal(state.executing, false)
})
