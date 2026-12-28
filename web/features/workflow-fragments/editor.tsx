import type { ReactNode } from 'react'
import type { Trace } from './trace'
import { Button } from '@langgenius/dify-ui/button'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useStore as useFlowStore, useNodesInitialized, useReactFlow } from 'reactflow'
import { useHooksStore } from '@/app/components/workflow/hooks-store/store'
import { useCollaborativeWorkflow } from '@/app/components/workflow/hooks/use-collaborative-workflow'
import { useWorkflowStartRun } from '@/app/components/workflow/hooks/use-workflow-start-run'
import { useStore, useWorkflowStore } from '@/app/components/workflow/store/workflow'
import { WorkflowRunningStatus as Status } from '@/app/components/workflow/types'
import { businessSteps } from './plan'
import { Refine } from './refine'
import { mark, save, useTraceHistory } from './trace'
import { Split, Workspace } from './workspace'

type EditorProps = { scope: string; appId: string; ready: boolean; children: ReactNode }

export function FragmentEditor(props: EditorProps) {
  const initial = useTraceHistory(props.scope).find((trace) => trace.appId === props.appId)
  if (!initial) return props.children
  return <Studio {...props} initial={initial} />
}

function Studio({ initial, scope, ready, children }: EditorProps & { initial: Trace }) {
  const { t } = useTranslation(['workflow', 'workflowGenerator', 'runLog'])
  const [trace, setTrace] = useState(initial)
  const traceRef = useRef(initial)
  const [view, setView] = useState(initial.view ?? 'flow')
  const [debug, setDebug] = useState(false)
  const [width, setWidth] = useState(initial.width ?? 392)
  const initialized = useNodesInitialized()
  const store = useWorkflowStore()
  const preview = useStore((s) => s.showDebugAndPreviewPanel)
  const runs = useStore((s) => s.workflowRunningData?.tracing)
  const canRun = useHooksStore((s) => s.accessControl.canRun)
  const { handleWorkflowStartRunInWorkflow } = useWorkflowStartRun()
  const flow = useReactFlow()
  const graph = useCollaborativeWorkflow()
  const nodes = useFlowStore(
    (s) => s.getNodes(),
    (a, b) =>
      a.length === b.length &&
      a.every(
        (n, i) =>
          n.id === b[i]?.id &&
          n.data.title === b[i]?.data.title &&
          n.data.type === b[i]?.data.type &&
          n.data.selected === b[i]?.data.selected,
      ),
  )
  const edges = useFlowStore((s) => s.edges)
  const steps = businessSteps(
    trace,
    initialized
      ? nodes.map((n) => ({ id: n.id, title: n.data.title, type: n.data.type }))
      : undefined,
    edges,
  )
  const commit = useCallback(
    (change: (current: Trace) => Trace) => {
      const next = change(traceRef.current)
      traceRef.current = next
      setTrace(next)
      save(scope, next)
    },
    [scope],
  )

  useEffect(() => {
    const open = (stage: string) =>
      traceRef.current.spans.some((s) => s.stage === stage && s.duration_ms === null)
    if (open('load')) commit((current) => mark(mark(current, 'load', true), 'canvas'))
    let frame = 0
    if (ready && initialized && open('canvas')) {
      frame = requestAnimationFrame(() => {
        if (open('canvas')) commit((current) => mark(mark(current, 'canvas', true), 'await_test'))
      })
    }
    const unsubscribe = store.subscribe((state, prev) => {
      if (state.showDebugAndPreviewPanel && !prev.showDebugAndPreviewPanel) setView('results')
      const status = state.workflowRunningData?.result.status
      if (status === prev.workflowRunningData?.result.status) return
      if (status === Status.Running && !open('test')) {
        commit((current) =>
          mark(open('await_test') ? mark(current, 'await_test', true) : current, 'test'),
        )
      }
      if (
        open('test') &&
        status !== Status.Running &&
        status !== Status.Paused &&
        status !== Status.Waiting
      ) {
        commit((current) =>
          status === Status.Succeeded
            ? mark(current, 'test', true)
            : mark(mark(current, 'test', true, status ?? Status.Stopped), 'await_test'),
        )
      }
    })
    return () => {
      cancelAnimationFrame(frame)
      unsubscribe()
    }
  }, [commit, initialized, ready, store])

  function locate(id: string) {
    const { nodes, setNodes } = graph.getState()
    if (!nodes.some((node) => node.id === id)) return
    setNodes(
      nodes.map((n) => ({
        ...n,
        selected: n.id === id,
        data: { ...n.data, selected: n.id === id },
      })),
      false,
    )
    setView('workflow')
    void flow.fitView({ nodes: [{ id }], padding: 0.6, maxZoom: 1 })
  }
  const action = canRun && (
    <Button
      size="sm"
      variant="primary"
      disabled={!initialized || !ready}
      onClick={() => {
        setView('results')
        if (!preview) handleWorkflowStartRunInWorkflow()
      }}
    >
      <span aria-hidden className="i-ri-play-line size-4" />
      {t(($) => $['common.run'])}
    </Button>
  )
  const left = (
    <>
      <div className="flex h-12 shrink-0 items-center gap-2 border-b border-divider-subtle bg-background-default px-4 max-lg:h-10">
        <h2 className="min-w-0 flex-1 truncate system-md-semibold text-text-primary">
          {t(($) => $['workflowGenerator.modes.workflow'], { ns: 'workflowGenerator' })}
        </h2>
        <Button
          size="sm"
          variant={debug ? 'secondary' : 'ghost'}
          aria-expanded={debug}
          onClick={() => setDebug(!debug)}
        >
          <span className="i-ri-pulse-line size-4" aria-hidden />
          {t(($) => $.tracing, { ns: 'runLog' })}
        </Button>
      </div>
      <Refine
        trace={trace}
        commit={commit}
        enabled={ready && initialized}
        showWorkflow={() => setView('workflow')}
      />
    </>
  )
  return (
    <Split width={width} onWidth={setWidth} left={left}>
      <Workspace
        trace={trace}
        debug={debug}
        onCloseDebug={() => setDebug(false)}
        view={view}
        onView={setView}
        steps={steps}
        runs={runs}
        onLocate={initialized ? locate : undefined}
        action={view === 'results' ? undefined : action}
        result={
          !preview && (
            <div className="flex h-full items-center justify-center text-text-tertiary">
              {canRun
                ? action
                : t(($) => $['workflowGenerator.results'], { ns: 'workflowGenerator' })}
            </div>
          )
        }
      >
        {children}
      </Workspace>
    </Split>
  )
}
