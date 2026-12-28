import { useLayoutEffect, useState } from 'react'
import { useStoreApi } from 'reactflow'
import {
  createEdge,
  createNode,
  createTriggerNode,
} from '@/app/components/workflow/__tests__/fixtures'
import { renderWorkflowBrowserComponent } from '@/app/components/workflow/__tests__/workflow-browser-test-env'
import { BlockEnum } from '@/app/components/workflow/types'
import { createDeferred } from '@/test/deferred'
import { installFakeApi, route, sseResponse } from '@/test/fake-api'
import { Refine } from '../refine'
import { begin, mark } from '../trace'

const instruction = 'Archive each email before routing'
const plan = { event: 'plan', mode: 'workflow', description: 'Store incoming mail', nodes: [] }
function fixture() {
  const nodes = [
    createTriggerNode(BlockEnum.TriggerPlugin, { id: 'mail' }),
    createNode({ id: 'gate', data: { type: BlockEnum.IfElse, cases: [] } }),
    createNode({ id: 'end', data: { type: BlockEnum.End, outputs: [] } }),
  ]
  const edges = [
    createEdge({ type: 'custom', source: 'mail', target: 'gate', sourceHandle: 'source' }),
    createEdge({ type: 'custom', source: 'gate', target: 'end', sourceHandle: 'false' }),
  ]
  const write = createNode({
    id: 'write',
    data: {
      type: BlockEnum.HttpRequest,
      title: 'Store email',
      url: 'https://kb.example.org/datasets/{{#env.DATASET_ID#}}',
      headers: 'Authorization: Bearer {{#env.API_KEY#}}',
    },
  })
  const graph = {
    nodes: [...nodes, write],
    edges: [
      edges[1],
      createEdge({ type: 'custom', source: 'mail', target: 'write' }),
      createEdge({ type: 'custom', source: 'write', target: 'gate' }),
    ],
    viewport: { x: 0, y: 0, zoom: 1 },
  }
  return { nodes, edges, graph }
}

async function setup(events: Iterable<unknown> | AsyncIterable<unknown>) {
  const requests: unknown[] = []
  const api = installFakeApi({
    routes: [
      route('POST', 'console', '/workflow-generate/stream', ({ body }) => {
        requests.push(body)
        return sseResponse(events)
      }),
    ],
  })
  onTestFinished(api)
  const { nodes, edges } = fixture()
  const showWorkflow = vi.fn()
  const save = vi.fn(async () => ({ hash: 'saved', updatedAt: 2 }))
  function Studio() {
    const flow = useStoreApi()
    useLayoutEffect(() => {
      flow.getState().setNodes(nodes)
      flow.getState().setEdges(edges)
    }, [flow])
    const [trace, setTrace] = useState(() =>
      mark(begin('Sort mail'), 'resolve', true, '', { provider: 'provider', name: 'model' }),
    )
    return (
      <div className="flex h-screen w-96 flex-col">
        <Refine trace={trace} enabled commit={setTrace} showWorkflow={showWorkflow} />
      </div>
    )
  }
  const screen = await renderWorkflowBrowserComponent(<Studio />, {
    historyStore: { nodes, edges },
    hooksStoreProps: { doSyncWorkflowDraft: save },
  })
  await screen.getByRole('textbox').fill(instruction)
  await screen.getByRole('button', { name: /operation.send/ }).click()
  return { screen, requests, save, showWorkflow }
}

it('streams an edit, preserves branch handles and checks the draft environment before applying', async () => {
  const planned = createDeferred()
  const built = createDeferred()
  async function* events() {
    await planned.promise
    yield plan
    await built.promise
    yield { event: 'result', graph: fixture().graph, message: 'Added the archive step' }
  }
  const { screen, requests, save, showWorkflow } = await setup(events())
  await expect.element(screen.getByRole('log').getByText(instruction)).toBeVisible()
  await expect.element(screen.getByRole('status')).toMatchTextContent(/phases.planning/)
  planned.resolve()
  await expect.element(screen.getByRole('status')).toMatchTextContent(/phases.building/)
  expect(requests).toMatchObject([
    {
      instruction,
      current_graph: { edges: [{ sourceHandle: 'source' }, { sourceHandle: 'false' }] },
    },
  ])
  built.resolve()
  const apply = screen.getByRole('button', { name: /studioApply/ })
  await expect.element(apply).toBeDisabled()
  await expect.element(screen.getByText(/kb.example.org/)).toBeVisible()
  await expect.element(screen.getByText(/API_KEY/)).toBeVisible()
  await screen.getByRole('button', { name: /common.configure$/ }).click()
  expect(showWorkflow).toHaveBeenCalled()
  expect(screen.store.getState().showEnvPanel).toBe(true)
  expect(save).not.toHaveBeenCalled()
  screen.store.getState().setEnvironmentVariables(
    ['DATASET_ID', 'API_KEY'].map((name) => ({
      name,
      id: name,
      value_type: 'secret',
      value: 'hidden',
      description: '',
    })),
  )
  await expect.element(apply).toBeEnabled()
  await apply.click()
  await expect.element(screen.getByRole('textbox')).toHaveValue('')
  await expect.element(screen.getByRole('log')).toMatchTextContent(/autoSaved/)
  expect(save).toHaveBeenCalledTimes(1)
})

it('uses the validation diagnostics instead of the planner description and restores the instruction', async () => {
  const { screen, save } = await setup([
    plan,
    {
      event: 'result',
      graph: fixture().graph,
      message: 'An optimistic summary',
      error: 'validation failed',
      errors: [{ code: 'INVALID_HTTP_BODY', node_id: 'write', detail: 'Body needs one item' }],
    },
  ])
  const alert = screen.getByRole('alert')
  await expect.element(alert).toMatchTextContent(/Body needs one item/)
  await expect.element(alert).not.toMatchTextContent(/optimistic/)
  await expect.element(screen.getByRole('textbox')).toHaveValue(instruction)
  expect(save).not.toHaveBeenCalled()
})

it('allows cancellation during planning and ignores a late result', async () => {
  const done = createDeferred()
  async function* events() {
    await done.promise
    yield { event: 'result', graph: fixture().graph }
  }
  const { screen, save, requests } = await setup(events())
  await screen.getByRole('button', { name: /operation.cancel/ }).click()
  done.resolve()
  expect(requests).toHaveLength(1)
  await expect.element(screen.getByRole('textbox')).toHaveValue(instruction)
  await expect.element(screen.getByRole('button', { name: /operation.send/ })).toBeEnabled()
  await expect.element(screen.getByRole('alert')).not.toBeInTheDocument()
  expect(save).not.toHaveBeenCalled()
})

it('restores an editable draft when the stream ends without a result', async () => {
  const { screen, save } = await setup([plan])
  await expect.element(screen.getByRole('alert')).toMatchTextContent(/generateFailed/)
  await expect.element(screen.getByRole('textbox')).toHaveValue(instruction)
  expect(save).not.toHaveBeenCalled()
})
