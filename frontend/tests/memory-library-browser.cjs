// TASK-014 浏览器回归：已保存记忆浏览（只读分页/筛选/详情/跨用户隔离）。
// 走真实 fixture 后端：先用 /api/ingest 写入合成记忆，再验证记忆库面板。
// 专用用户 + 时间戳保证可重入。
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const { launchOptions, captureFailure } = require('./browser-artifacts.cjs')

const base = new URL(process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5174')
base.searchParams.set('view', 'chat')
const RUN = Date.now().toString(36)
const USER = `lib_e2e_${RUN}`
const OTHER = `lib_other_${RUN}`
const check = (name) => console.log('PASS', name)

const waitConnected = (page) => page.waitForFunction(() =>
  document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))
const switchUser = async (page, next) => {
  await page.getByTestId('user-input').fill(next)
  await page.getByTestId('user-switch').click()
  await page.waitForFunction(
    (u) => document.querySelector('[data-testid=active-user]')?.textContent.includes(u), next)
}
const openLibrary = async (page) => {
  await page.locator('#dock-tab-memory').click()
  await page.getByTestId('tab-library').click()
}
// 合法来源写入 + consolidate 长期化（记忆库读取 milvus 权威库）
const ingestConversation = (page, userId, content) =>
  page.evaluate(async ([u, c]) => {
    const response = await fetch('/api/ingest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: u, source: 'conversation',
        payload: { content: c, role: 'user', confidence: 0.8 } }),
    })
    return response.status
  }, [userId, content])
const ingestConfig = (page, userId, key, value) =>
  page.evaluate(async ([u, k, v]) => {
    const response = await fetch('/api/ingest', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: u, source: 'manual_config',
        payload: { key: k, value: v, scope: 'global', confidence: 0.9 } }),
    })
    return response.status
  }, [userId, key, value])
const consolidate = (page, userId) =>
  page.evaluate(async (u) => {
    const response = await fetch(`/api/consolidate/${u}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    })
    return response.status
  }, userId)

;(async () => {
  const browser = await chromium.launch(launchOptions())
  let page = null
  try {
    page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
    page.setDefaultTimeout(15000)
    await page.goto(base.href, { waitUntil: 'networkidle' })
    await waitConnected(page)
    await switchUser(page, USER)

    // 0) 空库：记忆库显示空态（不伪造条目）
    await openLibrary(page)
    await page.waitForFunction(() =>
      /还没有已保存的记忆|没有匹配的记忆/.test(document.querySelector('#memory-content')?.textContent),
    undefined, { timeout: 10000 })
    const emptyText = await page.locator('#memory-content').innerText()
    assert.match(emptyText, /还没有已保存的记忆|没有匹配的记忆/)
    check('empty library reports an honest empty state')

    // 1) 写入两条合成记忆（不同来源/场景）→ 记忆库出现条目
    assert.equal(await ingestConversation(page, USER, '记忆库回归条目甲：先给结论再给步骤。'), 200)
    assert.equal(await ingestConfig(page, USER, 'probe_style', '记忆库回归条目乙：注意跨页不重复。'), 200)
    assert.equal(await consolidate(page, USER), 200)
    // 通过筛选 UI 触发重新加载（无需刷新页面）
    await page.getByTestId('library-type').selectOption('knowledge')
    await page.getByTestId('library-type').selectOption('')
    await page.waitForFunction(() =>
      document.querySelectorAll('[data-testid=library-card]').length >= 2,
    undefined, { timeout: 20000 })
    assert.match(await page.locator('#memory-content').innerText(),
      /记忆库回归条目甲|记忆库回归条目乙/)
    check('ingested memories appear in the library list')

    // 2) 筛选：来源过滤收窄结果（不匹配时显示"没有匹配"）
    await page.getByTestId('library-source').selectOption('chat')
    await page.waitForFunction(() => {
      const cards = [...document.querySelectorAll('[data-testid=library-card]')]
      return cards.length >= 1 && cards.every((c) => c.textContent.includes('chat'))
    }, undefined, { timeout: 15000 })
    check('source filter narrows the list')

    // 3) 详情：打开条目详情并返回列表
    await page.locator('[data-testid=library-card] button:has-text("详情")').first().click()
    await page.waitForSelector('[data-testid=library-detail]')
    assert.match(await page.getByTestId('library-detail').innerText(), /记忆库回归条目/)
    await page.getByTestId('library-detail').getByRole('button', { name: '返回列表' }).click()
    await page.waitForSelector('[data-testid=library-card]')
    check('detail view opens and returns to the list')

    // 4) 跨用户隔离：另一用户看不到上面的条目
    await switchUser(page, OTHER)
    await openLibrary(page)
    await page.waitForFunction(() => {
      const panel = document.querySelector('#memory-content')
      return panel && /还没有已保存的记忆|没有匹配的记忆/.test(panel.textContent)
    }, undefined, { timeout: 15000 })
    assert.ok(!(await page.locator('#memory-content').innerText()).includes('记忆库回归条目'),
      '其他用户不得看到本用户记忆')
    check('memory library is isolated across users')

    // 5) 切回原用户：记忆库内容恢复（reset 后重新加载）
    await switchUser(page, USER)
    await openLibrary(page)
    await page.waitForFunction(() =>
      document.querySelectorAll('[data-testid=library-card]').length >= 1,
    undefined, { timeout: 20000 })
    check('switching back reloads the original user library')

    const firstCard = page.getByTestId('library-card').first()
    const deletedId = await firstCard.locator('small').innerText()
    await firstCard.getByRole('button', { name: '详情' }).click()
    await page.getByTestId('library-detail').getByRole('button', { name: '准备遗忘' }).click()
    const responsePromise = page.waitForResponse((response) =>
      new URL(response.url()).pathname === '/api/forget' && response.request().method() === 'POST')
    await page.getByTestId('forget-submit').click()
    const response = await responsePromise
    assert.equal(response.status(), 200)
    assert.ok((await response.json()).deleted_ids.includes(deletedId))
    await page.getByTestId('tab-library').click()
    await page.waitForFunction(() =>
      /还没有已保存的记忆|没有匹配的记忆/.test(document.querySelector('#memory-content')?.textContent) ||
      document.querySelectorAll('[data-testid=library-card]').length > 0)
    assert.equal(await page.getByTestId('library-detail').count(), 0)
    assert.doesNotMatch(await page.locator('#memory-content').innerText(), new RegExp(deletedId))
    check('forgetting from the library invalidates both the open detail and saved results')

    console.log('All memory library browser checks passed.')
  } catch (error) {
    await captureFailure(page, 'memory-library', error)
    process.exitCode = 1
  } finally {
    await browser.close()
    if (process.exitCode) process.exit(process.exitCode)
  }
})()
