// TASK-050: real isolated task API, synthetic sources, no external submission.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const path = require('node:path')
const { captureFailure, launchOptions, artifactDir } = require('./browser-artifacts.cjs')
const base = process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5174'

;(async () => {
  const browser = await chromium.launch(launchOptions())
  let page
  try {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } })
    page = await context.newPage()
    page.setDefaultTimeout(15000)
    const errors = [], posts = [], creates = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('request', request => {
      if (request.method() !== 'POST' || !request.url().includes('/agent/tasks')) return
      posts.push(request.url())
      // 创建请求计数只认 POST /agent/tasks（恢复检查 recover 等子路径不算重发）
      if (/\/agent\/tasks$/.test(new URL(request.url()).pathname)) creates.push(request.url())
    })
    await page.goto(`${base}/?view=chat`)
    await page.waitForFunction(() => document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))
    await page.getByRole('button', { name: '打开菜单', exact: true }).click()
    await page.getByTestId('mobile-open-tasks').click()
    await page.waitForFunction(() => document.activeElement?.id === 'task-home-title')
    const workspace = page.getByTestId('task-workspace')
    const run = id => workspace.getByTestId(`task-step-${id}`).getByRole('button', { name: '执行这一步', exact: true }).click()
    const ready = () => page.waitForFunction(() => !document.querySelector('[data-testid=task-create]').disabled)
    await ready()
    await workspace.getByRole('button', { name: '填入虚构样例' }).click()
    await page.getByTestId('task-file').setInputFiles({ name: 'fictional-notice.txt', mimeType: 'text/plain', buffer: Buffer.from('周三 14:30 图书馆读书活动。') })
    await page.getByTestId('task-create').click()
    await page.getByTestId('task-detail').waitFor()
    await ready()
    assert.equal(await page.locator('#task-detail-title').evaluate(el => el === document.activeElement), true)
    await workspace.getByText('回看来源资料与版本', { exact: true }).click()
    assert.match(await page.getByTestId('task-detail').innerText(), /fictional-notice.txt/)
    await run('collect'); await ready()
    await run('organize'); await ready()
    await workspace.getByRole('button', { name: '编辑草稿', exact: true }).click()
    const draft = JSON.parse(await page.getByTestId('task-draft-editor').inputValue())
    draft.schedule = { title: '修改后的虚构日程' }
    await page.getByTestId('task-draft-editor').fill(JSON.stringify(draft))
    await workspace.getByRole('button', { name: '保存草稿', exact: true }).click(); await ready()
    assert.match(await page.getByTestId('task-draft').innerText(), /修改后的虚构日程/)
    await page.locator('#task-detail-title').evaluate(el => el.scrollIntoView({ block: 'start' }))
    await page.screenshot({ path: path.join(artifactDir(), 'task-050-mobile.png') })
    const push = workspace.getByTestId('task-step-push')
    assert.equal(await push.getByRole('button', { name: '执行已确认的本地留痕' }).isDisabled(), true)
    await push.getByRole('button', { name: '核对最终动作内容' }).click()
    await push.getByRole('button', { name: '拒绝本次执行并暂停' }).click(); await ready()
    assert.match(await page.getByTestId('task-detail').innerText(), /已暂停/)
    assert.equal(posts.some(url => url.endsWith('/push/run')), false)
    await workspace.getByRole('button', { name: '恢复到等待状态' }).click(); await ready()
    await push.getByRole('button', { name: '核对最终动作内容' }).click()
    await push.getByRole('button', { name: '确认这份内容' }).click(); await ready()
    await push.getByRole('button', { name: '执行已确认的本地留痕' }).click(); await ready()
    assert.match(await push.innerText(), /已完成/)
    console.log('PASS 390px: attach, source, plan, draft edit, refusal and explicit local submission')

    await page.getByTestId('task-kind').selectOption('work_verify')
    await workspace.getByRole('button', { name: '填入虚构样例' }).click()
    await page.getByTestId('task-create').click(); await ready()
    await run('parse'); await ready()
    await run('verify'); await ready()
    assert.match(await workspace.getByTestId('task-step-verify').innerText(), /已完成/)
    await workspace.getByRole('button', { name: '由我接管', exact: true }).click(); await ready()
    assert.match(await page.getByTestId('task-detail').innerText(), /你已亲自操作/)
    console.log('PASS work verification and human takeover share the real task API')

    const before = creates.length
    await context.setOffline(true)
    await page.waitForFunction(() => document.querySelector('[data-testid=task-create]').disabled)
    assert.match(await workspace.innerText(), /连接不可用/)
    await context.setOffline(false); await ready()
    assert.equal(creates.length, before)
    console.log('PASS offline recovery only reads and never executes or replays')

    // An accepted create whose receipt is lost must survive reload as unresolved.
    await page.route('**/api/agent/tasks', async route => {
      if (route.request().method() !== 'POST') return route.continue()
      await route.fetch()
      await route.abort('failed')
    })
    await page.getByTestId('task-create').click()
    await workspace.getByRole('heading', { name: '有请求尚未确认' }).waitFor()
    await workspace.getByRole('alert').filter({ hasText: '请求未确认' }).waitFor()
    await page.unroute('**/api/agent/tasks')
    const afterLost = creates.length
    await page.reload()
    // Task surface is not persisted: explicitly reopen without resubmission.
    await page.getByRole('button', { name: '打开菜单', exact: true }).click()
    await page.getByTestId('mobile-open-tasks').click()
    await workspace.getByRole('heading', { name: '有请求尚未确认' }).waitFor()
    const acknowledge = workspace.getByRole('button', { name: '我已核对结果，解除本机等待' })
    await acknowledge.waitFor()
    await page.waitForFunction(() => [...document.querySelectorAll('button')].some(el => el.textContent.includes('我已核对结果') && !el.disabled))
    assert.equal(creates.length, afterLost)
    await acknowledge.click(); await ready()
    console.log('PASS lost accepted receipt stays blocked across reload, no duplicate POST')

    for (const width of [390, 320, 768, 1440]) {
      await page.setViewportSize({ width, height: 844 })
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `${width}px overflow`)
      assert.equal(await page.locator('.topbar').evaluate(el => {
        const children = [...el.children].filter(child => child.getBoundingClientRect().width && !['fixed', 'absolute'].includes(getComputedStyle(child).position))
        return children.every((child, i) => i === 0 || child.getBoundingClientRect().left >= children[i - 1].getBoundingClientRect().right)
      }), true, `${width}px header overlap`)
    }
    await page.setViewportSize({ width: 390, height: 440 })
    await page.getByTestId('task-goal').focus()
    await page.keyboard.press('Tab')
    assert.equal(await page.getByTestId('task-file').evaluate(el => el === document.activeElement), true)
    await page.keyboard.press('Tab')
    assert.equal(await page.getByTestId('task-source').evaluate(el => el === document.activeElement), true)
    await page.getByTestId('task-create').focus()
    assert.equal(await page.getByTestId('task-create').evaluate(el => { const r = el.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight }), true)
    assert.deepEqual(errors, [])
    console.log('PASS 320/390/768/1440px overflow, keyboard order and reduced viewport reachability')
  } catch (error) {
    await captureFailure(page, 'tasks-browser', error)
    throw error
  } finally { await browser.close() }
})().catch(error => { console.error(error); process.exitCode = 1 })
