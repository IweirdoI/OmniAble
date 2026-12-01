import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { requestApi } from './ingestion.js'
import { createTaskWorkspace, taskStatus } from './task-workspace.js'
import './tasks.css'

export default {
  props: { user: String, live: Boolean, visible: Boolean },
  setup(props) {
    const state = reactive({})
    let storage
    try { storage = window.localStorage } catch {}
    const client = createTaskWorkspace(state, requestApi, storage)
    const kind = ref('life_schedule'), mode = ref('step'), goal = ref(''), text = ref(''), sourceName = ref('手动输入')
    const expected = ref('{}'), editor = ref(null), editing = ref(false), heading = ref(null)
    const online = ref(navigator.onLine), localError = ref(''), confirmation = ref(null), approved = ref(null)
    const available = computed(() => props.live && online.value)
    const blocked = computed(() => !available.value || state.busy || state.controlBusy || !!state.uncertain)
    const controlBlocked = computed(() => !available.value || state.controlBusy || (!state.executing && (blocked.value || !state.readable)))
    const activeTask = computed(() => state.task && !['completed', 'failed'].includes(state.task.status))
    const nextStep = computed(() => state.task?.steps?.find(step => !['done', 'skipped'].includes(step.status)))
    const source = computed(() => state.task?.draft?.payload || {})
    const refresh = async () => {
      approved.value = null; confirmation.value = null
      await client.refresh(state.task?.id || state.uncertain?.taskId || undefined)
    }
    watch(() => props.user, user => {
      client.setUser(user)
      goal.value = ''; text.value = ''; sourceName.value = '手动输入'; editor.value = null; editing.value = false
      approved.value = null; confirmation.value = null; localError.value = ''
      if (props.visible && available.value) refresh()
    }, { immediate: true })
    watch(() => props.visible && available.value, value => { if (value) refresh() })
    const connectionChanged = () => {
      online.value = navigator.onLine
      approved.value = null; confirmation.value = null
      if (online.value && props.visible && props.live) refresh()
    }
    onMounted(() => {
      window.addEventListener('online', connectionChanged)
      window.addEventListener('offline', connectionChanged)
    })
    onBeforeUnmount(() => {
      client.dispose()
      window.removeEventListener('online', connectionChanged)
      window.removeEventListener('offline', connectionChanged)
    })
    const focusTask = () => nextTick(() => heading.value?.focus())
    const open = async id => {
      approved.value = null; confirmation.value = null; editing.value = false
      if (await client.open(id)) focusTask()
    }
    const example = () => {
      sourceName.value = '虚构练习资料'
      goal.value = kind.value === 'life_schedule' ? '把生活通知整理成日程草稿' : '核对订单的商品和数量'
      text.value = kind.value === 'life_schedule' ? '周三 14:30 图书馆读书活动，请提前十分钟到达。' : '商品: 收纳盒\n数量: 2'
      expected.value = '{"商品":"收纳盒","数量":"2"}'
    }
    const attach = async event => {
      const file = event.target.files?.[0]
      if (!file) return
      localError.value = ''
      try {
        if (!/\.(txt|md)$/i.test(file.name) || file.size > 65536 || !file.size) throw new Error('请选择非空的 TXT 或 Markdown 文件，大小不超过 64 KB。')
        text.value = await file.text()
        sourceName.value = file.name
      } catch (error) { localError.value = error.message }
      event.target.value = ''
    }
    const create = async () => {
      if (blocked.value) return
      localError.value = ''
      try {
        if (!goal.value.trim() || !text.value.trim()) throw new Error('请填写任务目标和来源资料。')
        const fields = kind.value === 'work_verify' ? JSON.parse(expected.value) : {}
        if (!fields || Array.isArray(fields) || typeof fields !== 'object') throw new Error('预期字段应为 JSON 对象。')
        const ok = await client.mutate('create', {
          user_id: props.user, kind: kind.value, mode: mode.value, goal: goal.value.trim(),
          payload: { text: text.value, source_name: sourceName.value, expected: fields, summary: goal.value.trim() },
        })
        if (ok) { editing.value = false; focusTask() }
      } catch (error) { localError.value = error.message }
    }
    const act = async (action, step) => {
      if (['suspend', 'takeover'].includes(action) && state.executing && !controlBlocked.value) {
        approved.value = null; confirmation.value = null
        await client.interrupt(action)
        return
      }
      if (blocked.value) return
      if (action === 'run' && step?.external && approved.value !== step.step_id) return
      const ok = await client.mutate(action, null, step?.step_id)
      if (action === 'confirm' && ok) approved.value = step.step_id
      else approved.value = null
      confirmation.value = null
    }
    const beginEdit = () => {
      editor.value = JSON.stringify(state.task.draft, null, 2)
      editing.value = true; approved.value = null; confirmation.value = null
    }
    const save = async () => {
      if (blocked.value) return
      localError.value = ''
      try {
        const draft = JSON.parse(editor.value)
        if (!draft || Array.isArray(draft) || typeof draft !== 'object') throw new Error('草稿应为 JSON 对象。')
        // The original selected source stays visible even when derived draft fields are edited.
        draft.payload = state.task.draft.payload
        if (await client.mutate('draft', { user_id: props.user, draft })) editing.value = false
      } catch (error) { localError.value = error.message }
    }
    return { state, kind, mode, goal, text, sourceName, expected, editor, editing, heading,
      available, blocked, controlBlocked, activeTask, nextStep, source, localError, confirmation, approved,
      taskStatus, client, refresh, open, example, attach, create, act, beginEdit, save }
  },
  template: `
    <main class="task-workspace" v-show="visible" aria-label="任务工作台" data-testid="task-workspace">
      <header class="task-page-heading"><div><h1 id="task-home-title" tabindex="-1">交代一件事</h1><p>选择资料、核对计划，每一步由你决定。</p></div><button type="button" :disabled="!available || state.busy" @click="refresh">刷新任务状态</button></header>
      <p v-if="!available" class="task-warning" role="status">连接不可用。保留的内容可能已过期；恢复后只读取状态，不自动执行或重发。</p>
      <p v-if="localError || state.error" role="alert" class="task-warning">{{ localError || state.error }}</p>
      <section v-if="state.uncertain" class="task-warning" aria-label="待核对请求">
        <h2>有请求尚未确认</h2><p>可能已经执行，请先读取任务列表和步骤回执。不要重复创建或提交。</p>
        <button type="button" :disabled="!available || state.busy" @click="refresh">读取并核对结果</button>
        <button type="button" :disabled="!state.readable || state.busy || !available" @click="client.acknowledge()">我已核对结果，解除本机等待</button>
      </section>
      <p role="status" class="task-live-status">{{ state.busy ? '正在读取或处理，请稍候…' : '不会自动重发；执行结果以服务器记录为准。' }}</p>
      <div class="task-columns">
        <section class="task-new" aria-labelledby="task-new-title">
          <h2 id="task-new-title">新任务</h2>
          <form @submit.prevent="create">
            <label>任务类型<select v-model="kind" data-testid="task-kind"><option value="life_schedule">生活通知 → 日程草稿</option><option value="work_verify">工作资料 → 字段核验</option></select></label>
            <label>协助程度<select v-model="mode"><option value="step">分步协作：每步由我发起</option><option value="assist">提示协助：我亲自操作</option></select></label>
            <label>要做什么<input v-model="goal" maxlength="500" required data-testid="task-goal" /></label>
            <label>附上文字资料<input type="file" accept=".txt,.md" @change="attach" data-testid="task-file" /></label>
            <label>来源资料（{{ sourceName }}）<textarea v-model="text" required maxlength="65536" data-testid="task-source"></textarea></label>
            <label v-if="kind === 'work_verify'">预期字段（JSON 对象）<textarea v-model="expected" data-testid="task-expected"></textarea></label>
            <p>支持 TXT / Markdown（64 KB 内）。创建后资料与草稿保存在当前服务的任务库，不写入长期记忆。最后一步目前只做服务内留痕，不连接真实日历或业务系统。</p>
            <div class="task-buttons"><button type="button" @click="example">填入虚构样例</button><button type="submit" :disabled="blocked" data-testid="task-create">创建任务并查看计划</button></div>
          </form>
          <h2>我的任务</h2><p v-if="!state.items.length">{{ state.busy ? '正在读取…' : '当前页没有任务，或尚未读取。' }}</p>
          <ul class="task-list"><li v-for="item in state.items" :key="item.id"><button type="button" :disabled="!available || state.busy" @click="open(item.id)" :aria-current="state.task?.id === item.id ? 'true' : null">{{ item.goal }} · {{ taskStatus[item.status] || item.status }}</button></li></ul>
          <div class="task-buttons"><button type="button" :disabled="state.offset === 0 || state.busy || !available" @click="client.refresh(undefined, Math.max(0, state.offset - 20))">上一页</button><button type="button" :disabled="state.offset + 20 >= state.total || state.busy || !available" @click="client.refresh(undefined, state.offset + 20)">下一页</button></div>
        </section>
        <section v-if="state.task" class="task-detail" aria-labelledby="task-detail-title" data-testid="task-detail">
          <h2 id="task-detail-title" ref="heading" tabindex="-1">{{ state.task.goal }}</h2>
          <p role="status">{{ taskStatus[state.task.status] || state.task.status }} · {{ state.task.mode === 'assist' ? '你已亲自操作，Agent 仅提示' : '分步协作' }}</p><p>{{ state.task.detail }}</p>
          <p v-if="!state.readable" class="task-warning">状态尚未核实，执行操作暂不可用。</p>
          <div class="task-buttons" v-if="activeTask"><button type="button" :disabled="controlBlocked || state.task.status === 'suspended'" @click="act('suspend')">暂停任务</button><button type="button" :disabled="blocked || !state.readable || state.task.status !== 'suspended'" @click="act('resume')">恢复到等待状态</button><button type="button" :disabled="controlBlocked" @click="act('takeover')">由我接管</button></div>
          <p v-if="state.executing">可随时暂停或接管；已经发出的动作可能仍会完成，请核对实际回执。</p>
          <details><summary>回看来源资料与版本</summary><p>{{ source.source_name || '手动输入' }} · {{ state.task.created_at }} 创建时的资料快照</p><pre>{{ source.text || '没有来源文本' }}</pre></details>
          <h3>任务草稿</h3><pre v-if="!editing" data-testid="task-draft">{{ JSON.stringify(state.task.draft, null, 2) }}</pre>
          <button v-if="!editing" type="button" :disabled="blocked || !state.readable" @click="beginEdit">编辑草稿</button>
          <form v-else @submit.prevent="save"><label>核对草稿（JSON 对象）<textarea v-model="editor" data-testid="task-draft-editor"></textarea></label><p>来源快照保留。草稿编辑不会改写已生成的步骤参数；如需更改执行内容，请新建任务并重新核对。最终动作的对象和内容以步骤确认卡为准。</p><div class="task-buttons"><button type="submit" :disabled="blocked">保存草稿</button><button type="button" @click="editing = false">取消编辑</button></div></form>
          <h3>计划与实际结果</h3>
          <ol class="task-steps"><li v-for="step in state.task.steps" :key="step.step_id" :data-testid="'task-step-' + step.step_id">
            <h4>{{ step.action === 'local:record_submission' ? '记录处理结果（服务内留痕）' : step.name }}</h4><p>{{ taskStatus[step.status] || step.status }}</p><pre>{{ JSON.stringify(step.args, null, 2) }}</pre><pre v-if="step.result">{{ step.result }}</pre><p v-if="step.error_code" role="status">{{ step.error_code }}</p>
            <p v-if="step.status === 'unknown'" class="task-warning">结果未知。请核对目标系统；仅在确认未执行时，选择重新准备。</p>
            <button v-if="step.status === 'unknown'" type="button" :disabled="blocked || !state.readable" @click="act('review', step)">已核对未执行，重新准备此步骤</button>
            <template v-if="step === nextStep && step.status === 'pending' && activeTask && state.task.status !== 'suspended' && state.task.mode !== 'assist' && !editing">
              <template v-if="step.external">
                <button type="button" :disabled="blocked || !state.readable" @click="confirmation = step.step_id; approved = null">核对最终动作内容</button>
                <section v-if="confirmation === step.step_id" class="task-confirmation" aria-label="本次执行确认"><h4>确认对象与影响</h4><p>只在当前服务内记录，不向真实日历或业务系统发送。请核对本次参数：</p><pre>{{ JSON.stringify(step.args, null, 2) }}</pre><div class="task-buttons"><button type="button" :disabled="blocked" @click="act('confirm', step)">确认这份内容</button><button type="button" :disabled="blocked" @click="act('suspend')">拒绝本次执行并暂停</button></div></section>
              </template>
              <button type="button" :disabled="blocked || !state.readable || (step.external && approved !== step.step_id)" @click="act('run', step)">{{ step.external ? '执行已确认的本地留痕' : '执行这一步' }}</button>
            </template>
          </li></ol>
        </section>
        <section v-else class="task-detail"><h2>计划与结果</h2><p>创建或打开任务后，在这里查看来源、草稿和每步实际结果。</p></section>
      </div>
    </main>
  `,
}
