import assert from 'node:assert/strict'
import test from 'node:test'
import { createMemoryBrowser, MEMORY_TYPES, MEMORY_SOURCES } from '../src/memory-browse.js'

const state = () => ({ status: 'idle', items: [], total: 0, offset: 0, error: null,
  updatedAt: null, detail: null })

const item = (id, extra = {}) => ({
  memory_id: id, content: '正文 ' + id, memory_type: 'tool_call',
  source: 'manual', scene_id: null, is_latest: true, version: 1,
  created_at: '2026-12-01T10:00:00', ...extra,
})

test('load maps items and builds filter query without empty params', async () => {
  const s = state()
  const paths = []
  const browser = createMemoryBrowser(s, async (path) => {
    paths.push(path)
    return { total: 2, offset: 0, limit: 20, returned: 2,
             items: [item('a'), item('b', { memory_type: 'preference' })] }
  }, () => '10:00')
  assert.equal(await browser.load('alice', { memory_type: 'knowledge', source: '',
                                             scene_id: '', include_superseded: false },
                                  { offset: 0, limit: 20 }), true)
  assert.ok(paths[0].startsWith('/memories/alice?offset=0&limit=20'))
  assert.ok(paths[0].includes('memory_type=knowledge'))
  assert.ok(!paths[0].includes('source='), '空筛选不得发送')
  assert.equal(s.status, 'ready')
  assert.equal(s.items[0].id, 'a')
  assert.equal(s.items[1].type, 'preference')
  assert.equal(s.total, 2)
  assert.equal(s.updatedAt, '10:00')
})

test('load more appends pages (no duplicates semantics preserved by server)', async () => {
  const s = state()
  const browser = createMemoryBrowser(s, async (path) => {
    const offset = Number(new URLSearchParams(path.split('?')[1]).get('offset'))
    return offset === 0
      ? { total: 2, offset: 0, limit: 1, returned: 1, items: [item('a')] }
      : { total: 2, offset: 1, limit: 1, returned: 1, items: [item('b')] }
  })
  await browser.load('alice', {}, { offset: 0, limit: 1 })
  await browser.loadMore('alice', {})
  assert.deepEqual(s.items.map((entry) => entry.id), ['a', 'b'])
})

test('failed initial load reports error without faking an empty library', async () => {
  const s = state()
  const browser = createMemoryBrowser(s, async () => { throw new Error('offline') })
  assert.equal(await browser.load('alice', {}), false)
  assert.equal(s.status, 'error')
  assert.equal(s.error, 'offline')
  assert.deepEqual(s.items, [])
})

test('400 browse-limit message is preserved for the user', async () => {
  const s = state()
  const browser = createMemoryBrowser(s, async () => {
    throw new Error('匹配记录数 600 超出浏览上限 500，请细化筛选条件')
  })
  await browser.load('alice', {})
  assert.match(s.error, /超出浏览上限/)
})

test('stale response is discarded after a newer load', async () => {
  const s = state()
  let release
  const gate = new Promise((resolve) => { release = resolve })
  let call = 0
  const browser = createMemoryBrowser(s, async () => {
    call += 1
    if (call === 1) {
      await gate
      return { total: 1, offset: 0, limit: 20, returned: 1, items: [item('old')] }
    }
    return { total: 0, offset: 0, limit: 20, returned: 0, items: [] }
  })
  const first = browser.load('alice', {})
  const second = browser.load('alice', {})
  release()
  assert.equal(await first, false)
  assert.equal(await second, true)
  assert.deepEqual(s.items, [])
})

test('detail opens, maps fields, and a superseded open resolves null', async () => {
  const s = state()
  let release
  const gate = new Promise((resolve) => { release = resolve })
  let call = 0
  const browser = createMemoryBrowser(s, async (path) => {
    call += 1
    if (call === 1) {
      await gate
      return { memory: item('old') }
    }
    return { memory: item('new', { memory_type: 'document_chunk' }) }
  })
  const first = browser.openDetail('alice', 'old')
  const second = browser.openDetail('alice', 'new')
  release()
  assert.equal(await first, null, '被取代的详情不得回填')
  const detail = await second
  assert.equal(detail.id, 'new')
  assert.equal(s.detail.type, 'document_chunk')
  browser.closeDetail()
  assert.equal(s.detail, null)
})

test('detail failure propagates and reset clears state', async () => {
  const s = state()
  const browser = createMemoryBrowser(s, async () => { throw new Error('404') })
  await assert.rejects(() => browser.openDetail('alice', 'missing'), /404/)
  s.items = [item('a')]
  browser.reset()
  assert.deepEqual(s.items, [])
  assert.equal(s.status, 'idle')
  assert.equal(s.detail, null)
})

test('option catalogs expose the documented type and source values', () => {
  const typeValues = MEMORY_TYPES.map(([value]) => value)
  assert.deepEqual(typeValues, ['', 'preference', 'knowledge', 'tool_call',
                                'document_chunk', 'project_context', 'feedback'])
  const sourceValues = MEMORY_SOURCES.map(([value]) => value)
  assert.ok(sourceValues.includes('chat') && sourceValues.includes('manual'))
})