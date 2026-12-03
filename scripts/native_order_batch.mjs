// Local TASK-036 runner. Browser plans are data; it never listens for browser commands.
import { closeSync, existsSync, fsyncSync, openSync, readFileSync, realpathSync, renameSync, statSync, unlinkSync, writeFileSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { createInterface } from 'node:readline/promises'
import { createNativeBatch, NATIVE_PLAN_LIMIT, validateNativePlan } from '../frontend/src/native-order-batch.js'

const worker = fileURLToPath(new URL('native_order_practice.ps1', import.meta.url))

function runNativeRow(template, values) {
  const input = Buffer.from(JSON.stringify({ template, ...values, approved: true })).toString('base64')
  const result = spawnSync('powershell.exe', ['-NoProfile', '-STA', '-File', worker, '-Mode', 'BatchRow'], {
    input, encoding: 'utf8', timeout: 25000, stdio: ['pipe', 'pipe', 'inherit'], windowsHide: true,
  })
  if (result.error || result.status !== 0) throw new Error('Native worker stopped without a receipt.')
  return JSON.parse(result.stdout)
}

function archiveStorage(archive) {
  return {
    getItem() { return existsSync(archive) ? readFileSync(archive, 'utf8') : null },
    setItem(_key, value) {
      const pending = `${archive}.${randomUUID()}.tmp`
      try {
        const fd = openSync(pending, 'wx', 0o600)
        try { writeFileSync(fd, value); fsyncSync(fd) } finally { closeSync(fd) }
        renameSync(pending, archive)
      } finally {
        if (existsSync(pending)) unlinkSync(pending)
      }
    },
  }
}

function printStatus(batch) {
  const { counts, rows } = batch.snapshot()
  console.log(JSON.stringify({ counts, rows: rows.map(row => ({
    rowId: row.rowId, state: row.state, attempts: row.attempts, reason: row.reason,
    receiptId: row.stepLedger.find(step => step.status === 'submitted' && step.detail)?.detail,
  })) }, null, 2))
}

async function main() {
  const [file, mode = 'run', ...extra] = process.argv.slice(2)
  if (!file || extra.length || !['run', 'status'].includes(mode)) throw new Error('用法：node scripts/native_order_batch.mjs <批次 JSON> [run|status]')
  const planPath = realpathSync(file)
  const info = statSync(planPath)
  if (!info.isFile() || info.size > NATIVE_PLAN_LIMIT) throw new Error('请选择不超过 128 KB 的批次文件。')
  const raw = readFileSync(planPath)
  if (raw.length > NATIVE_PLAN_LIMIT) throw new Error('批次文件超过 128 KB。')
  const plan = validateNativePlan(JSON.parse(raw.toString('utf8').replace(/^\uFEFF/, '')))
  const archive = `${planPath}.run.json`
  const load = () => createNativeBatch({ plan, runRow: runNativeRow, storage: archiveStorage(archive), storageKey: archive })
  if (mode === 'status') { printStatus(load()); return }
  if (process.platform !== 'win32') throw new Error('原生回放需要可交互的 Windows 桌面。')
  const lock = `${archive}.lock`
  let fd
  try { fd = openSync(lock, 'wx', 0o600) }
  catch (err) {
    if (err.code === 'EEXIST') throw new Error(`此批次已有运行锁 ${lock}。请先确认以前的运行已停止，再按文档恢复。`)
    throw err
  }
  const prompt = createInterface({ input: process.stdin, output: process.stdout, terminal: !!process.stdin.isTTY })
  // Multiple answers from a pipe must not authorize anything in the local runner.
  try {
    writeFileSync(fd, String(process.pid))
    if (!process.stdin.isTTY) throw new Error('逐行批准需要终端交互。')
    const batch = load()
    printStatus(batch)
    const check = batch.precheck()
    if (!check.ok) throw new Error(check.message)
    if (await prompt.question(`批次共有 ${check.totalRows} 行，目标为 Windows 合成订单表单。输入 START 核对本批：`) !== 'START') return
    const confirmation = batch.confirmBatch({ name: 'local_user' })
    if (!confirmation.ok) throw new Error(confirmation.message)
    for (;;) {
      const state = batch.snapshot()
      if (state.awaitingReview) {
        const row = state.awaitingReview
        const decision = await prompt.question(`${row} 回执未知。人工核对后输入 CONFIRMED 或 REJECTED，直接回车退出：`)
        if (!['CONFIRMED', 'REJECTED'].includes(decision)) break
        const result = batch.resolveReview({ name: 'local_user' }, row, { decision: decision.toLowerCase() })
        if (!result.ok) throw new Error(result.message)
        continue
      }
      const next = state.rows.find(row => row.state === 'pending')
      if (!next) break
      const { productName, quantity } = next.values
      const decision = await prompt.question(`${next.rowId} ${productName} × ${quantity}。输入 APPROVE 开始本行，直接回车退出：`)
      if (decision !== 'APPROVE') break
      const result = batch.runNext()
      if (!result?.ok) throw new Error(result?.message || '批次已停止。')
      printStatus(batch)
      if (result.batchStopped || result.state === 'failed') break
    }
  } finally {
    prompt.close()
    closeSync(fd)
    unlinkSync(lock)
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1 })
