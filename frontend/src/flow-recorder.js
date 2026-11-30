// 应用内流程录制原型（TASK-029 / Issue #37）
// 用户明确开始/结束录制 → 采集工作台内合成表单的动作事件 → 生成可编辑的参数化模板 →
// 预览、删改步骤、字段映射、命名与版本 → 换一行输入重放。
// 隐私边界（结构性强保证）：密码字段、原始键流、无关窗口与剪贴板内容永不进入模板，
// 只留计数供用户核对的排除报告。控件语义优先；焦点无法可靠定位即停，不猜。
// 模板不进长期记忆（src/security/retention.py:95，PLUGIN_DATA_KINDS:132），与执行授权分开存放。
// 纯逻辑、无 vue 依赖、不接 UI；模板格式与契约见 docs/FLOW_TEMPLATE.md。

export const TEMPLATE_FORMAT = 'mokoa.flow-template'

export const REPLAY_STOP_REASON = {
  VERSION_INCOMPATIBLE: 'version_incompatible', // 表单版本与录制时不一致
  CONTROL_MISSING: 'control_missing',           // 控件消失
  FOCUS_DRIFT: 'focus_drift',                   // 焦点漂移：无法可靠定位到目标控件
  MISSING_SLOT: 'missing_slot',                 // 重放行缺少参数槽取值
  SENSITIVE_CONTROL: 'sensitive_control',       // 纵深防御：模板混入敏感控件（正常不会发生）
  CONFIRMATION_REQUIRED: 'confirmation_required',
  ACTION_FAILED: 'action_failed',               // 表单动作执行失败
}

// 合成表单夹具：纯数据模型，模拟"应用内表单"的控件、版本与焦点行为。
export function createSyntheticForm({
  formKey = 'stock-order',
  formVersion = 5,
  fields,
  actions = ['submit_form'],
  stealFocusAfter = null, // 已成功聚焦若干次后模拟弹窗抢占焦点（focus_drift 场景）
} = {}) {
  const controls = {}
  for (const field of fields) {
    controls[field.controlKey] = { kind: field.kind || 'text', value: null, exists: true }
  }
  let focusedCount = 0
  let activeControl = null
  return {
    formKey,
    formVersion,
    actions,
    controls,
    get activeControl() {
      return activeControl
    },
    // 控件无法可靠定位（消失或焦点被抢占）时返回失败——调用方应停下，不猜。
    focus(controlKey) {
      const control = controls[controlKey]
      if (!control || !control.exists) return { ok: false, reason: 'no_control' }
      if (stealFocusAfter != null && focusedCount >= stealFocusAfter) {
        return { ok: false, reason: 'focus_stolen_by_dialog' }
      }
      focusedCount += 1
      activeControl = controlKey
      return { ok: true }
    },
    fill(controlKey, value) {
      const control = controls[controlKey]
      if (!control || !control.exists) return { ok: false, reason: 'no_control' }
      if (control.kind === 'password') return { ok: false, reason: 'sensitive_control' }
      control.value = value
      return { ok: true }
    },
    removeControl(controlKey) {
      if (controls[controlKey]) controls[controlKey].exists = false
    },
    execute(actionId) {
      if (!actions.includes(actionId)) return { ok: false, reason: 'unknown_action' }
      return { ok: true, submitted: actionId }
    },
  }
}

const fail = (error, message) => ({ ok: false, error, message })
const fieldValue = value => typeof value === 'string' || typeof value === 'boolean' || Number.isFinite(value)

export function validateTemplate(template) {
  const errors = []
  if (!template || template.format !== TEMPLATE_FORMAT) errors.push('模板缺少 mokoa.flow-template 格式标识。')
  if (!template || template.version !== 1) errors.push('模板 schema 版本必须是 1。')
  if (!template || !Array.isArray(template.steps)) errors.push('模板缺少步骤列表。')
  const ids = new Set()
  for (const step of Array.isArray(template?.steps) ? template.steps : []) {
    if (!step || !['field', 'action'].includes(step.kind)) {
      errors.push('模板包含无法识别的步骤。')
      continue
    }
    if (!step.stepId) errors.push(`步骤缺少 stepId。`)
    else if (ids.has(step.stepId)) errors.push(`步骤标识重复：${step.stepId}。`)
    ids.add(step.stepId)
    if (step.preconditions != null &&
        (!Array.isArray(step.preconditions) || step.preconditions.length)) {
      errors.push(`步骤 ${step.stepId} 使用了尚不支持的前置条件。`)
    }
    if (step.kind === 'field' && !step.controlKey) errors.push(`字段步骤 ${step.stepId} 缺少控件标识。`)
    if (step.kind === 'field' && step.slot == null && !fieldValue(step.value)) {
      errors.push(`字段步骤 ${step.stepId} 缺少参数槽或有效常量。`)
    }
    if (step.kind === 'action' && !step.actionId) errors.push(`动作步骤 ${step.stepId} 缺少动作 ID。`)
  }
  return { ok: errors.length === 0, errors }
}

export function createFlowRecorder() {
  let recording = null // { formKey, formVersion, scope, actor, steps: [], exclusions }
  let paused = false

  const blankExclusions = () => ({
    password: 0,        // 密码字段：排除，不计内容
    keystroke: 0,       // 原始键流：排除
    clipboard: 0,       // 剪贴板内容：排除
    outOfScope: 0,      // 范围外控件/窗口：排除
  })

  return {
    // 用户明确开始；录制范围（应用内表单）随状态返回，对用户可见。
    startRecording({ formKey, formVersion, actor } = {}) {
      if (recording) return fail('already_recording', '已在录制中；请先结束本次录制。')
      if (!formKey || !Number.isInteger(formVersion)) {
        return fail('invalid_arguments', '开始录制需要表单标识和当前表单版本。')
      }
      paused = false
      recording = {
        formKey,
        formVersion,
        scope: `in_app:${formKey}`,
        actor: actor?.name || 'local_user',
        steps: [],
        exclusions: blankExclusions(),
        seq: 0,
      }
      return { ok: true, scope: recording.scope, message: `录制已开始，范围：${recording.scope}。密码字段、键流与剪贴板内容不会进入模板。` }
    },

    pauseRecording() {
      if (!recording) return fail('not_recording', '当前没有进行中的录制。')
      paused = true
      return { ok: true, message: '录制已暂停；暂停期间的操作不会进入模板。' }
    },

    resumeRecording() {
      if (!recording) return fail('not_recording', '当前没有进行中的录制。')
      paused = false
      return { ok: true, message: '录制已继续。' }
    },

    // 应用把动作事件交给录制器；密码、键流、剪贴板与范围外内容在这里被挡住。
    recordEvent(event) {
      if (!recording) return fail('not_recording', '请先开始录制。')
      if (paused) return fail('recording_paused', '录制已暂停；恢复后事件才会进入模板。')
      if (!event?.type) return fail('invalid_arguments', '事件缺少类型。')
      if (event.type === 'keystroke') {
        recording.exclusions.keystroke += 1
        return { ok: true, excluded: 'keystroke', message: '原始键流不进入模板。' }
      }
      if (event.type === 'clipboard') {
        recording.exclusions.clipboard += 1
        return { ok: true, excluded: 'clipboard', message: '剪贴板内容不进入模板。' }
      }
      if (event.type === 'field_commit') {
        if (!event.controlKey || !String(event.controlKey).startsWith(`${recording.formKey}.`)) {
          recording.exclusions.outOfScope += 1
          return { ok: true, excluded: 'outOfScope', message: '范围外控件不进入模板。' }
        }
        if (event.kind === 'password') {
          recording.exclusions.password += 1
          return { ok: true, excluded: 'password', message: '密码字段不进入模板。' }
        }
        if (!fieldValue(event.value)) return fail('invalid_arguments', '字段提交需要普通标量值。')
        recording.seq += 1
        recording.steps.push({
          stepId: `s${recording.seq}`,
          kind: 'field',
          controlKey: event.controlKey,
          fieldType: event.kind || 'text',
          value: event.value == null ? null : event.value,
          slot: null,
        })
        return { ok: true, recorded: recording.steps.length }
      }
      if (event.type === 'command') {
        if (event.formKey !== recording.formKey) {
          recording.exclusions.outOfScope += 1
          return { ok: true, excluded: 'outOfScope', message: '范围外动作不进入模板。' }
        }
        if (typeof event.actionId !== 'string' || !event.actionId.trim()) {
          return fail('invalid_arguments', '动作事件缺少动作 ID。')
        }
        recording.seq += 1
        recording.steps.push({
          stepId: `s${recording.seq}`,
          kind: 'action',
          actionId: event.actionId,
        })
        return { ok: true, recorded: recording.steps.length }
      }
      return fail('unknown_event', `未知事件类型 ${event.type}。`)
    },

    // 用户明确结束；返回模板草稿与排除报告（只有计数，不含被排除内容）。
    stopRecording({ name } = {}) {
      if (!recording) return fail('not_recording', '当前没有进行中的录制。')
      const template = {
        format: TEMPLATE_FORMAT,
        version: 1,
        templateVersion: 1,
        name: name || '未命名流程',
        formKey: recording.formKey,
        formVersionAtRecord: recording.formVersion,
        scope: recording.scope,
        recordedBy: recording.actor,
        steps: recording.steps.map(step => ({ ...step, preconditions: [] })),
      }
      const exclusions = { ...recording.exclusions }
      recording = null
      paused = false
      return {
        ok: true,
        template,
        exclusions,
        message: `录制结束：模板含 ${template.steps.length} 步；排除项（只计数量）：密码 ${exclusions.password}、键流 ${exclusions.keystroke}、剪贴板 ${exclusions.clipboard}、范围外 ${exclusions.outOfScope}。`,
      }
    },
  }
}

// 模板编辑器：预览、删改步骤、字段映射（参数槽）、命名与版本。
// 修改发生在工作副本上，save() 才生效并递增模板版本。
export function createTemplateEditor(template) {
  const check = validateTemplate(template)
  if (!check.ok) return { ok: false, errors: check.errors }

  let working = JSON.parse(JSON.stringify(template))
  const constants = new Map(working.steps.filter(step => step.kind === 'field' && step.slot == null)
    .map(step => [step.stepId, step.value]))
  let dirty = false

  const touch = () => { dirty = true }

  return {
    ok: true,
    preview() {
      const lines = working.steps.map((step, index) => {
        if (step.kind === 'action') {
          return `${index + 1}. 执行动作 ${step.actionId}`
        }
        const target = step.slot ? `槽 ${step.slot}` : `常量 ${JSON.stringify(step.value)}`
        return `${index + 1}. 填写 ${step.controlKey} ← ${target}`
      })
      return {
        ok: true,
        name: working.name,
        templateVersion: working.templateVersion,
        scope: working.scope,
        slotNames: [...new Set(working.steps.filter(s => s.slot).map(s => s.slot))],
        steps: lines,
        dirty,
        message: `预览 ${working.name} v${working.templateVersion}（${working.scope}）：共 ${working.steps.length} 步${dirty ? '；有未保存修改' : ''}。`,
      }
    },
    rename(name) {
      if (!name || !String(name).trim()) return fail('invalid_arguments', '模板名称不能为空。')
      working.name = String(name).trim()
      touch()
      return { ok: true, message: `模板已重命名为 ${working.name}。` }
    },
    removeStep(stepId) {
      const index = working.steps.findIndex(step => step.stepId === stepId)
      if (index === -1) return fail('unknown_step', `没有步骤 ${stepId}。`)
      working.steps.splice(index, 1)
      touch()
      return { ok: true, message: `已删除步骤 ${stepId}；保存后生效。` }
    },
    moveStep(stepId, offset) {
      const index = working.steps.findIndex(step => step.stepId === stepId)
      if (index === -1) return fail('unknown_step', `没有步骤 ${stepId}。`)
      if (!Number.isInteger(offset)) return fail('invalid_arguments', '步骤偏移必须是整数。')
      const target = index + offset
      if (target < 0 || target >= working.steps.length) {
        return fail('out_of_range', '步骤已到边界，无法继续移动。')
      }
      const [moved] = working.steps.splice(index, 1)
      working.steps.splice(target, 0, moved)
      touch()
      return { ok: true, message: `已移动步骤 ${stepId}；保存后生效。` }
    },
    // 字段映射：把常量字段升级为参数槽；重放时由每次输入的行提供取值。
    mapSlot(stepId, slotName) {
      const step = working.steps.find(item => item.stepId === stepId)
      if (!step) return fail('unknown_step', `没有步骤 ${stepId}。`)
      if (step.kind !== 'field') return fail('not_a_field', '只有字段步骤可以映射参数槽。')
      const name = String(slotName || '').trim()
      if (!name) return fail('invalid_arguments', '参数槽名称不能为空。')
      step.slot = name
      step.value = null
      touch()
      return { ok: true, message: `${step.controlKey} 已映射到槽 ${name}。` }
    },
    unmapSlot(stepId, value = constants.get(stepId)) {
      const step = working.steps.find(item => item.stepId === stepId)
      if (!step) return fail('unknown_step', `没有步骤 ${stepId}。`)
      if (!step.slot) return fail('not_mapped', '该步骤没有参数槽。')
      if (!fieldValue(value)) return fail('invalid_arguments', '请输入取消参数槽后的常量值。')
      step.slot = null
      step.value = value
      constants.set(stepId, value)
      touch()
      return { ok: true, message: '已改为常量值（沿用录制时的取值）。' }
    },
    // 保存生效并递增模板版本；旧版本号可用于追溯。
    save() {
      const check = validateTemplate(working)
      if (!check.ok) return { ok: false, errors: check.errors }
      working.templateVersion += 1
      const saved = working
      working = JSON.parse(JSON.stringify(saved))
      dirty = false
      return { ok: true, template: saved, message: `模板已保存为 v${saved.templateVersion}。` }
    },
  }
}

// 用一行输入重放模板：前置校验不通过即停在可识别状态，已执行步骤如实报告。
export function replayTemplate(template, { form, row = {}, approveAction } = {}) {
  const check = validateTemplate(template)
  if (!check.ok) return { ok: false, reason: 'invalid_template', errors: check.errors }
  if (!form) return fail('invalid_arguments', '重放需要目标表单。')

  if (form.formKey !== template.formKey || form.formVersion !== template.formVersionAtRecord) {
    return {
      ok: false,
      reason: REPLAY_STOP_REASON.VERSION_INCOMPATIBLE,
      stoppedAt: 0, executed: 0,
      message: `表单版本不兼容：模板录制于 ${template.formKey} v${template.formVersionAtRecord}，当前为 ${form.formKey} v${form.formVersion}。请重新录制或更新模板。`,
    }
  }

  const results = []
  for (let index = 0; index < template.steps.length; index += 1) {
    const step = template.steps[index]
    if (step.kind === 'field') {
      const inScope = typeof step.controlKey === 'string' &&
        step.controlKey.startsWith(`${template.formKey}.`)
      const control = inScope ? form.controls[step.controlKey] : null
      if (!control || !control.exists) {
        return {
          ok: false, reason: REPLAY_STOP_REASON.CONTROL_MISSING, stoppedAt: index,
          executed: results.length,
          message: `第 ${index + 1} 步的控件 ${step.controlKey} 已不存在；重放停止，前 ${results.length} 步已执行。`,
        }
      }
      if (control.kind === 'password') {
        return {
          ok: false, reason: REPLAY_STOP_REASON.SENSITIVE_CONTROL, stoppedAt: index,
          executed: results.length,
          message: '模板中出现敏感控件，重放拒绝执行；请检查模板来源。',
        }
      }
      let target = step.value
      if (step.slot != null) target = Object.hasOwn(row, step.slot) ? row[step.slot] : undefined
      if (step.slot != null && !fieldValue(target)) {
        return {
          ok: false, reason: REPLAY_STOP_REASON.MISSING_SLOT, stoppedAt: index,
          executed: results.length,
          message: `缺少参数槽 ${step.slot} 的取值；请补全本行输入后重试。`,
        }
      }
      const focused = form.focus(step.controlKey)
      if (!focused.ok) {
        return {
          ok: false,
          reason: REPLAY_STOP_REASON.FOCUS_DRIFT,
          stoppedAt: index, executed: results.length,
          message: `无法把焦点定位到 ${step.controlKey}（${focused.reason}）；重放停止，前 ${results.length} 步已执行。`,
        }
      }
      const filled = form.fill(step.controlKey, target)
      if (!filled.ok) {
        return {
          ok: false, reason: REPLAY_STOP_REASON.CONTROL_MISSING, stoppedAt: index,
          executed: results.length,
          message: `填写 ${step.controlKey} 失败（${filled.reason}）；重放停止。`,
        }
      }
      results.push({ stepId: step.stepId, controlKey: step.controlKey, value: target })
    } else if (step.kind === 'action') {
      if (approveAction?.({ actionId: step.actionId, formKey: template.formKey, stepId: step.stepId }) !== true) {
        return {
          ok: false, reason: REPLAY_STOP_REASON.CONFIRMATION_REQUIRED, stoppedAt: index,
          executed: results.length, message: '请确认本次动作后再重放。',
        }
      }
      const executed = form.execute(step.actionId)
      if (!executed.ok) {
        return {
          ok: false, reason: REPLAY_STOP_REASON.ACTION_FAILED, stoppedAt: index,
          executed: results.length,
          message: `动作 ${step.actionId} 执行失败（${executed.reason}）；重放停止。`,
        }
      }
      results.push({ stepId: step.stepId, actionId: step.actionId, submitted: true })
    }
  }
  return {
    ok: true,
    executed: results.length,
    total: template.steps.length,
    results,
    message: `重放完成：${results.length}/${template.steps.length} 步，全部命中。`,
  }
}
