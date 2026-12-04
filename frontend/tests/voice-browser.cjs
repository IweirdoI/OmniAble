// TASK-028 浏览器回归：语音面板的文字通路、命令/听写分流、语速和停止按钮。
// 真实麦克风与 Windows SAPI 在目标机单独验收；CI 只验证无麦克风时文字仍可用。
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const { launchOptions, captureFailure } = require('./browser-artifacts.cjs')

const base = new URL(process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5174')
const RUN = Date.now().toString(36)
const USER = `voice_e2e_${RUN}`
const check = (name) => console.log('PASS', name)

const waitConnected = (page) => page.waitForFunction(() =>
  document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))

;(async () => {
  const browser = await chromium.launch(launchOptions())
  let page = null
  try {
    page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
    page.setDefaultTimeout(15000)
    await page.goto(base.href + '?view=chat', { waitUntil: 'networkidle' })
    await waitConnected(page)
    await page.getByTestId('user-input').fill(USER)
    await page.getByTestId('user-switch').click()
    await page.waitForFunction(u => document.querySelector('[data-testid=active-user]')?.textContent.includes(u), USER)

    // 1) Open the voice panel; text fallback must work when no mic/SAPI is available.
    await page.getByTestId('voice-open').click()
    await page.waitForSelector('[data-testid=voice-panel]')
    assert.ok(await page.getByTestId('voice-text-fallback').isVisible())
    assert.ok(await page.getByTestId('voice-stop-execution').isVisible())
    check('voice panel opens with keyboard/text fallback and stop controls')

    // 2) Command path: "打开任务" goes through the registered UI action.
    await page.getByTestId('voice-text-fallback').fill('打开任务')
    await page.getByTestId('voice-text-submit').click()
    await page.waitForFunction(() => !document.querySelector('[data-testid=voice-panel]'))
    await page.waitForFunction(() => document.querySelector('[data-testid=task-workspace]'))
    check('registered command opens the task surface')

    // 3) Dictation path: text goes to the editable chat composer, not to a write.
    await page.getByTestId('voice-open').click()
    await page.waitForSelector('[data-testid=voice-panel]')
    await page.getByTestId('voice-text-fallback').fill('客户要蓝色收纳盒两件')
    await page.getByTestId('voice-text-submit').click()
    await page.waitForFunction(() => !document.querySelector('[data-testid=voice-panel]'))
    const draft = await page.getByTestId('chat-input').inputValue()
    assert.match(draft, /蓝色收纳盒/, '听写应进入可编辑输入框')
    check('dictation stays in the editable text path')

    // 4) Rate and metrics are visible; stop execution has an explicit status.
    await page.getByTestId('voice-open').click()
    await page.waitForSelector('[data-testid=voice-panel]')
    await page.getByTestId('voice-rate').fill('1.2')
    await page.getByTestId('voice-rate').dispatchEvent('change')
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=voice-rate]')?.value === '1.2')
    await page.getByTestId('voice-stop-execution').click()
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=voice-notice]')?.textContent.length > 0)
    assert.match(await page.getByTestId('voice-subtitle').innerText(), /字幕/)
    check('rate control and explicit stop execution remain available')
    await page.getByTestId('voice-close').click()

    // 5) Mobile viewport: the panel remains usable and keyboard dismissable.
    await page.setViewportSize({ width: 375, height: 720 })
    await page.locator('.mobile-menu-button').click()
    await page.getByTestId('mobile-open-voice').click()
    await page.waitForSelector('[data-testid=voice-panel]')
    assert.ok(await page.getByTestId('voice-text-fallback').isVisible())
    await page.getByTestId('voice-close').click()
    await page.setViewportSize({ width: 1440, height: 900 })
    check('mobile viewport keeps voice panel usable')

    console.log('All voice browser checks passed.')
  } catch (error) {
    await captureFailure(page, 'voice', error)
    process.exitCode = 1
  } finally {
    await browser.close()
    if (process.exitCode) process.exit(process.exitCode)
  }
})()