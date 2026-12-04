import assert from 'node:assert/strict'
import test from 'node:test'
import { ACTION_FORMS, createActionTools } from '../src/action-tools.js'

const state = () => ({ status: 'idle', enabled: false, items: [], error: null, result: null, running: false })

test('load reads the shared read-only catalog and enabled flag', async () => {
  const s = state()
  const paths = []
  const tools = createActionTools(s, async (path) => {
    paths.push(path)
    return { enabled: true, actions: [{ name: 'calculate', mutates: false, arguments_version: 1, result_version: 1 }] }
  })
  assert.equal(await tools.load(), true)
  assert.deepEqual(paths, ['/actions'])
  assert.equal(s.enabled, true)
  assert.equal(s.status, 'ready')
  assert.equal(s.items[0].name, 'calculate')
})

test('load failure reports the error instead of an empty catalog', async () => {
  const s = state()
  const tools = createActionTools(s, async () => { throw new Error('offline') })
  assert.equal(await tools.load(), false)
  assert.equal(s.status, 'error')
  assert.equal(s.error, 'offline')
})

test('run posts arguments to the shared dispatch endpoint and stores the result', async () => {
  const s = state()
  const calls = []
  const tools = createActionTools(s, async (path, options) => {
    calls.push({ path, options })
    return { ok: true, action: 'calculate', result: '42' }
  })
  assert.equal(await tools.run('calculate', { expression: '6*7' }), true)
  assert.equal(calls[0].path, '/actions/calculate')
  assert.deepEqual(JSON.parse(calls[0].options.body), { arguments: { expression: '6*7' } })
  assert.equal(s.result.name, 'calculate')
  assert.equal(s.result.content, '42')
  assert.equal(s.running, false)
})

test('run error is surfaced and does not fake a result', async () => {
  const s = state()
  const tools = createActionTools(s, async () => { throw new Error('invalid_arguments') })
  assert.equal(await tools.run('calculate', {}), false)
  assert.equal(s.error, 'invalid_arguments')
  assert.equal(s.result, null)
})

test('a stale result from an older run is discarded', async () => {
  const s = state()
  const resolvers = []
  const tools = createActionTools(s, () => new Promise(resolve => resolvers.push(resolve)))
  const first = tools.run('calculate', { expression: '1' })
  const second = tools.run('calculate', { expression: '2' })
  // 后一次先返回：前一次的迟到结果不得覆盖
  resolvers[1]({ result: 'newer' })
  await second
  resolvers[0]({ result: 'older' })
  await first
  assert.equal(s.result.content, 'newer')
})

test('reset clears catalog, result and in-flight versions', async () => {
  const s = state()
  const tools = createActionTools(s, async () => ({ enabled: true, actions: [] }))
  await tools.load()
  tools.reset()
  assert.equal(s.status, 'idle')
  assert.equal(s.items.length, 0)
  assert.equal(s.result, null)
})

test('forms describe the built-in read-only actions', () => {
  assert.deepEqual(ACTION_FORMS.get_current_datetime, [])
  assert.equal(ACTION_FORMS.calculate[0].key, 'expression')
  assert.ok(ACTION_FORMS.search_content.some(f => f.key === 'pattern' && f.required))
})
