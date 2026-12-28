import { useState } from 'react'
import { page } from 'vite-plus/test/browser'
import { render } from 'vitest-browser-react'
import { begin, record } from '../trace'
import { Split, Workspace } from '../workspace'

// Exercise the same production labels at desktop and phone widths.
vi.mock('react-i18next', async () => {
  const { createReactI18nextMock } = await import('@/test/i18n-mock')
  const { default: workflow } = await import('@/i18n/locales/zh-Hans/workflow.json')
  const { default: generator } = await import('@/i18n/locales/zh-Hans/workflow-generator.json')
  return createReactI18nextMock({ ...workflow, ...generator })
})

const examples = [
  {
    name: 'Excel 转 PDF 并上传到 Google Drive',
    label: 'Excel 文件',
    input: 'file',
    tasks: [
      { id: 'convert', goal: '将上传的 Excel 文件转换为 PDF', sources: ['input'] },
      {
        id: 'upload',
        goal: '将 PDF 上传到 Google Drive 的“我的云端硬盘”根目录，并返回文件链接',
        sources: ['convert'],
      },
    ],
    business_flow: {
      start: '上传 Excel 文件',
      outcome: '获得 Google Drive 上的 PDF 文件链接',
      stages: [
        {
          title: '转换为 PDF',
          description: '将收到的 Excel 文件转换为 PDF',
          tasks: ['convert'],
          paths: [],
        },
        {
          title: '保存到 Google Drive',
          description: '将 PDF 存入“我的云端硬盘”根目录并返回文件链接',
          tasks: ['upload'],
          paths: [],
        },
      ],
    },
  },
  {
    name: '售后退款建议',
    label: '售后申请与订单信息',
    input: 'paragraph',
    tasks: [
      { id: 'time', goal: '核查订单是否在七天内', sources: ['input'] },
      { id: 'seal', goal: '核查商品是否未拆封', sources: ['input'] },
      {
        id: 'recommend',
        goal: '向客服提供退款建议及依据：两项均满足时建议直接退款，否则建议主管复核；不执行退款',
        sources: ['time', 'seal'],
      },
    ],
    business_flow: {
      start: '客户提交售后申请',
      outcome: '客服获得附有依据的退款建议',
      stages: [
        {
          title: '核查退款条件',
          description: '同时核查订单是否在七天内及商品是否未拆封',
          tasks: ['time', 'seal'],
          paths: [],
        },
        {
          title: '向客服提供退款建议',
          description: '说明建议及依据，不执行退款',
          tasks: ['recommend'],
          paths: [
            { when: '订单在七天内且商品未拆封', action: '建议直接退款' },
            { when: '未能确认两项条件均满足', action: '建议主管复核' },
          ],
        },
      ],
    },
  },
]

function Studio({
  example,
  locate,
}: {
  example: (typeof examples)[number]
  locate: (id: string) => void
}) {
  const [view, setView] = useState('flow')
  const frame = { task: '', error: '', start_ms: 0, duration_ms: 5 }
  const plan = record(begin(example.name), { ...frame, stage: 'planner', detail: example })
  const fragments = example.tasks.reduce(
    (result, task) =>
      record(result, {
        ...frame,
        stage: 'fragment',
        task: task.id,
        detail: { dsl: { nodes: [{ title: `technical-${task.id}`, type: 'tool' }] } },
      }),
    plan,
  )
  const trace = record(fragments, {
    ...frame,
    stage: 'ids',
    detail: Object.fromEntries(example.tasks.map((task) => [task.id, [`node-${task.id}`]])),
  })
  return (
    <div className="flex h-screen flex-col">
      <Split
        width={360}
        onWidth={() => {}}
        left={<div className="p-4 text-sm">{example.name}</div>}
      >
        <Workspace
          trace={trace}
          view={view}
          onView={setView}
          onLocate={locate}
          debug={false}
          onCloseDebug={() => {}}
        >
          <div className="visible absolute inset-0 bg-background-default">Native canvas</div>
        </Workspace>
      </Split>
    </div>
  )
}

it('separates business actions from the mounted canvas even when a canvas child forces visibility', async () => {
  await page.viewport(1680, 880)
  const locate = vi.fn()
  const screen = await render(<Studio example={examples[0]!} locate={locate} />)
  const panel = screen.getByRole('tabpanel', { name: '业务流程' })
  const entry = panel.getByText('上传 Excel 文件')
  const output = panel.getByText('获得 Google Drive 上的 PDF 文件链接')
  await expect.element(entry).toBeVisible()
  const canvas = screen.getByText('Native canvas').element()
  expect(canvas.getBoundingClientRect().width).toBeGreaterThan(0)
  expect(canvas.checkVisibility({ opacityProperty: true })).toBe(false)
  expect(output.element().getBoundingClientRect().left).toBeGreaterThan(
    entry.element().getBoundingClientRect().right,
  )
  await panel.getByRole('button', { name: /保存到 Google Drive/ }).click()
  await panel.getByRole('button', { name: 'technical-upload' }).click()
  expect(locate).toHaveBeenCalledWith('node-upload')
  await screen.getByRole('tab', { name: 'Workflow' }).click()
  expect(canvas.checkVisibility({ opacityProperty: true })).toBe(true)
})

it('shows the business decision and alternatives without exposing the technical task list', async () => {
  await page.viewport(1320, 900)
  const screen = await render(<Studio example={examples[1]!} locate={vi.fn()} />)
  const panel = screen.getByRole('tabpanel', { name: '业务流程' })
  await expect.element(panel.getByText('建议直接退款')).toBeVisible()
  await expect.element(panel.getByText('建议主管复核')).toBeVisible()
  await expect.element(panel.getByText(/technical-/)).not.toBeInTheDocument()
  await page.viewport(390, 844)
  await expect.element(panel.getByText('客户提交售后申请')).toBeVisible()
  expect(panel.element().scrollWidth).toBeLessThanOrEqual(panel.element().clientWidth)
})
