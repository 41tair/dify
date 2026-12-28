import { describeFlow } from '../business-flow'
import { businessSteps } from '../plan'
import { begin, record } from '../trace'

const labels = { input: 'Input', output: 'Output', link: 'Link' }
const frame = { task: '', error: '', start_ms: 0, duration_ms: 5 }
const tasks = [
  { id: 'invoice', goal: 'Read invoice_total', sources: ['input'] },
  { id: 'terms', goal: 'Read terms', sources: ['input'] },
  { id: 'compare', goal: 'Compare', sources: ['invoice', 'terms'] },
]
const plan = record(begin('Check invoice'), {
  ...frame,
  stage: 'planner',
  detail: {
    tasks,
    input: 'file',
    business_flow: {
      start: 'Receive invoice',
      stages: [
        { title: 'Check amount', tasks: ['invoice'] },
        { title: 'Check contract', tasks: ['terms'] },
        {
          title: 'Decide payment',
          tasks: ['compare'],
          paths: [
            { when: 'Match', action: 'Recommend payment' },
            { when: 'Mismatch', action: 'Recommend review' },
          ],
        },
      ],
      outcome: 'Payment recommendation',
    },
  },
})

it('joins parallel business activities and shows alternatives under the decision', () => {
  const { rows } = describeFlow(plan, businessSteps(plan), labels)
  expect(rows.map((row) => row.map((item) => item.title))).toEqual([
    ['Receive invoice'],
    ['Check amount', 'Check contract'],
    ['Decide payment'],
    ['Recommend payment', 'Recommend review'],
    ['Payment recommendation'],
  ])
  expect(rows[2]?.[0]?.sources).toEqual(rows[1]?.map((item) => item.id))
  expect(rows[4]?.[0]?.sources).toEqual(rows[3]?.map((item) => item.id))
})

it('does not promise an outcome while awaiting a clarification', () => {
  const { rows } = describeFlow(
    { ...plan, question: 'Which contract?' },
    businessSteps(plan),
    labels,
  )
  expect(rows.flat().some((item) => item.kind === 'end')).toBe(false)
})

it('uses the live order if an edit reverses a dependency', () => {
  const [invoice, terms, compare] = businessSteps(plan)
  const steps = [terms!, { ...compare!, sources: ['terms'] }, { ...invoice!, sources: ['compare'] }]
  const { rows } = describeFlow(plan, steps, labels)
  expect(rows.flat().map((item) => item.title)).toEqual([
    'Input',
    'Read terms',
    'Compare',
    'Read invoice_total',
  ])
})

it('keeps business fields in old traces while removing the tool invocation', () => {
  const old = record(begin('转换文件'), {
    ...frame,
    stage: 'planner',
    detail: {
      tasks: [
        { id: 'pdf', goal: '用 office_to_pdf 将上传的 Excel 转换成 PDF', sources: ['input'] },
      ],
      label: '订单明细',
      input: 'file',
    },
  })
  expect(
    describeFlow(old, businessSteps(old), labels)
      .rows.flat()
      .map((item) => item.title),
  ).toEqual(['订单明细', '将上传的 Excel 转换成 PDF'])
})
