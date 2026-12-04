// Browser regression for TASK-021 (Issue #29): the workbench exposes the same
// read-only actions as the model catalog and invokes them through the shared
// dispatch endpoint. Verifies UI result == API result, rejected arguments keep
// an honest error, and mutating/host-only actions never appear as buttons.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const { launchOptions } = require('./browser-artifacts.cjs')

const base = new URL(process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5174')
base.searchParams.set('view', 'chat')
const check = (name) => console.log('PASS', name)

;(async () => {
  const browser = await chromium.launch(launchOptions())
  let page = null
  try {
    page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
    page.setDefaultTimeout(15000)
    await page.goto(base.href, { waitUntil: 'networkidle' })
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))

    // 打开工作区 → 动作页签；目录来自 /workspace/actions，与模型同一开关
    await page.getByRole('button', { name: /工作区/ }).first().click()
    await page.waitForSelector('#dock-tab-workspace')
    await page.locator('.ws-tabs button', { hasText: '动作' }).click()
    await page.waitForSelector('[data-testid=action-btn-calculate]')
    check('read-only action catalog is listed from the shared directory')

    // 变更类与宿主专属动作不得出现在按钮目录
    for (const absent of ['write_file', 'edit_file', 'delete_file', 'exec_terminal', 'web_fetch', 'search_memory']) {
      assert.equal(await page.locator(`[data-testid="action-btn-${absent}"]`).count(), 0,
        `${absent} 不应出现在只读动作按钮中`)
    }
    check('mutating/host-only actions are not exposed as buttons')

    // calculate：UI 结果必须与同一 /workspace/actions 入口的 API 结果一致
    await page.getByTestId('action-btn-calculate').click()
    await page.getByTestId('action-arg-expression').fill('6*7')
    await page.getByTestId('action-run').click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=action-result]')?.textContent || '').includes('42'))
    const uiResult = (await page.getByTestId('action-result').textContent()).trim()
    const apiResult = await page.evaluate(async () => {
      const response = await fetch('/api/workspace/actions/calculate', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ arguments: { expression: '6*7' } }),
      })
      return response.json()
    })
    assert.ok(apiResult.result.includes('42'))
    assert.equal(uiResult, apiResult.result, 'UI 与 API 结果必须等价（同一 dispatch）')
    check('calculate: UI and API return the same result through one dispatch')

    // list_directory：无参数动作可用，并能看到 fixture 里的文件
    await page.getByTestId('action-btn-list_directory').click()
    await page.getByTestId('action-run').click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=action-result]')?.textContent || '').includes('guide.docx'))
    check('list_directory runs with optional arguments and returns workspace entries')

    // 参数错误：缺必填 path 时如实报错，不伪造结果
    await page.getByTestId('action-btn-read_file').click()
    await page.getByTestId('action-run').click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=action-result]')?.textContent || '') === ''
      && (document.querySelector('[role=alert]')?.textContent || '').trim() !== '')
    check('invalid arguments surface an honest error without a fake result')
  } finally {
    if (page) await page.close().catch(() => {})
    await browser.close().catch(() => {})
  }
})().catch((error) => {
  console.error(error)
  process.exit(1)
})
