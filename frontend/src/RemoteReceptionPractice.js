import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { createRemoteSession, createShowcaseCatalog, ROLES, CONTROL_STATE } from './remote-reception.js'
import './remote-reception-practice.css'

const remote = { name: '远程工作人员', role: ROLES.REMOTE_STAFF }
const site = { name: '现场协助者', role: ROLES.SITE_ASSISTANT }

export default {
  props: { active: Boolean, deviceOnly: Boolean },
  setup(props) {
    const catalog = createShowcaseCatalog()
    const session = createRemoteSession({ catalog })
    session.grantObserve(remote)
    session.remoteConnect(remote)
    const selected = ref(catalog[0].key), observed = ref(null), spec = ref(null)
    const ask = ref('这件展品有哪些规格？'), answer = ref(''), quotedVersion = ref(null)
    const draft = ref(null), pending = ref(null), records = ref([])
    const state = ref(session.snapshot()), status = ref(props.deviceOnly ? '' : '请选择展品并查看当前规格。'), error = ref('')
    const headingId = props.deviceOnly ? 'robot-practice-heading' : 'remote-practice-heading'
    const confirmId = props.deviceOnly ? 'robot-confirm-heading' : 'remote-confirm-heading'
    const confirmHeading = ref(null), prepareButton = ref(null)
    const connected = computed(() => !state.value.linkFrozen)
    const remoteControls = computed(() => state.value.controlState === CONTROL_STATE.REMOTE)
    const siteControls = computed(() => state.value.controlState === CONTROL_STATE.SITE)
    const refresh = () => {
      state.value = session.snapshot()
      if (pending.value && !state.value.pendingConfirmations.some(item => item.confirmId === pending.value.confirmation.confirmId)) {
        pending.value = null
      }
    }
    const apply = result => {
      status.value = result.ok ? result.message || '' : ''
      error.value = result.ok ? '' : result.message
      refresh()
      return result.ok
    }
    const invalidateDraft = () => { draft.value = null }
    const select = () => {
      observed.value = null; spec.value = null; quotedVersion.value = null; answer.value = ''
      invalidateDraft()
    }
    const read = () => {
      const result = session.observeProduct(remote, selected.value)
      if (!apply(result)) return
      observed.value = result.snapshot
      if (!props.deviceOnly) {
        const current = session.querySpec(remote, selected.value, { expectedSpecVersion: quotedVersion.value })
        if (apply(current)) spec.value = current
      }
    }
    const quote = () => {
      if (!connected.value || !spec.value) return
      const current = session.querySpec(remote, selected.value, { expectedSpecVersion: spec.value.specVersion })
      if (!apply(current)) return
      spec.value = current
      if (current.stale) { error.value = current.message; return }
      answer.value = `${current.name}（规格 v${current.specVersion}）：${Object.entries(current.specs).map(([key, value]) => `${key} ${value}`).join('，')}。`
      quotedVersion.value = current.specVersion
      invalidateDraft()
      status.value = '已引用当前规格，可编辑回复后保存草稿。'
    }
    const save = () => {
      if (!connected.value || !quotedVersion.value || !ask.value.trim() || !answer.value.trim()) return
      const current = session.querySpec(remote, selected.value, { expectedSpecVersion: quotedVersion.value })
      if (!apply(current)) return
      spec.value = current
      if (current.stale) { error.value = current.message; return }
      const result = session.draftInquiry(remote, { productKey: selected.value, customerAsk: ask.value, answer: answer.value })
      if (apply(result)) draft.value = result.draft
    }
    const confirmInquiry = () => {
      if (!draft.value || !connected.value) return
      const result = session.confirmInquiry(remote, draft.value.draftId)
      if (apply(result)) { records.value = session.listInquiries().inquiries; invalidateDraft() }
    }
    const updateSpec = () => {
      const current = session.querySpec(site, selected.value)
      if (current.ok) apply(session.updateSpec(site, selected.value, { ...current.specs, 备注: `虚构规格版本 ${current.specVersion + 1}` }))
    }
    const requestControl = () => apply(session.requestControl(remote))
    const release = actor => apply(session.releaseControl(actor === 'site' ? site : remote))
    const takeover = () => apply(session.takeoverBySite(site))
    const prepare = async () => {
      if (!remoteControls.value || pending.value) return
      const result = session.requestDeviceAction(remote, { action: props.deviceOnly ? 'move_sample' : 'switch_display', targetKey: selected.value,
        expectedStateVersion: observed.value?.deviceStateVersion })
      if (!apply(result)) return
      pending.value = result
      await nextTick()
      confirmHeading.value?.focus()
    }
    const decide = async decision => {
      if (!pending.value) return
      const { confirmation, decisionToken } = pending.value
      apply(session.decideDeviceAction(remote, confirmation.confirmId, { decision, token: decisionToken }))
      if (connected.value && !pending.value) {
        const result = session.observeProduct(remote, selected.value)
        if (result.ok) observed.value = result.snapshot
        await nextTick()
        prepareButton.value?.focus()
      }
    }
    const disconnect = () => {
      if (!connected.value) return
      observed.value = null
      apply(session.remoteDisconnect(remote))
    }
    const reconnect = () => { if (navigator.onLine) apply(session.reconnectRemote(remote)); else error.value = '浏览器仍处于离线状态。' }
    const heartbeat = () => {
      session.tick()
      if (connected.value && session.snapshot().linkFrozen) {
        observed.value = null
        refresh()
        status.value = '远程连接超时，待确认动作已作废。'
      } else if (connected.value && props.active && navigator.onLine) session.remoteHeartbeat(remote)
    }
    let timer
    onMounted(() => {
      window.addEventListener('offline', disconnect)
      if (!navigator.onLine) disconnect()
      timer = window.setInterval(heartbeat, 5000)
    })
    onBeforeUnmount(() => { window.clearInterval(timer); window.removeEventListener('offline', disconnect) })
    watch(() => props.active, active => {
      if (active) heartbeat()
      else if (connected.value) {
        disconnect()
        if (props.deviceOnly) status.value = '离开面板已断开远程连接。重新连接后可继续观察，待确认动作已作废。'
      }
    })
    return { headingId, confirmId, catalog, selected, observed, spec, ask, answer, quotedVersion, draft, pending, records, state, status, error,
      connected, remoteControls, siteControls, confirmHeading, prepareButton,
      select, read, quote, save, confirmInquiry, updateSpec, invalidateDraft, requestControl, release, takeover,
      prepare, decide, disconnect, reconnect }
  },
  template: `
    <section class="project-detail remote-practice" :class="{ 'robot-practice': deviceOnly }" :aria-labelledby="headingId" :data-testid="deviceOnly ? 'robot-practice' : 'remote-practice'">
      <h2 :id="headingId" :data-panel-title="deviceOnly ? 'robot' : null" tabindex="-1">{{ deviceOnly ? '模拟工作站' : '远程展品询价与现场接管' }}</h2>
      <p>{{ deviceOnly ? '当前使用模拟设备。可以观察工位并练习预设取放。' : '全部为虚构资料。使用文字快照练习询价和两种角色的控制交接。' }}</p>
      <p role="status">{{ connected ? '远程已连接' : '远程已断开' }}。控制权：{{ state.holder?.name || '无人持有' }}。<template v-if="!deviceOnly || connected">当前展示：{{ state.displayProduct }}。</template></p>
      <section v-if="deviceOnly && connected" class="robot-station" aria-label="模拟工位状态">
        <h3>展示位 <small>状态 v{{ state.device.stateVersion }}</small></h3>
        <ul>
          <li v-for="item in catalog" :key="item.key" :class="{ 'on-display': item.slot === state.device.displaySlot }">
            <span>{{ item.slot }} 号位 · {{ item.name }}</span>
            <strong v-if="item.slot === state.device.displaySlot">展示中</strong>
          </li>
        </ul>
      </section>
      <p role="status">{{ status }}</p><p v-if="error" role="alert" class="remote-practice-error">{{ error }}</p>
      <label>选择展品<select v-model="selected" @change="select" :disabled="deviceOnly && !!pending"><option v-for="item in catalog" :key="item.key" :value="item.key">{{ item.name }}</option></select></label>
      <div class="project-actions"><button class="project-button" type="button" @click="read" :disabled="!connected">{{ deviceOnly ? '查看文字快照' : '查看文字快照与规格' }}</button></div>
      <p v-if="observed">文字快照：{{ observed.description }}（设备状态 v{{ observed.deviceStateVersion }}）</p>
      <template v-if="!deviceOnly">
      <section v-if="spec" aria-label="规格来源">
        <h3>{{ spec.name }} · 规格 v{{ spec.specVersion }}</h3>
        <dl><template v-for="(value, key) in spec.specs" :key="key"><dt>{{ key }}</dt><dd>{{ value }}</dd></template></dl>
        <button class="project-button" type="button" @click="quote" :disabled="!connected">引用显示的规格</button>
      </section>
      <form @submit.prevent="save" aria-label="询价回复草稿">
        <label>虚构客户咨询<input v-model="ask" @input="invalidateDraft" maxlength="300" required></label>
        <label>回复草稿<textarea v-model="answer" @input="invalidateDraft" maxlength="1000" required></textarea></label>
        <p v-if="quotedVersion">草稿引用规格 v{{ quotedVersion }}。</p>
        <button class="project-button" type="submit" :disabled="!connected || !quotedVersion">保存询价草稿</button>
      </form>
      <button v-if="draft" class="project-button primary" type="button" @click="confirmInquiry" :disabled="!connected">确认模拟询价记录</button>
      <ul v-if="records.length" aria-label="已确认模拟询价记录"><li v-for="record in records" :key="record.inquiryId">{{ record.inquiryId }} · {{ record.productName }} · v{{ record.specVersion }} · {{ record.answer }}</li></ul>
      </template>
      <section aria-label="远程工作人员操作">
        <h3>远程工作人员</h3>
        <div class="project-actions">
          <button class="project-button" type="button" @click="requestControl" :disabled="!connected || remoteControls">请求远程控制</button>
          <button class="project-button" type="button" @click="release('remote')" :disabled="!remoteControls || !!pending">释放远程控制</button>
          <button ref="prepareButton" class="project-button" type="button" @click="prepare" :disabled="!remoteControls || !observed || !!pending">{{ deviceOnly ? '预览取放' : '预览切换展示' }}</button>
          <button v-if="connected" class="project-button" type="button" @click="disconnect">模拟断联</button>
          <button v-else class="project-button" type="button" @click="reconnect">重新连接</button>
        </div>
      </section>
      <section v-if="pending" :aria-labelledby="confirmId" @keydown.esc.stop.prevent="decide('deny')">
        <h3 :id="confirmId" ref="confirmHeading" tabindex="-1">确认模拟设备动作</h3>
        <p>{{ pending.confirmation.summary }} 目标设备状态 v{{ pending.confirmation.expectedStateVersion }}。</p>
        <div class="project-actions"><button class="project-button primary" type="button" @click="decide('approve')">{{ deviceOnly ? '确认取放' : '确认切换' }}</button><button class="project-button" type="button" @click="decide('deny')">{{ deviceOnly ? '拒绝取放' : '拒绝切换' }}</button></div>
      </section>
      <section aria-label="现场协助者模拟操作">
        <h3>模拟现场协助者</h3>
        <div class="project-actions">
          <button class="project-button" type="button" @click="takeover" :disabled="siteControls">现场接管</button>
          <button class="project-button" type="button" @click="release('site')" :disabled="!siteControls">释放现场控制</button>
          <button v-if="!deviceOnly" class="project-button" type="button" @click="updateSpec">模拟现场更新规格</button>
        </div>
      </section>
    </section>
  `,
}
