import { act } from 'react'
import { hydrateRoot } from 'react-dom/client'
import { renderToReadableStream } from 'react-dom/server.browser'
import { page } from 'vite-plus/test/browser'
import { render } from 'vitest-browser-react'
import { createConsoleQueryWrapper } from '@/test/console/query-data'
import { QueryClientTestProvider } from '@/test/console/query-provider'
import { createDeferred } from '@/test/deferred'
import { installFakeApi, route, sseResponse } from '@/test/fake-api'
import { createAppDetailFixture } from '@/test/fixtures/app'
import { createTestNavigation } from '@/test/next-navigation'
import Composer from '../composer'
import { begin, historyFor, useTraceHistory } from '../trace'

async function renderComposer() {
  const { queryClient } = createConsoleQueryWrapper({
    accountProfile: { id: 'author' },
    currentWorkspace: { id: 'workspace' },
    workspacePermissionKeys: ['app.create_and_management'],
    systemFeatures: { rbac_enabled: true },
  })
  const { NavigationProvider, router } = createTestNavigation({ url: '/apps/new-workflow' })
  const screen = await render(
    <NavigationProvider>
      <QueryClientTestProvider queryClient={queryClient}>
        <div className="flex h-screen flex-col">
          <Composer />
        </div>
      </QueryClientTestProvider>
    </NavigationProvider>,
  )
  return { screen, router }
}

it('hydrates before restoring tracing from a previous visit in this tab', async () => {
  function History() {
    const history = useTraceHistory('workspace:hydration')
    return history.length ? <button type="button">{history[0]?.instruction}</button> : null
  }
  const view = <History />
  const stream = await renderToReadableStream(view)
  await stream.allReady
  const container = document.createElement('div')
  container.innerHTML = await new Response(stream).text()
  document.body.append(container)
  const key = 'wf-fragments:workspace:hydration'
  sessionStorage.setItem(key, JSON.stringify([begin('Earlier generation')]))
  const onRecoverableError = vi.fn()
  const root = await act(async () => hydrateRoot(container, view, { onRecoverableError }))
  try {
    await expect.element(page.getByRole('button', { name: 'Earlier generation' })).toBeVisible()
    expect(onRecoverableError).not.toHaveBeenCalled()
  } finally {
    act(() => root.unmount())
    container.remove()
    sessionStorage.removeItem(key)
  }
})

it.each([
  {
    error: 'ValidationError',
    detail: { issues: [{ loc: ['nodes', 0, 'filter', 'condition'], msg: 'Field required' }] },
    issue: 'nodes.0.filter.condition · Field required',
  },
  {
    error: 'InvalidFragmentError',
    detail: { issue: 'Missing tool parameters: channel' },
    issue: 'Missing tool parameters: channel',
  },
])('shows the task and final diagnostic after $error', async ({ error, detail, issue }) => {
  const frame = {
    event: 'plan',
    stage: 'server',
    task: '',
    start_ms: 0,
    duration_ms: 1,
    detail: {},
    error: '',
  }
  const task = { id: 'notify', goal: 'Notify team', sources: ['input'] }
  const api = installFakeApi({
    routes: [
      route('POST', 'console', '/workflow-generate/fragments', () =>
        sseResponse([
          { ...frame, duration_ms: null },
          { ...frame, stage: 'validate', error, detail: { issue: 'Earlier attempt' } },
          { ...frame, stage: 'planner', detail: { tasks: [task] } },
          {
            ...frame,
            stage: 'fragment',
            task: task.id,
            error,
            detail: { goal: task.goal, ...detail },
          },
          { ...frame, event: 'result', error },
        ]),
      ),
    ],
  })
  onTestFinished(api)
  const { screen } = await renderComposer()
  await screen.getByRole('textbox').fill('Sort emails')
  await screen.getByRole('button', { name: /generate$/i }).click()
  await expect.element(screen.getByRole('alert')).toMatchTextContent(`Notify team · ${issue}`)
  await screen.getByRole('tab', { name: /modes.workflow$/ }).click()
  const step = screen.getByRole('tabpanel').getByRole('listitem')
  await expect.element(step).toMatchTextContent(issue)
  await expect.element(step).not.toMatchTextContent(error)
})

it('directs the user to configure a model when resolution fails and preserves the instruction', async () => {
  const frame = {
    stage: 'resolve',
    task: '',
    start_ms: 0,
    duration_ms: 1,
    error: 'ProviderTokenNotInitError',
    detail: {},
  }
  const api = installFakeApi({
    routes: [
      route('POST', 'console', '/workflow-generate/fragments', () =>
        sseResponse([
          { ...frame, event: 'plan', error: '', duration_ms: null },
          { ...frame, event: 'plan' },
          { ...frame, event: 'result', stage: 'server' },
        ]),
      ),
    ],
  })
  onTestFinished(api)
  const { screen } = await renderComposer()
  const instruction = screen.getByRole('textbox')
  await instruction.fill('Summarize tickets')
  await screen.getByRole('button', { name: /generate$/i }).click()
  await expect
    .element(screen.getByRole('alert'))
    .toHaveTextContent('modelProvider.modelProvider.noneConfigured')
  await expect.element(instruction).toHaveValue('Summarize tickets')
})

it('keeps the Workflow tab live through validation repair and previews the same nodes saved to the draft', async () => {
  const repaired = createDeferred()
  const frame = {
    event: 'plan',
    stage: 'server',
    task: '',
    start_ms: 0,
    duration_ms: 1,
    error: '',
    detail: {},
  }
  const graph = {
    nodes: [
      {
        id: '1',
        type: 'custom',
        data: { type: 'start', title: 'Ticket input', variables: [] },
        position: { x: 0, y: 0 },
      },
      {
        id: '2',
        type: 'custom',
        data: { type: 'llm', title: 'Summarize tickets' },
        position: { x: 300, y: 0 },
      },
      {
        id: '3',
        type: 'custom',
        data: { type: 'end', title: 'Summary output', outputs: [] },
        position: { x: 600, y: 0 },
      },
    ],
    edges: [
      {
        id: '1-2',
        type: 'custom',
        source: '1',
        target: '2',
        sourceHandle: 'source',
        targetHandle: 'target',
        data: { sourceType: 'start', targetType: 'llm' },
      },
      {
        id: '2-3',
        type: 'custom',
        source: '2',
        target: '3',
        sourceHandle: 'source',
        targetHandle: 'target',
        data: { sourceType: 'llm', targetType: 'end' },
      },
    ],
    viewport: { x: 0, y: 0, zoom: 1 },
  }
  async function* generate() {
    yield { ...frame, duration_ms: null }
    yield { ...frame, stage: 'planner', duration_ms: null }
    yield { ...frame, stage: 'validate', error: 'ValidationError' }
    yield { ...frame, stage: 'repair', duration_ms: null, detail: { attempt: 1 } }
    await repaired.promise
    yield { ...frame, stage: 'repair', detail: { attempt: 1 } }
    yield {
      ...frame,
      stage: 'planner',
      detail: { tasks: [{ id: 'summary', goal: 'Write a summary', sources: ['input'] }] },
    }
    yield { ...frame, event: 'result', graph, app_name: 'Report' }
  }
  const api = installFakeApi({
    routes: [
      route('POST', 'console', '/workflow-generate/fragments', () => sseResponse(generate())),
    ],
    console: {
      apps: {
        post: () =>
          createAppDetailFixture({
            id: '00000000-0000-4000-8000-0000000000ab',
            mode: 'workflow',
            permission_keys: ['app.acl.edit'],
          }),
        byAppId: {
          workflows: {
            draft: { post: () => ({ result: 'success', hash: 'saved', updated_at: 1 }) },
          },
        },
      },
    },
  })
  onTestFinished(api)
  const { screen, router } = await renderComposer()
  await screen.getByRole('textbox').fill('Generate ticket report')
  await screen.getByRole('button', { name: /generate$/i }).click()
  await screen.getByRole('tab', { name: /modes.workflow$/ }).click()
  const panel = screen.getByRole('tabpanel')
  await expect.element(panel.getByText(/retrying$/)).toBeVisible()
  expect(api.console.apps.post).not.toHaveBeenCalled()
  repaired.resolve()
  await expect.element(panel.getByText('Summarize tickets')).toBeVisible()
  await expect.element(panel.getByText('Summary output')).toBeVisible()
  await expect.poll(() => router.push.mock.calls.length).toBe(1)
  expect(api.console.apps.byAppId.workflows.draft.post).toHaveBeenCalledWith(
    expect.objectContaining({ body: expect.objectContaining({ graph }) }),
  )
})

it.each(['ValidationError', 'empty graph'])(
  'keeps the instruction editable without creating an app after %s',
  async (problem) => {
    const frame = { stage: 'server', task: '', start_ms: 0, duration_ms: 1, detail: {}, error: '' }
    const api = installFakeApi({
      routes: [
        route('POST', 'console', '/workflow-generate/fragments', () =>
          sseResponse([
            { ...frame, event: 'plan', duration_ms: null },
            problem === 'ValidationError'
              ? { ...frame, event: 'result', error: problem }
              : {
                  ...frame,
                  event: 'result',
                  graph: { nodes: [], edges: [], viewport: { x: 0, y: 0, zoom: 1 } },
                },
          ]),
        ),
      ],
      console: { apps: { post: () => createAppDetailFixture({ mode: 'workflow' }) } },
    })
    onTestFinished(api)
    const { screen, router } = await renderComposer()
    const instruction = screen.getByRole('textbox')
    await instruction.fill('Review the report')
    await screen.getByRole('button', { name: /generate$/i }).click()
    await expect.element(screen.getByRole('alert')).toMatchTextContent(/validationFailed/)
    await screen.getByRole('tab', { name: /modes.workflow$/ }).click()
    await expect.element(screen.getByRole('tabpanel').getByText(/validationFailed/)).toBeVisible()
    await expect.element(instruction).toHaveValue('Review the report')
    expect(api.console.apps.post).not.toHaveBeenCalled()
    expect(router.push).not.toHaveBeenCalled()
  },
)

it('accepts successive business choices in one click each and saves one trace without requiring typing', async () => {
  const frame = {
    stage: 'server',
    task: '',
    start_ms: 0,
    duration_ms: 1,
    error: '',
    detail: {},
    event: 'result',
  }
  const graph = {
    nodes: [
      {
        id: '1',
        type: 'custom',
        data: { type: 'start', title: 'Start', variables: [] },
        position: { x: 0, y: 0 },
      },
    ],
    edges: [],
    viewport: { x: 0, y: 0, zoom: 1 },
  }
  const api = installFakeApi({
    routes: [
      route('POST', 'console', '/workflow-generate/fragments', ({ body }) =>
        sseResponse([
          { ...frame, event: 'plan', duration_ms: null },
          JSON.stringify(body).includes('Yesterday')
            ? { ...frame, graph, app_name: 'Report' }
            : JSON.stringify(body).includes('priority')
              ? { ...frame, question: 'What date?', options: ['Today', 'Yesterday', 'Last week'] }
              : {
                  ...frame,
                  question: 'Which tickets?',
                  options: ['High priority', 'Open tickets', 'All tickets'],
                },
        ]),
      ),
    ],
    console: {
      apps: {
        post: () =>
          createAppDetailFixture({
            id: '00000000-0000-4000-8000-0000000000ab',
            mode: 'workflow',
            permission_keys: ['app.acl.edit'],
          }),
        byAppId: {
          workflows: {
            draft: { post: () => ({ result: 'success', hash: 'saved', updated_at: 1 }) },
          },
        },
      },
    },
  })
  onTestFinished(api)
  const { screen, router } = await renderComposer()
  const submit = screen.getByRole('button', { name: /generate$/i })
  await screen.getByRole('textbox').fill('Summarize tickets')
  await submit.click()
  const answer = screen.getByRole('group', { name: 'Which tickets?' })
  await expect.element(screen.getByRole('textbox')).not.toBeInTheDocument()
  await expect.element(answer).toBeVisible()
  expect(api.console.apps.post).not.toHaveBeenCalled()
  const log = screen.getByRole('log')
  await expect.element(log.getByText('Summarize tickets')).toBeVisible()
  await expect.element(log.getByText('Which tickets?')).toBeVisible()
  const request = log.getByText('Summarize tickets').element().getBoundingClientRect()
  const question = log.getByText('Which tickets?').element().getBoundingClientRect()
  expect(question.top).toBeGreaterThanOrEqual(request.bottom)
  expect(answer.element().getBoundingClientRect().top).toBeGreaterThanOrEqual(question.bottom)
  await expect.element(screen.getByRole('complementary')).not.toBeInTheDocument()
  await expect.element(answer.getByRole('button', { name: 'B Open tickets' })).toBeVisible()
  await expect.element(answer.getByRole('button', { name: 'C All tickets' })).toBeVisible()
  await answer.getByRole('button', { name: 'A High priority' }).click()
  await expect.element(log.getByText('What date?')).toBeVisible()
  await expect.element(log.getByText('High priority')).toBeVisible()
  await expect.element(log.getByText('Summarize tickets')).toBeVisible()
  expect(api.console.apps.post).not.toHaveBeenCalled()
  await expect.element(screen.getByRole('textbox')).not.toBeInTheDocument()
  await screen.getByRole('button', { name: /^D .*customAnswer$/ }).click()
  await expect.element(screen.getByRole('textbox', { name: 'What date?' })).toBeVisible()
  await screen
    .getByRole('button', { name: /operation.back/ })
    .last()
    .click()
  await screen.getByRole('button', { name: 'B Yesterday' }).click()
  await expect
    .poll(() => router.push.mock.calls[0]?.[0])
    .toBe('/app/00000000-0000-4000-8000-0000000000ab/workflow')
  expect(api.console.apps.byAppId.workflows.draft.post).toHaveBeenCalledWith(
    expect.objectContaining({ body: expect.objectContaining({ graph }) }),
  )
  const trace = historyFor('workspace:author')[0]
  expect(trace?.instruction).toBe(
    'Summarize tickets\nWhich tickets?\nHigh priority\nWhat date?\nYesterday',
  )
  expect(
    trace?.spans.filter((span) => span.stage === 'clarification').map((span) => span.detail.answer),
  ).toEqual(['High priority', 'Yesterday'])
  expect(trace?.appId).toBe('00000000-0000-4000-8000-0000000000ab')
  expect(trace?.spans.map((s) => s.stage)).toEqual(
    expect.arrayContaining(['clarification', 'create', 'draft', 'load']),
  )
})

it('lets the user correct the suggested answers and sends only their own reply with the conversation', async () => {
  const requests: unknown[] = []
  const question = 'Which orders qualify?'
  const correction = 'Only unopened items purchased in the last 14 days'
  const api = installFakeApi({
    routes: [
      route('POST', 'console', '/workflow-generate/fragments', ({ body }) => {
        requests.push(body)
        return sseResponse([
          {
            stage: 'server',
            task: '',
            start_ms: 0,
            duration_ms: 1,
            error: '',
            detail: {},
            event: 'result',
            question: requests.length === 1 ? question : 'Who approves refunds?',
            options:
              requests.length === 1
                ? ['All', 'Last week', 'Last month']
                : ['Sales', 'Support', 'Finance'],
          },
        ])
      }),
    ],
  })
  onTestFinished(api)
  const { screen } = await renderComposer()
  await screen.getByRole('textbox').fill('Handle refunds')
  await screen.getByRole('button', { name: /generate$/i }).click()
  const options = screen.getByRole('group', { name: question })
  const custom = options.getByRole('button', { name: /^D .*customAnswer$/ })
  await custom.click()
  const input = screen.getByRole('textbox', { name: question })
  await expect.element(input).toHaveFocus()
  await input.fill(correction)
  await screen
    .getByRole('button', { name: /operation.back/ })
    .last()
    .click()
  await custom.click()
  await expect.element(input).toHaveValue(correction)
  await screen.getByRole('button', { name: /operation.send/ }).click()
  await expect.element(screen.getByRole('group', { name: 'Who approves refunds?' })).toBeVisible()
  await expect.element(screen.getByRole('log').getByText(correction)).toBeVisible()
  expect(requests).toEqual([
    { instruction: 'Handle refunds' },
    { instruction: `Handle refunds\n${question}\n${correction}` },
  ])
  expect(
    historyFor('workspace:author')[0]?.spans.find((s) => s.stage === 'clarification')?.detail
      .answer,
  ).toBe(correction)
})

it('keeps completed nodes visible while answering and after a rejected follow-up plan', async () => {
  const frame = {
    event: 'plan',
    stage: 'server',
    task: '',
    start_ms: 0,
    duration_ms: 1,
    detail: {},
    error: '',
  }
  const tasks = [
    { id: 'extract', goal: 'Read each receipt', sources: ['input'] },
    { id: 'report', goal: 'Group spending by month', sources: ['extract'] },
  ]
  const api = installFakeApi({
    routes: [
      route('POST', 'console', '/workflow-generate/fragments', ({ body }) => {
        if (JSON.stringify(body).includes('original currency'))
          return sseResponse([
            { ...frame, duration_ms: null },
            { ...frame, stage: 'planner', error: 'ValidationError' },
            { ...frame, event: 'result', error: 'ValidationError' },
          ])
        return sseResponse([
          { ...frame, duration_ms: null },
          {
            ...frame,
            stage: 'planner',
            detail: {
              tasks,
              name: 'Expenses',
              question: 'Choose a currency',
              options: ['EUR', 'GBP', 'USD'],
            },
          },
          {
            ...frame,
            stage: 'fragment',
            task: 'extract',
            detail: { dsl: { nodes: [{ title: 'Read receipt', type: 'document-extractor' }] } },
          },
          {
            ...frame,
            event: 'result',
            question: 'Choose a currency',
            options: ['EUR', 'GBP', 'USD'],
          },
        ])
      }),
    ],
  })
  onTestFinished(api)
  const { screen } = await renderComposer()
  await screen.getByRole('textbox').fill('Analyse my expenses')
  await screen.getByRole('button', { name: /generate$/i }).click()
  const flow = screen.getByRole('tab', { name: /Generator.flow$/ })
  await expect.element(flow).toHaveAttribute('aria-selected', 'true')
  await expect
    .element(screen.getByRole('tabpanel').getByText('Group spending by month'))
    .toBeVisible()
  await screen.getByRole('button', { name: /^D .*customAnswer$/ }).click()
  const draft = screen.getByRole('textbox', { name: 'Choose a currency' })
  expect(
    historyFor('workspace:author')[0]?.spans.filter((s) => s.stage === 'clarification'),
  ).toHaveLength(1)
  await draft.fill('Use the original currency')
  await screen.getByRole('tab', { name: /modes.workflow$/ }).click()
  await expect
    .element(screen.getByRole('tabpanel').getByText(/Read receipt · document-extractor/))
    .toBeVisible()
  await screen.getByRole('tab', { name: /Generator.results$/ }).click()
  await expect.element(screen.getByRole('tabpanel').getByText('Choose a currency')).toBeVisible()
  await flow.click()
  await expect.element(draft).toHaveValue('Use the original currency')
  await screen.getByRole('button', { name: /tracing$/ }).click()
  await expect
    .element(screen.getByRole('complementary').getByText(/trace.clarification$/))
    .toBeVisible()
  await screen.getByRole('button', { name: /operation.close/ }).click()
  await screen.getByRole('tab', { name: /modes.workflow$/ }).click()
  await screen.getByRole('button', { name: /operation.send/ }).click()
  await expect.element(screen.getByRole('alert')).toMatchTextContent(/validationFailed/)
  await expect.element(draft).toHaveValue('Use the original currency')
  const panel = screen.getByRole('tabpanel')
  await expect.element(panel.getByText(/runHistory$/)).toBeVisible()
  await expect.element(panel.getByText(/Read receipt · document-extractor/)).toBeVisible()
})

it('accepts an early answer during generation and closes an abandoned follow-up without inventing a reply', async () => {
  const finish = createDeferred()
  const frame = {
    stage: 'server',
    task: '',
    event: 'plan',
    start_ms: 0,
    duration_ms: 1,
    detail: {},
    error: '',
  }
  const first = { question: 'Which report?', options: ['Costs', 'Revenue', 'Both'] }
  async function* early() {
    yield { ...frame, duration_ms: null }
    yield { ...frame, stage: 'planner', detail: first }
    yield { ...frame, stage: 'fragment', task: 'read', duration_ms: null }
    await finish.promise
    yield { ...frame, event: 'result', ...first }
  }
  const api = installFakeApi({
    console: { apps: { post: () => createAppDetailFixture({ mode: 'workflow' }) } },
    routes: [
      route('POST', 'console', '/workflow-generate/fragments', ({ body }) =>
        JSON.stringify(body).includes('Revenue')
          ? sseResponse([
              { ...frame, duration_ms: null },
              {
                ...frame,
                event: 'result',
                question: 'Which region?',
                options: ['East', 'West', 'All'],
              },
            ])
          : sseResponse(early()),
      ),
    ],
  })
  onTestFinished(api)
  const { screen } = await renderComposer()
  await screen.getByRole('textbox').fill('Create a report')
  await screen.getByRole('button', { name: /generate$/i }).click()
  await screen.getByRole('button', { name: 'B Revenue' }).click()
  await expect.element(screen.getByRole('group', { name: 'Which region?' })).toBeVisible()
  finish.resolve()
  await screen.unmount()
  const trace = historyFor('workspace:author')[0]!
  const waits = trace.spans.filter((s) => s.stage === 'clarification')
  expect(waits.map((s) => s.detail.answer)).toEqual(['Revenue', undefined])
  expect(waits.every((s) => s.duration_ms !== null)).toBe(true)
  expect(trace.spans.every((s) => s.duration_ms !== null)).toBe(true)
  expect(api.console.apps.post).not.toHaveBeenCalled()
})
