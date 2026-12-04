// Browser regression for TASK-031 (Issue #39): the workbench shows scheduled
// task history, lets a human confirm a waiting high-impact action, and a
// revoked unattended authorization blocks the next fire with an honest result.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')
const assert = require('node:assert/strict')
const { launchOptions } = require('./browser-artifacts.cjs')

const base = new URL(process.env.FRONTEND_TEST_URL || 'http://127.0.0.1:5174')
const user = 'demo_user'
const check = (name) => console.log('PASS', name)

const request = async (path, options = {}) => {
  const response = await fetch(new URL(`/api${path}`, base.origin), {
    ...options,
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
  })
  const text = await response.text()
  if (!response.ok) throw new Error(`${response.status}: ${text}`)
  return text ? JSON.parse(text) : {}
}

const createTask = (path, at) => request('/agent/scheduler/tasks', {
  method: 'POST',
  body: JSON.stringify({
    user_id: user, action: 'write_file',
    arguments: { path, content: 'confirmed by browser' },
    schedule_kind: 'once', schedule: { at },
  }),
})

const createCalculation = (expression, at) => request('/agent/scheduler/tasks', {
  method: 'POST',
  body: JSON.stringify({
    user_id: user, action: 'calculate', arguments: { expression },
    schedule_kind: 'once', schedule: { at },
  }),
})

const history = async (taskId) =>
  (await request(`/agent/scheduler/tasks/${user}/${taskId}/history`)).history

const waitForHistory = async (taskId, outcome, timeout = 20000) => {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const items = await history(taskId)
    if (items[0]?.outcome === outcome) return items[0]
    await new Promise(resolve => setTimeout(resolve, 300))
  }
  throw new Error(`${taskId} 未在 ${timeout}ms 内进入 ${outcome}：${JSON.stringify(await history(taskId))}`)
}

;(async () => {
  const at = new Date(Date.now() + 2500).toISOString()
  const first = await createTask('sched-confirmed.txt', at)
  await waitForHistory(first.id, 'waiting_confirmation')
  let second = null
  let calculation = null
  const browser = await chromium.launch(launchOptions())
  let page = null
  try {
    page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
    page.setDefaultTimeout(20000)
    await page.goto(base.href, { waitUntil: 'networkidle' })
    await page.waitForFunction(() =>
      document.querySelector('[data-testid=connection-button]')?.textContent.includes('已连接'))

    await page.getByRole('button', { name: /工作区/ }).first().click()
    await page.locator('.ws-tabs button', { hasText: '调度' }).click()
    await page.waitForSelector('[data-testid=scheduler-panel]')
    await page.waitForSelector(`[data-testid="sched-task-${first.id}"]`)
    check('scheduled tasks are listed in the workbench')

    await page.getByTestId(`sched-task-${first.id}`).click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=sched-fire-0]')?.textContent || '').includes('等待确认'))
    const waitingText = await page.getByTestId('sched-fire-0').textContent()
    assert.match(waitingText, /变更类动作需人在场确认/)
    assert.match(await page.getByTestId('sched-binding').textContent(),
      /sched-confirmed\.txt/)
    assert.match(await page.getByTestId('sched-next').textContent(), /下次执行：/)
    check('a high-impact fire waits for a human and is shown as waiting')

    await page.getByTestId('sched-confirm-0').click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=sched-fire-0]')?.textContent || '').includes('已执行'))
    const afterConfirm = await history(first.id)
    assert.equal(afterConfirm[0].outcome, 'executed')
    assert.ok(afterConfirm[0].run_id, '确认执行必须留下运行记录')
    check('confirming from the workbench executes exactly that fire')

    const firstCalcAt = new Date(Date.now() + 2500).toISOString()
    calculation = await createCalculation('6*7', firstCalcAt)
    await waitForHistory(calculation.id, 'executed')
    await page.locator('.ws-tabs button', { hasText: '调度' }).click()
    await page.waitForSelector(`[data-testid="sched-task-${calculation.id}"]`)
    await page.getByTestId(`sched-task-${calculation.id}`).click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=sched-fire-0]')?.textContent || '').includes('已执行'))
    check('authorized low-impact action executes without a human')

    await page.getByTestId('sched-auth-toggle').click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=scheduler-panel]')?.textContent || '').includes('已撤销授权'))
    const listed = (await request(`/agent/scheduler/tasks/${user}`)).tasks
    assert.equal(listed.find(task => task.id === calculation.id).enabled, false,
      '撤销授权必须暂停使用该动作的任务')
    check('revoking authorization pauses tasks and is visible in the UI')

    const nextAt = new Date(Date.now() + 2500).toISOString()
    second = await createCalculation('7*7', nextAt)
    await waitForHistory(second.id, 'skipped')
    const blocked = await history(second.id)
    assert.equal(blocked[0].outcome, 'skipped')
    assert.match(blocked[0].detail, /授权/)
    check('a task created after revocation is skipped, not executed')

    await page.locator('.ws-tabs button', { hasText: '调度' }).click()
    await page.waitForSelector(`[data-testid="sched-task-${second.id}"]`)
    await page.getByTestId(`sched-task-${second.id}`).click()
    await page.waitForFunction(() =>
      (document.querySelector('[data-testid=sched-fire-0]')?.textContent || '').includes('已跳过'))
    assert.match(await page.getByTestId('sched-fire-0').textContent(), /授权/)
    check('the workbench shows the skipped reason instead of a fake success')
  } finally {
    for (const task of [first, calculation, second].filter(Boolean)) {
      await request(`/agent/scheduler/tasks/${user}/${task.id}`, { method: 'DELETE' }).catch(() => {})
    }
    if (page) await page.close().catch(() => {})
    await browser.close().catch(() => {})
  }
})().catch((error) => {
  console.error(error)
  process.exit(1)
})