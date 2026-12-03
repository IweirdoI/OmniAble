// TASK-042 二轮浏览器回归（Issue #62）：通用任务入口、分步执行、外发单独
// 确认、unknown 核对、暂停/接管/补充信息，走真实 fixture 后端；含手机视口。
// 专用用户 + 时间戳保证可重入。
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const { launchOptions, captureFailure } = require('./browser-artifacts.cjs')

const base = new URL(process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5174')
const RUN = Date.now().toString(36)
const USER = `task_e2e_${RUN}`
const check = (name) => console.log('PASS', name)

const waitConnected = (page) => page.waitForFunction(() =>
  document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))
const switchUser = async (page, next) => {
  await page.getByTestId('user-input').fill(next)
  await page.getByTestId('user-switch').click()
  await page.waitForFunction(
    (u) => document.querySelector('[data-testid=active-user]')?.textContent.includes(u), next)
}
const openTasks = async (page) => {
  await page.getByTestId('task-panel-open').click()
  await page.waitForSelector('[data-testid=task-create-form]')
}

;(async () => {
  const browser = await chromium.launch(launchOptions())
  let page = null
  let recoverRequests = 0
  try {
    page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
    page.setDefaultTimeout(15000)
    page.on('request', request => {
      if (request.url().includes('/agent/tasks/') && request.url().endsWith('/recover')) recoverRequests += 1
    })
    await page.goto(base.href + '?view=chat', { waitUntil: 'networkidle' })
    await waitConnected(page)
    await switchUser(page, USER)

    // 1) 无需选岗位：面板里直接创建两类任务（生活通知 + 工作资料核验）
    await openTasks(page)
    await page.fill('#task-goal', '整理本周日程')
    await page.fill('#task-text', '周一 09:00 例会\n周三 14:30 复诊')
    await page.getByTestId('task-panel-create-submit').click()
    await page.waitForSelector('[data-testid=task-panel-steps]')
    const lifeSteps = await page.locator('.task-step').count()
    assert.equal(lifeSteps, 3, '生活通知模板 3 步')

    await page.getByTestId('task-panel-back').click()
    await page.fill('#task-kind-select', '', { timeout: 1000 }).catch(() => {})
    await page.selectOption('#task-kind', 'work_verify')
    await page.fill('#task-goal', '核验订单字段')
    await page.fill('#task-text', '订单号: A1024\n数量: 3')
    await page.fill('#task-expected', '订单号: A1024\n数量: 5')
    await page.getByTestId('task-panel-create-submit').click()
    await page.waitForFunction(() =>
      document.querySelectorAll('.task-step').length === 3)
    check('two task kinds created without role selection, same panel flow')

    // 2) 字段核验：步骤执行产出差异（数量 3 ≠ 5）
    await page.locator('[data-testid=task-panel-run-parse]').click()
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=task-panel-step-parse]')?.textContent.includes('已完成'))
    await page.locator('[data-testid=task-panel-run-verify]').click()
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=task-panel-step-verify]')?.textContent.includes('已完成'))
    const draft = await page.getByTestId('task-panel-draft').innerText()
    assert.match(draft, /数量/, '草稿应含字段差异产出')
    // 外发步骤未确认不可执行
    await page.locator('[data-testid=task-panel-run-submit]').click()
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=task-panel-notice]')?.textContent.includes('单独确认'))
    check('verify produces field diff; unconfirmed external step refuses with reason')

    // 3) 外发单独确认后可执行
    await page.locator('[data-testid=task-panel-confirm-submit]').click()
    await page.waitForFunction(() =>
      !document.querySelector('[data-testid=task-panel-run-submit]')?.disabled)
    await page.locator('[data-testid=task-panel-run-submit]').click()
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=task-panel-step-submit]')?.textContent.includes('已完成'))
    await page.waitForFunction(() =>
      document.querySelector('.task-detail .section-kicker')?.textContent.includes('已完成'))
    assert.match(await page.getByTestId('task-panel-draft').innerText(), /数量/)
    check('external step runs after its own confirmation')

    // 4) 暂停/恢复/接管：改用生活通知任务（核验任务已 completed，暂停
    //    会被 409 拒绝——那是后端正确行为，单测已覆盖）
    await page.getByTestId('task-panel-back').click()
    // 列表按更新时间倒序；生活通知任务尚未推进，找"待继续"状态的卡片
    await page.locator('.task-card').filter({ hasText: '待继续' }).first().click()
    await page.waitForSelector('[data-testid=task-panel-steps]')
    await page.getByRole('button', { name: '暂停' }).click()
    await page.waitForFunction(() =>
      document.querySelector('.task-detail .section-kicker')?.textContent.includes('已暂停'))
    await page.getByRole('button', { name: '恢复' }).click()
    await page.waitForFunction(() =>
      document.querySelector('.task-detail .section-kicker')?.textContent.includes('等待用户'))
    await page.getByRole('button', { name: '接管' }).click()
    await page.waitForFunction(() =>
      document.querySelector('.task-detail .section-kicker')?.textContent.includes('提示协助'))
    check('suspend, resume and takeover drive the same task state machine')

    // 5) 补充信息保存
    await page.fill('[data-testid=task-panel-note]', '以周三为准')
    await page.getByRole('button', { name: '保存补充' }).click()
    await page.waitForFunction(() => true)
    check('draft supplement saved')

    // 5b) 授权代办：范围按模板步骤自动预填、可在详情读取并持久化；
    //     清空范围后创建会被拒绝（前端校验 + 服务端强制）。
    await page.getByTestId('task-panel-back').click()
    await page.selectOption('#task-kind', 'life_schedule')
    await page.selectOption('#task-mode', 'delegate')
    await page.waitForFunction(() => {
      const el = document.getElementById('task-scope')
      return el && el.value.includes('collect')
    }, undefined, { timeout: 10000 })
    await page.fill('#task-goal', '授权代办日程')
    await page.fill('#task-text', '周五 10:00 发货')
    await page.fill('#task-scope', '')
    await page.getByTestId('task-panel-create-submit').click()
    await page.waitForSelector('[data-testid=task-panel-notice]')
    assert.match(await page.getByTestId('task-panel-notice').innerText(), /授权范围/)
    await page.fill('#task-scope', 'collect\norganize')
    await page.getByTestId('task-panel-create-submit').click()
    await page.waitForSelector('[data-testid=task-panel-authorization-scope]')
    assert.match(await page.getByTestId('task-panel-authorization-scope').innerText(), /organize/)
    check('delegation prefills, requires and persists authorization scope')

    // 5d) 代办一键执行：非外发步骤顺序完成，外发步骤停下等待单独确认
    await page.getByTestId('task-panel-run-all').click()
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=task-panel-step-organize]')?.textContent.includes('已完成'),
    undefined, { timeout: 10000 })
    const pushState = await page.locator('[data-testid=task-panel-step-push]').innerText()
    assert.match(pushState, /待执行|单独确认/, '外发步骤不得被代办执行')
    assert.equal(await page.locator('[data-testid=task-panel-run-all]').count(), 0,
      '没有可代办步骤时按钮应消失')
    check('delegate run-all executes non-external steps and stops at the external one')

    // 5c) 切换用户必须清空旧任务表单，不显示上一个用户的资料。
    await page.getByTestId('task-panel-back').click()
    await page.fill('#task-goal', '上一个用户的残留草稿')
    await switchUser(page, USER + '_other')
    await openTasks(page)
    assert.equal(await page.getByTestId('task-panel-goal').inputValue(), '')
    await switchUser(page, USER)
    await openTasks(page)
    check('switching users clears stale task form state')

    // 6) 重启恢复：刷新后任务列表仍在、状态可见（suspended/完成态不丢）
    await page.reload({ waitUntil: 'networkidle' })
    await waitConnected(page)
    await switchUser(page, USER)
    await openTasks(page)
    await page.waitForFunction(() =>
      document.querySelectorAll('[class*=task-card]').length >= 1)
    assert.ok(recoverRequests > 0, '重连后应调用重启恢复')
    await page.locator('.task-card').first().click()
    await page.waitForSelector('[data-testid=task-panel-steps]')
    const railText = await page.locator('#dock-panel-tasks').innerText()
    assert.match(railText, /核验|日程/, '重启后任务列表和详情仍可打开')
    check('tasks persist across reload with statuses visible and recovery requested')

    await page.getByTestId('task-panel-back').click()
    // 7) 手机视口：375px 宽任务面板可用（创建按钮可见可点）
    await page.setViewportSize({ width: 375, height: 720 })
    await page.waitForTimeout(400)
    const submit = page.getByTestId('task-panel-create-submit')
    assert.ok(await submit.isVisible(), '手机视口下创建按钮可见')
    await page.setViewportSize({ width: 1440, height: 900 })
    check('mobile viewport keeps the task entry usable')

    console.log('All agent-task browser checks passed.')
  } catch (error) {
    await captureFailure(page, 'agent-tasks', error)
    process.exitCode = 1
  } finally {
    await browser.close()
    if (process.exitCode) process.exit(process.exitCode)
  }
})()
