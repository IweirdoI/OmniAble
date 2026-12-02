// 文创备货与缺货接管模拟 UI（TASK-051 / OmniAble #93）。
// 复用 frontend/src/stock-simulation.js 的 createStockSimulation 及其既有契约：
// 状态机、幂等、人工两步接管、断点续跑全部由模拟层保证，本组件只做展示与
// 操作编排，不重复实现业务规则。保持现有模拟数据（默认虚构订单 SO-DEMO-01
// 与合成库存）。全程本地模拟：不连接真实设备、云端或业务系统，不产生业务
// 写入；模拟结果与真机结果分别报告（docs/STOCK_SIMULATION.md 第 2 节）。
// 无障碍：原生 button 键盘可达；成功反馈走 role="status"，失败走 role="alert"；
// 入口标题 id=stock-practice-heading 且 tabindex=-1，供接线后聚焦跳转。
import { computed, nextTick, ref, watch } from 'vue'
import { ROLES, RUN_STATE, createStockSimulation } from './stock-simulation.js'
import './stock-practice.css'

const staff = { name: '现场工作人员', role: ROLES.STAFF }
const agent = { name: 'agent', role: ROLES.AGENT }

const stateLabels = {
  [RUN_STATE.IDLE]: '未开始',
  [RUN_STATE.RUNNING]: '备货中',
  [RUN_STATE.AWAITING_DECISION]: '缺货待人工决定',
  [RUN_STATE.STOPPED]: '已停止',
  [RUN_STATE.CANCELLED]: '已取消',
  [RUN_STATE.COMPLETED]: '已完成',
}

const logLabels = {
  run_started: '运行启动',
  item_picked: '物料取出',
  stock_out: '缺货停止',
  substitution_chosen: '已选替代',
  substitution_confirmed: '替代确认',
  run_stopped: '人工停止',
  run_resumed: '断点恢复',
  run_completed: '备货完成',
  run_cancelled: '人工取消',
  link_lost: '链路中断',
  decision_timeout: '决定超时',
  agent_connected: 'Agent 连接',
}

export default {
  name: 'StockPractice',
  setup() {
    const session = createStockSimulation()
    const snap = ref(session.snapshot())
    const bomRows = ref([])
    const logRows = ref([])
    const message = ref('尚未开始。点击「启动备货模拟」后逐项取放；蓝色收纳盒将注入一次缺货。')
    const error = ref('')
    const chosenSku = ref('')

    function refresh() {
      snap.value = session.snapshot()
      bomRows.value = session.bom.map(item => ({ ...item }))
      logRows.value = session.events.map(event => ({ ...event }))
    }
    refresh()

    // 统一结果反馈：成功进 role="status"，失败进 role="alert"；两者都刷新快照。
    function apply(result) {
      if (result.ok) {
        message.value = result.message
        error.value = ''
      } else {
        message.value = ''
        error.value = result.message
      }
      refresh()
      return result
    }

    const state = computed(() => snap.value.runState)
    const pendingDecision = computed(() => snap.value.pendingDecision)
    // 决定卡只在缺货待人工决定（可识别状态）时显示：人工停止或恢复后，
    // 模拟层会拒绝选择/确认（not_awaiting），残留的旧决定卡会误导操作。
    const showDecision = computed(() => state.value === RUN_STATE.AWAITING_DECISION && Boolean(pendingDecision.value))
    const canConfirm = computed(() => showDecision.value && Boolean(chosenSku.value && pendingDecision.value?.chosen?.sku === chosenSku.value))
    watch(showDecision, visible => { if (!visible) chosenSku.value = '' })
    const canStart = computed(() => state.value === RUN_STATE.IDLE)
    const canPick = computed(() => state.value === RUN_STATE.RUNNING)
    const canStop = computed(() => [RUN_STATE.RUNNING, RUN_STATE.AWAITING_DECISION].includes(state.value))
    const canResume = computed(() => state.value === RUN_STATE.STOPPED)
    const finished = computed(() => state.value === RUN_STATE.COMPLETED)
    const stateLabel = computed(() => stateLabels[state.value] || state.value)
    const stockEntries = computed(() => Object.entries(snap.value.stockLevels))
    const logRowsReversed = computed(() => [...logRows.value].reverse())
    const itemStatusLabel = item => (item.status === 'done' ? '已备货' : '待备货')
    const timeLabel = value => new Date(value).toLocaleTimeString('zh-CN', { hour12: false })

    async function moveFocus(id) {
      await nextTick()
      document.getElementById(id)?.focus()
    }
    function start() {
      const result = apply(session.startRun(staff, { idempotencyKey: 'stock-practice-run' }))
      if (result.ok) void moveFocus('stock-practice-pick')
    }
    function pick() {
      const result = apply(session.runNext(staff))
      if (result.stockOut) void moveFocus('stock-practice-decision-heading')
      if (result.completed) void moveFocus('stock-practice-result-heading')
    }
    function stop() {
      const result = apply(session.stopRun(staff, { reason: 'practice_stop' }))
      if (result.ok) void moveFocus('stock-practice-resume')
    }
    function resume() {
      const result = apply(session.resumeRun(staff))
      if (result.ok) void moveFocus('stock-practice-pick')
    }
    function chooseAlternative(sku) {
      chosenSku.value = sku
      apply(session.chooseSubstitution(staff, { alternativeSku: sku }))
    }
    function confirmSubstitution() {
      if (!canConfirm.value) return
      const result = apply(session.confirmDecision(staff, {}))
      if (result.ok) void moveFocus('stock-practice-pick')
    }
    // 接管边界演示：Agent 尝试代选，模拟层按契约拒绝（decision_forbidden）。
    function agentChoose() {
      const sku = chosenSku.value || pendingDecision.value?.alternatives[0]?.sku
      if (sku) apply(session.chooseSubstitution(agent, { alternativeSku: sku }))
    }

    return {
      snap, bomRows, logRowsReversed, message, error, chosenSku,
      pendingDecision, showDecision, canConfirm, canStart, canPick, canStop, canResume, finished,
      stateLabel, stockEntries, itemStatusLabel, timeLabel, logLabels,
      start, pick, stop, resume, chooseAlternative, confirmSubstitution, agentChoose,
    }
  },
  template: `
    <section class="stock-practice" data-testid="stock-practice" aria-labelledby="stock-practice-heading">
      <header class="stock-practice-header">
        <div>
          <h3 id="stock-practice-heading" tabindex="-1">文创备货与缺货接管模拟（本地）</h3>
          <p>逐项核对虚构订单的备货进度。遇到缺货时，选择替代材料并确认后继续。</p>
        </div>
        <span class="stock-practice-badge">本地模拟</span>
      </header>

      <div class="stock-practice-meta">
        <span>订单：{{ snap.orderRef }}</span>
        <span>设备状态：<strong>{{ stateLabel }}</strong></span>
        <span>已完成 <strong>{{ snap.done }}</strong> / {{ snap.total }} 项</span>
        <progress :value="snap.done" :max="snap.total" aria-label="备货进度"></progress>
      </div>

      <table class="stock-practice-bom">
        <caption class="sr-only">物料清单与备货进度</caption>
        <thead><tr><th scope="col">料箱位</th><th scope="col">物料</th><th scope="col">数量</th><th scope="col">当前库存</th><th scope="col">状态</th></tr></thead>
        <tbody>
          <tr v-for="item in bomRows" :key="item.sku" :class="{ 'done-row': item.status === 'done' }">
            <td>{{ item.bin }}</td>
            <td>{{ item.name }}<small v-if="item.substitutedFor">替代自 {{ item.substitutedFor }}</small></td>
            <td>{{ item.requiredQty }}</td>
            <td>{{ snap.stockLevels[item.sku] }}</td>
            <td>{{ itemStatusLabel(item) }}</td>
          </tr>
        </tbody>
      </table>

      <div class="project-actions">
        <button type="button" class="project-button primary" :disabled="!canStart" @click="start">启动备货模拟</button>
        <button id="stock-practice-pick" type="button" class="project-button" :disabled="!canPick" @click="pick">取放下一项</button>
        <button type="button" class="project-button" :disabled="!canStop" @click="stop">停止备货</button>
        <button id="stock-practice-resume" type="button" class="project-button" :disabled="!canResume" @click="resume">恢复备货</button>
      </div>

      <p class="stock-practice-status" role="status" aria-live="polite">{{ message }}</p>
      <p v-if="error" class="stock-practice-error" role="alert">{{ error }}</p>

      <section v-if="showDecision" class="stock-practice-decision" data-testid="stock-practice-decision" aria-labelledby="stock-practice-decision-heading">
        <h4 id="stock-practice-decision-heading" tabindex="-1">缺货待人工决定</h4>
        <p class="stock-practice-shortage">缺货原因：{{ pendingDecision.missingName }}（{{ pendingDecision.missingSku }}）需要 {{ pendingDecision.requiredQty }} 件，当前库存 {{ pendingDecision.available }} 件，缺 {{ pendingDecision.requiredQty - pendingDecision.available }} 件。</p>
        <fieldset>
          <legend>可选替代材料</legend>
          <label v-for="alt in pendingDecision.alternatives" :key="alt.sku" class="stock-practice-alt">
            <input type="radio" name="stock-practice-alternative" :checked="chosenSku === alt.sku" @change="chooseAlternative(alt.sku)" />
            <span>{{ alt.name }}（库存 {{ alt.stock }}）<em v-if="alt.stock < pendingDecision.requiredQty">库存也不足</em></span>
          </label>
        </fieldset>
        <div class="project-actions">
          <button type="button" class="project-button primary" :disabled="!canConfirm" @click="confirmSubstitution">确认替代并继续备货</button>
          <button type="button" class="project-button" @click="agentChoose">让 Agent 代选（演示被拒）</button>
        </div>
        <p v-if="canConfirm" class="stock-practice-chosen">已选择 {{ pendingDecision.chosen.name }}，请确认后继续。</p>
      </section>

      <section v-if="finished" class="stock-practice-result" data-testid="stock-practice-result" aria-labelledby="stock-practice-result-heading">
        <h4 id="stock-practice-result-heading" tabindex="-1">备货结果</h4>
        <p>全部物料备货完成：{{ snap.done }} / {{ snap.total }} 项；终态后重复执行被拒，不会重复计入已完成项。</p>
        <p v-if="snap.substitutions.length">替代留痕：<template v-for="(sub, index) in snap.substitutions" :key="sub.from"><span>{{ sub.from }} → {{ sub.to }} ×{{ sub.qty }}</span><span v-if="index + 1 < snap.substitutions.length">；</span></template></p>
        <p v-else>本次运行没有发生替代。</p>
        <p class="stock-practice-stock">库存快照：<span v-for="entry in stockEntries" :key="entry[0]">{{ entry[0] }}：{{ entry[1] }} </span></p>
      </section>

      <section class="stock-practice-log" aria-labelledby="stock-practice-log-heading">
        <h4 id="stock-practice-log-heading">运行日志</h4>
        <ol v-if="logRowsReversed.length" reversed>
          <li v-for="event in logRowsReversed" :key="event.at + '-' + event.kind">{{ timeLabel(event.at) }} · {{ logLabels[event.kind] || event.kind }}：{{ event.detail }}</li>
        </ol>
        <p v-else>暂无记录。</p>
      </section>
    </section>
  `,
}
