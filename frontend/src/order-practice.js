import { addFile, addProject, saveNote } from './project-library.js'
import sample from './order-practice-sample.json' with { type: 'json' }

export const orderPracticeId = sample.case_version
export const orderSourceName = sample.source.name
export const orderDraftName = sample.draft.name

function orderText(title, fields, amountLabel) {
  return `# 虚构练习 · ${title}\n\n订单：${sample.order_id}\n商品：${fields.product}\n数量：${fields.quantity} 件\n单价：${fields.unit_price_fen / 100} 元\n${amountLabel}：${fields.amount_fen / 100} 元\n`
}

export function createOrderPractice(projects) {
  const project = addProject(projects, '订单核验练习（虚构样例）', orderPracticeId)
  const source = addFile(project, {
    name: orderSourceName, folder: '练习资料',
    content: orderText('客户确认单', sample.source.fields, '确认金额'),
  })
  project.files.push(source)
  project.files.push(addFile(project, {
    name: orderDraftName, folder: '练习资料',
    content: orderText('待核验订单', sample.draft.fields, '金额') + '\n打开客户确认单，核对商品、数量、单价与金额，说明发现的差异和修改依据。',
  }))
  project.notes.push(saveNote(project, {
    title: '订单核验步骤', body: '先核对订单号，再逐项核对商品、数量、单价和金额。说明差异时指出客户确认单中的对应字段。',
    sourceId: source.id, sourceVersion: 1,
  }))
  return project
}
