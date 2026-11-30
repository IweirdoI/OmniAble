import test from 'node:test'
import assert from 'node:assert/strict'

import {
  TEMPLATE_FORMAT, REPLAY_STOP_REASON, validateTemplate, replayTemplate,
  createFlowRecorder, createTemplateEditor, createSyntheticForm,
} from '../src/flow-recorder.js'

const FORM_KEY = 'stock-order'
const FORM_VERSION = 5

function startOnStockForm(recorder) {
  return recorder.startRecording({ formKey: FORM_KEY, formVersion: FORM_VERSION, actor: { name: '远程-小林' } })
}

function recordSampleFormFilling(recorder, { includePassword = false } = {}) {
  recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.product', kind: 'text', value: '云纹陶瓷杯' })
  recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.quantity', kind: 'number', value: 3 })
  if (includePassword) {
    recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.staff-passcode', kind: 'password', value: 'secret-123' })
  }
  recorder.recordEvent({ type: 'command', formKey: 'stock-order', actionId: 'submit_form' })
}

function syntheticForm(overrides = {}) {
  return createSyntheticForm({
    formKey: FORM_KEY,
    formVersion: FORM_VERSION,
    fields: [
      { controlKey: 'stock-order.product', kind: 'text' },
      { controlKey: 'stock-order.quantity', kind: 'number' },
      { controlKey: 'stock-order.staff-passcode', kind: 'password' },
    ],
    ...overrides,
  })
}

function makeTemplate({ includePassword = false } = {}) {
  const recorder = createFlowRecorder()
  startOnStockForm(recorder)
  recordSampleFormFilling(recorder, { includePassword })
  return recorder.stopRecording({ name: '订单备货录入' })
}

test('explicit start/stop produces a versioned template with visible scope and exclusion report', () => {
  const recorder = createFlowRecorder()
  assert.equal(recorder.recordEvent({ type: 'command', actionId: 'submit_form' }).error, 'not_recording')

  const started = startOnStockForm(recorder)
  assert.ok(started.ok)
  assert.equal(started.scope, 'in_app:stock-order')
  assert.ok(started.message.includes('密码字段、键流与剪贴板内容不会进入模板'))
  assert.equal(recorder.startRecording({ formKey: FORM_KEY, formVersion: FORM_VERSION }).error, 'already_recording')

  recordSampleFormFilling(recorder)
  const stopped = recorder.stopRecording({ name: '订单备货录入' })
  assert.ok(stopped.ok)

  const template = stopped.template
  assert.equal(template.format, TEMPLATE_FORMAT)
  assert.equal(template.version, 1)
  assert.equal(template.templateVersion, 1)
  assert.equal(template.scope, 'in_app:stock-order')
  assert.equal(template.formVersionAtRecord, FORM_VERSION)
  // 保存动作 ID、控件标识与步骤取值。
  assert.deepEqual(
    template.steps.map(step => [step.kind, step.actionId || step.controlKey]),
    [['field', 'stock-order.product'], ['field', 'stock-order.quantity'], ['action', 'submit_form']],
  )
  assert.ok(validateTemplate(template).ok)
})

test('password fields, raw keystrokes, clipboard and out-of-scope controls never enter the template', () => {
  const recorder = createFlowRecorder()
  startOnStockForm(recorder)
  recorder.recordEvent({ type: 'keystroke', controlKey: 'stock-order.product', keys: '云纹' })
  recorder.recordEvent({ type: 'clipboard', controlKey: 'stock-order.product', content: '粘贴内容' })
  recorder.recordEvent({ type: 'field_commit', controlKey: 'other-app.field', kind: 'text', value: '范围外' })
  recordSampleFormFilling(recorder, { includePassword: true })

  const stopped = recorder.stopRecording()
  const exclusions = stopped.exclusions
  assert.deepEqual(exclusions, { password: 1, keystroke: 1, clipboard: 1, outOfScope: 1 })
  assert.ok(stopped.message.includes('密码 1'))

  const steps = stopped.template.steps
  assert.equal(steps.some(step => step.controlKey === 'stock-order.staff-passcode'), false)
  assert.equal(steps.some(step => step.controlKey === 'other-app.field'), false)
  // 模板里只有范围内、非敏感控件的提交值，没有任何键流或剪贴板内容。
  assert.equal(steps.length, 3)
  assert.equal(JSON.stringify(steps).includes('secret-123'), false)
  assert.equal(JSON.stringify(steps).includes('粘贴内容'), false)
  // 键流内容不进模板；控件提交后的合法字段值本身仍会被记录。
})

test('paused recording ignores events and resumes cleanly', () => {
  const recorder = createFlowRecorder()
  startOnStockForm(recorder)
  recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.product', kind: 'text', value: '云纹陶瓷杯' })
  assert.ok(recorder.pauseRecording().ok)
  assert.equal(
    recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.quantity', kind: 'number', value: 9 }).error,
    'recording_paused',
  )
  assert.ok(recorder.resumeRecording().ok)
  recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.quantity', kind: 'number', value: 3 })
  recorder.recordEvent({ type: 'command', formKey: 'stock-order', actionId: 'submit_form' })

  const stopped = recorder.stopRecording()
  const steps = stopped.template.steps
  assert.equal(steps.length, 3)
  assert.equal(steps[1].value, 3)
})

test('editor previews, edits steps, maps slots, renames and bumps version on save', () => {
  const stopped = makeTemplate()
  const editor = createTemplateEditor(stopped.template)
  assert.ok(editor.ok)

  const preview = editor.preview()
  assert.equal(preview.slotNames.length, 0)
  assert.equal(preview.steps.length, 3)
  assert.ok(preview.steps[0].includes('stock-order.product'))

  assert.ok(editor.rename('订单备货录入（演示）').ok)
  assert.ok(editor.removeStep('s2').ok)
  assert.ok(editor.moveStep('s3', -1).ok) // 提交动作上移一位，配合后续映射顺序
  assert.ok(editor.mapSlot('s1', 'productName').ok)
  assert.ok(editor.unmapSlot('s1').ok)
  assert.ok(editor.mapSlot('s1', 'productName').ok)
  assert.equal(editor.moveStep('s3', 5).error, 'out_of_range')
  assert.equal(editor.removeStep('nope').error, 'unknown_step')

  const saved = editor.save()
  assert.ok(saved.ok)
  assert.equal(saved.template.templateVersion, 2)
  assert.equal(saved.template.name, '订单备货录入（演示）')
  const mapped = saved.template.steps.find(step => step.stepId === 's1')
  assert.equal(mapped.slot, 'productName')
  assert.equal(mapped.value, null)
  assert.equal(editor.preview().dirty, false)
})

test('replay with a different row fills slot values on the same form version', () => {
  const stopped = makeTemplate()
  const editor = createTemplateEditor(stopped.template)
  editor.mapSlot('s1', 'productName')
  editor.mapSlot('s2', 'quantity')
  const template = editor.save().template

  const form = syntheticForm()
  const approveAction = ({ actionId }) => actionId === 'submit_form'
  const replay = replayTemplate(template, { form, row: { productName: '胡桃木收纳盒', quantity: 10 }, approveAction })
  assert.ok(replay.ok)
  assert.equal(replay.executed, 3)
  assert.equal(form.controls['stock-order.product'].value, '胡桃木收纳盒')
  assert.equal(form.controls['stock-order.quantity'].value, 10)
  assert.ok(form.execute('noop').ok === false) // 表单动作白名单未受重放影响

  // 常量字段沿用录制值；换行只改变槽。
  const form2 = syntheticForm()
  const replay2 = replayTemplate(template, { form: form2, row: { productName: '亚克力相框', quantity: 1 }, approveAction })
  assert.ok(replay2.ok)
  assert.equal(form2.controls['stock-order.product'].value, '亚克力相框')
})

test('replay stops on form version incompatibility before executing anything', () => {
  const stopped = makeTemplate()
  const form = syntheticForm({ formVersion: 6 })
  const replay = replayTemplate(stopped.template, { form, row: {} })
  assert.equal(replay.reason, REPLAY_STOP_REASON.VERSION_INCOMPATIBLE)
  assert.equal(replay.executed, 0)
  assert.ok(replay.message.includes('v5'))
})

test('command recording stays within the form and replay requires current approval', () => {
  const recorder = createFlowRecorder()
  startOnStockForm(recorder)
  const ignored = recorder.recordEvent({ type: 'command', formKey: 'other-app', actionId: 'submit_form' })
  assert.equal(ignored.excluded, 'outOfScope')
  recorder.recordEvent({ type: 'command', formKey: 'stock-order', actionId: 'submit_form' })
  const { template } = recorder.stopRecording()
  assert.equal(template.steps.length, 1)
  const form = syntheticForm()
  let executed = 0
  form.execute = () => { executed += 1; return { ok: true } }
  assert.equal(replayTemplate(template, { form }).reason, REPLAY_STOP_REASON.CONFIRMATION_REQUIRED)
  assert.equal(executed, 0)
  assert.equal(replayTemplate(template, { form, approveAction: () => true }).ok, true)
  assert.equal(executed, 1)
})

test('unmapping a slot keeps a valid constant without saving previous values in mapped templates', () => {
  const editor = createTemplateEditor(makeTemplate().template)
  editor.mapSlot('s1', 'productName')
  editor.unmapSlot('s1')
  assert.equal(editor.save().template.steps[0].value, '云纹陶瓷杯')
  editor.mapSlot('s1', 'productName')
  const reopened = createTemplateEditor(editor.save().template)
  assert.equal(reopened.unmapSlot('s1').ok, false)
  assert.equal(reopened.unmapSlot('s1', '分析样例').ok, true)
  assert.equal(reopened.save().template.steps[0].value, '分析样例')
})

test('replay stops when a control disappears mid-template', () => {
  const stopped = makeTemplate()
  const form = syntheticForm()
  form.removeControl('stock-order.quantity')
  const replay = replayTemplate(stopped.template, { form, row: {} })
  assert.equal(replay.reason, REPLAY_STOP_REASON.CONTROL_MISSING)
  assert.equal(replay.stoppedAt, 1)
  assert.equal(replay.executed, 1) // 第 1 步已执行，如实报告
  assert.equal(form.controls['stock-order.product'].value, '云纹陶瓷杯')
})

test('replay stops on focus drift instead of guessing the target control', () => {
  const stopped = makeTemplate()
  const form = syntheticForm({ stealFocusAfter: 1 })
  const replay = replayTemplate(stopped.template, { form, row: {} })
  assert.equal(replay.reason, REPLAY_STOP_REASON.FOCUS_DRIFT)
  assert.equal(replay.stoppedAt, 1)
  assert.equal(replay.executed, 1)
})

test('replay requires slot values and refuses sensitive controls in a tampered template', () => {
  const stopped = makeTemplate()
  const editor = createTemplateEditor(stopped.template)
  editor.mapSlot('s1', 'productName')
  const template = editor.save().template

  const missing = replayTemplate(template, { form: syntheticForm(), row: {} })
  assert.equal(missing.reason, REPLAY_STOP_REASON.MISSING_SLOT)
  assert.ok(missing.message.includes('productName'))

  // 纵深防御：即使模板被改成敏感控件，重放也拒绝执行。
  const tampered = JSON.parse(JSON.stringify(stopped.template))
  tampered.steps[0] = { ...tampered.steps[0], controlKey: 'stock-order.staff-passcode' }
  const refused = replayTemplate(tampered, { form: syntheticForm(), row: {} })
  assert.equal(refused.reason, REPLAY_STOP_REASON.SENSITIVE_CONTROL)
  assert.equal(refused.executed, 0)
})

test('template validation rejects malformed input', () => {
  assert.equal(validateTemplate(null).ok, false)
  assert.equal(validateTemplate({ format: 'other', version: 1, steps: [] }).ok, false)
  assert.equal(validateTemplate({ format: TEMPLATE_FORMAT, version: 1, steps: [{ kind: 'field', stepId: 's1' }] }).ok, false)
  assert.equal(validateTemplate({ format: TEMPLATE_FORMAT, version: 1, steps: [{ kind: 'action', stepId: 's1' }] }).ok, false)
  const ok = validateTemplate({
    format: TEMPLATE_FORMAT, version: 1,
    steps: [{ kind: 'action', stepId: 's1', actionId: 'submit_form' }],
  })
  assert.ok(ok.ok)
})

test('recording lifecycle is explicit: stop is final and a new recording starts fresh', () => {
  const recorder = createFlowRecorder()
  startOnStockForm(recorder)
  recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.product', kind: 'text', value: '第一轮' })
  assert.ok(recorder.stopRecording().ok)
  assert.equal(recorder.stopRecording().error, 'not_recording')
  assert.equal(recorder.pauseRecording().error, 'not_recording')

  startOnStockForm(recorder)
  recorder.recordEvent({ type: 'field_commit', controlKey: 'stock-order.quantity', kind: 'number', value: 7 })
  const stopped = recorder.stopRecording()
  assert.equal(stopped.template.steps.length, 1)
  assert.equal(stopped.template.steps[0].value, 7)
})
