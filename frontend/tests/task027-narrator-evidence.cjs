// TASK-027 讲述人（Narrator）实走证据采集：键盘全链路逐步截图 +
// 每步"讲述人当前会读到的内容"（焦点元素可访问名/角色/aria-live 文本）。
// 输出：BROWSER_ARTIFACT_DIR/task027-narrator-evidence.json + 逐步 PNG。
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const fs = require('node:fs')
const path = require('node:path')
const { launchOptions } = require('./browser-artifacts.cjs')

const base = new URL(process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5174')
base.searchParams.set('view', 'chat')
const outDir = process.env.BROWSER_ARTIFACT_DIR ||
  path.resolve(__dirname, '..', 'test-results', 'task027-narrator')

const readActive = (page) => page.evaluate(() => {
  const el = document.activeElement
  if (!el) return null
  const name = el.getAttribute('aria-label') ||
    (el.labels && el.labels[0]?.textContent?.trim()) ||
    el.textContent?.trim().slice(0, 80) ||
    el.getAttribute('placeholder') || ''
  return {
    tag: el.tagName.toLowerCase(),
    role: el.getAttribute('role') || el.tagName.toLowerCase(),
    name,
    id: el.id || el.dataset.testid || '',
  }
})

const readAnnouncement = (page) => page.evaluate(() =>
  document.querySelector('p.sr-only[aria-live="polite"]')?.textContent || '')

const steps = []
async function capture(page, label, note) {
  const n = String(steps.length + 1).padStart(2, '0')
  await page.screenshot({ path: path.join(outDir, `${n}-${label}.png`) })
  steps.push({
    step: n,
    label,
    note,
    active: await readActive(page),
    announcement: await readAnnouncement(page),
  })
}

;(async () => {
  fs.mkdirSync(outDir, { recursive: true })
  const browser = await chromium.launch(launchOptions())
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
  page.setDefaultTimeout(15000)
  // 确认卡补丁：跨导航持续，仅拦截 message 含触发确认的流
  await page.addInitScript(() => {
    const frame = (event) => `data: ${JSON.stringify(event)}

`
    const orig = window.fetch
    window.fetch = async (input, init) => {
      const url = typeof input === 'string' ? input : input.url
      let message = ''
      try { message = JSON.parse(init?.body || '{}').message } catch { message = '' }
      if (url.endsWith('/api/agent/chat/stream') && String(message).includes('触发确认')) {
        const stream = new ReadableStream({
          start(c) {
            c.enqueue(new TextEncoder().encode(frame({
              type: 'confirmation_request', confirm_id: 'c1', run_id: 'r1', seq: 1,
              tool_call_id: 't1', action: 'write_file', path: 'C:/demo/a.txt',
              target_exists: false, summary: '写入演示文件', decision_token: 'tok',
            })))
          },
        })
        return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
      }
      return orig(input, init)
    }
  })
  try {
    await page.goto(base.href, { waitUntil: 'networkidle' })
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))

    // 1. 初始焦点：对话标题（页面加载后的着陆点）
    await page.getByTestId('chat-input').focus()
    await capture(page, 'chat-input-focus', '聚焦聊天输入框（讲述人应读：对话输入，编辑框）')

    // 2. Ctrl+K 打开命令面板：焦点进入搜索框，读屏读出组合框
    await page.keyboard.press('Control+k')
    await page.waitForSelector('[data-testid=command-palette]')
    await capture(page, 'palette-open', '命令面板打开（讲述人应读：搜索命令，组合框，命令列表）')

    // 3. 输入别名过滤：列表收窄为"遗忘"相关命令
    await page.keyboard.type('遗忘')
    await page.waitForFunction(() =>
      document.querySelector('[data-testid="command-opt-panel.forget"]'))
    await capture(page, 'palette-filtered', '键入"遗忘"后过滤（讲述人应读激活项：打开遗忘面板）')

    // 4. 回车执行：焦点转到面板标题
    await page.keyboard.press('Enter')
    await page.waitForFunction(() => !document.querySelector('[data-testid=command-palette]'))
    await page.waitForTimeout(400)
    await capture(page, 'command-executed', '执行命令后焦点落在"遗忘"面板标题（读：遗忘，标题）')

    // 5. Esc 归还原焦点：回到聊天输入框
    await page.getByTestId('chat-input').focus()
    await page.keyboard.press('Control+k')
    await page.waitForSelector('[data-testid=command-palette]')
    await page.keyboard.press('Escape')
    await page.waitForFunction(() => !document.querySelector('[data-testid=command-palette]'))
    await capture(page, 'focus-restored', 'Esc 关闭面板后焦点回到聊天输入框')

    // 6. 扫描导航开启：首个目标高亮并有播报
    await page.getByTestId('scan-toggle').click()
    await page.waitForFunction(() => !!document.querySelector('.scan-active'))
    await capture(page, 'scan-start', '扫描导航开启（播报：空格步进，回车激活，Esc 退出）')

    // 7. 空格步进：高亮移动到下一目标
    const first = await page.evaluate(() =>
      document.querySelector('.scan-active')?.textContent || '')
    await page.keyboard.press(' ')
    await page.waitForFunction((prev) => {
      const el = document.querySelector('.scan-active')
      return el && el.textContent !== prev
    }, first)
    await capture(page, 'scan-step', '空格步进，高亮移动到下一目标')

    // 8. Enter 激活：焦点随激活转移
    await page.keyboard.press('Enter')
    await page.waitForTimeout(400)
    await capture(page, 'scan-activate', '回车激活当前高亮目标，焦点随之转移')

    // 9. Esc 退出扫描：高亮清除、播报退出
    await page.keyboard.press('Escape')
    await page.waitForFunction(() => !document.querySelector('.scan-active'))
    await capture(page, 'scan-exit', 'Esc 退出扫描（播报：已退出扫描导航）')

    // 10. 确认卡 Esc=拒绝：reload 重置前置场景状态，fetch 补丁跨导航持续
    await page.reload({ waitUntil: 'networkidle' })
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))
    await page.route('**/api/agent/confirmations/**', async (route) => {
      await route.fulfill({ status: 200, contentType: 'application/json',
        body: JSON.stringify({ decision: 'deny' }) })
    })
    await page.getByTestId('chat-input').fill('触发确认')
    await page.getByTestId('chat-send').click()
    await page.locator('.confirmation-card').waitFor()
    await page.locator('.confirmation-deny').focus()
    await capture(page, 'confirmation-card', '确认卡出现，焦点在"拒绝（Esc）"按钮（读：需要确认的写入文件 D:/demo/a.txt）')
    await page.keyboard.press('Escape')
    await page.waitForFunction(() =>
      document.querySelector('.confirmation-card')?.textContent.includes('已拒绝'))
    await capture(page, 'confirmation-denied', 'Esc 拒绝后卡片显示"已拒绝"')

    const evidence = {
      generated_at: new Date().toISOString(),
      environment: 'Windows 10 x64 / Edge (headless Playwright)',
      note: '讲述人实际语音播报需人工听验；本证据记录每步焦点元素的可访问名/角色与 aria-live 播报文本（讲述人读取来源）',
      steps,
    }
    fs.writeFileSync(path.join(outDir, 'task027-narrator-evidence.json'),
      JSON.stringify(evidence, null, 2), 'utf8')
    console.log('evidence steps:', steps.length)
    console.log('saved to:', outDir)
    process.exitCode = 0
  } catch (error) {
    console.error(error)
    await page.screenshot({ path: path.join(outDir, 'failure.png') }).catch(() => {})
    process.exitCode = 1
  } finally {
    await browser.close()
  }
})()