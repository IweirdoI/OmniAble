import { ref } from 'vue'
import { NATIVE_PLAN_LIMIT, prepareNativePlan } from './native-order-batch.js'

export default {
  setup() {
    const templateFile = ref(null), csvFile = ref(null), plan = ref(null), error = ref(''), busy = ref(false)
    const choose = (kind, event) => {
      const file = event.target.files[0] || null
      if (kind === 'template') templateFile.value = file
      else csvFile.value = file
      plan.value = null; error.value = ''
    }
    const prepare = async () => {
      if (busy.value) return
      plan.value = null; error.value = ''; busy.value = true
      try {
        const template = templateFile.value, csv = csvFile.value
        if (!template || !csv) throw new Error('请先选择录制模板和 CSV。')
        if (template.size > NATIVE_PLAN_LIMIT || csv.size > NATIVE_PLAN_LIMIT) throw new Error('单份文件不能超过 128 KB。')
        plan.value = prepareNativePlan(JSON.parse(await template.text()), await csv.text())
      } catch (failure) { error.value = failure instanceof SyntaxError ? '录制模板不是有效的 JSON。' : failure.message }
      finally { busy.value = false }
    }
    const download = () => {
      if (!plan.value) return
      const url = URL.createObjectURL(new Blob([JSON.stringify(plan.value, null, 2)], { type: 'application/json' }))
      const link = document.createElement('a')
      link.href = url; link.download = 'native-order-batch.json'; link.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    }
    return { plan, error, busy, choose, prepare, download }
  },
  template: `
    <section class="project-detail" aria-labelledby="native-batch-heading" data-testid="native-batch-practice">
      <h2 id="native-batch-heading" tabindex="-1">Windows 原生批量录入练习</h2>
      <p>使用虚构订单。先在 Windows 合成表单录制模板，再选择模板和含 productName、quantity 两列的 CSV。</p>
      <form class="project-form" @submit.prevent="prepare">
        <label>录制模板（JSON）<input type="file" accept=".json" required :disabled="busy" @change="choose('template', $event)"></label>
        <label>虚构订单（CSV）<input type="file" accept=".csv" required :disabled="busy" @change="choose('csv', $event)"></label>
        <button class="project-button" type="submit" :disabled="busy">检查并预览批次</button>
      </form>
      <p v-if="error" role="alert">{{ error }}</p>
      <div v-if="plan">
        <p role="status">已检查 {{ plan.rows.length }} 行。目标为 Windows 合成订单表单。以下为前五行：</p>
        <ol><li v-for="row in plan.rows.slice(0, 5)" :key="row.rowId">{{ row.rowId }} · {{ row.values.productName }} × {{ row.values.quantity }}</li></ol>
        <button class="project-button" type="button" @click="download">下载本机批次</button>
      </div>
      <p>下载后，在仓库根目录的 Windows PowerShell 用下面的命令打开批次。将路径换成实际下载位置。每行在终端确认一次，并切到提示的合成窗口。</p>
      <p style="overflow-wrap:anywhere"><code>node scripts/native_order_batch.mjs "下载位置/native-order-batch.json"</code></p>
    </section>
  `,
}
