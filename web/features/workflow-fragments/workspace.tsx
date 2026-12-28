import type { ReactNode, TouchEvent } from 'react'
import type { FlowStep } from './plan'
import type { Trace } from './trace'
import type { GeneratedGraph } from '@/app/components/workflow/workflow-generator/types'
import type { NodeTracing } from '@/types/workflow'
import { Button } from '@langgenius/dify-ui/button'
import { cn } from '@langgenius/dify-ui/cn'
import { Tabs, TabsIndicator, TabsList, TabsPanel, TabsTab } from '@langgenius/dify-ui/tabs'
import { lazy, Suspense, useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import ResizeHandle from '@/app/components/base/resize-handle'
import { IS_DEV } from '@/config'
import { Dashboard } from './dashboard'
import { BusinessDiagram } from './diagram'
import { businessSteps } from './plan'
import { ResultsTargetContext } from './results-context'
import { isRepairing } from './trace'

const WorkflowPreview = lazy(() => import('@/app/components/workflow/workflow-preview'))
const views = ['flow', 'workflow', 'results']

function Steps({ trace, steps, error }: { trace: Trace; steps: FlowStep[]; error?: string }) {
  const { t } = useTranslation(['workflowGenerator', 'workflow', 'runLog'])
  const question = trace.question
  const retrying = t(($) => $['nodes.common.retry.retrying'], { ns: 'workflow' })
  if (!steps.length) {
    // A follow-up may still be repairing its plan. Keep the last validated nodes visible
    // as history until the current round supplies its own tasks.
    const previous = trace.spans
      .filter((s) => s.round < trace.round && s.stage === 'fragment' && s.detail.dsl && !s.error)
      .at(-1)
    const previousSteps = previous
      ? businessSteps({ ...trace, round: previous.round }).filter((step) => step.done)
      : []
    return (
      <div className="mx-auto flex min-h-full max-w-sm flex-col items-center justify-center gap-3 px-6 py-4 text-center system-sm-medium wrap-anywhere text-text-secondary">
        <span
          aria-hidden
          className={cn(
            'size-6 text-text-accent',
            question
              ? 'i-ri-question-answer-line'
              : error
                ? 'i-ri-error-warning-line'
                : 'i-ri-loader-4-line animate-spin motion-reduce:animate-none',
          )}
        />
        {question ||
          error ||
          (isRepairing(trace) ? retrying : t(($) => $['workflowGenerator.phases.planning']))}
        {previousSteps.length > 0 && (
          <div className="w-full rounded-xl bg-background-default p-3 text-start">
            <h3 className="mb-2 system-xs-medium text-text-tertiary">
              {t(($) => $['common.runHistory'], { ns: 'workflow' })}
            </h3>
            {previousSteps.flatMap((step) =>
              step.nodes.map((node) => (
                <div key={`${step.id}-${node.id}`} className="wrap-anywhere">
                  {node.title} · {node.type}
                </div>
              )),
            )}
          </div>
        )}
      </div>
    )
  }
  const name = trace.spans.find((s) => s.stage === 'planner' && s.round === trace.round)?.detail
    .name
  return (
    <div className="mx-auto max-w-2xl px-5 py-6 sm:px-10">
      {error && (
        <p className="mb-3 system-sm-medium wrap-anywhere text-text-destructive">{error}</p>
      )}
      <div className="mb-5 flex items-center justify-between gap-3">
        <h2 className="system-lg-semibold text-text-primary">
          {typeof name === 'string' ? name : trace.instruction}
        </h2>
        <span className="shrink-0 rounded-md bg-state-accent-active px-2 py-1 system-xs-semibold text-text-accent">
          {steps.filter((s) => s.done).length} / {steps.length}
        </span>
      </div>
      <ol className="flex flex-col gap-3">
        {steps.map((step, i) => {
          const sources = steps.filter((s) => step.sources.includes(s.id))

          return (
            <li key={step.id} className="flex items-start gap-3">
              <span className="mt-3 flex size-7 shrink-0 items-center justify-center rounded-full border border-divider-regular bg-background-default system-xs-semibold text-text-secondary">
                {i + 1}
              </span>
              <div className="min-w-0 flex-1 rounded-xl border border-divider-subtle bg-background-default p-3 shadow-xs">
                {sources.length > 0 && (
                  <div className="mb-1 flex flex-wrap items-center gap-1 system-xs-medium text-text-tertiary">
                    <span className="i-ri-git-merge-line size-3.5" aria-hidden />
                    {sources.map((source) => (
                      <span key={source.id} title={source.goal}>
                        #{steps.indexOf(source) + 1}
                      </span>
                    ))}
                  </div>
                )}
                <div className="flex items-start justify-between gap-2">
                  <span className="system-sm-medium wrap-anywhere text-text-primary">
                    {step.goal}
                  </span>
                  <span
                    aria-hidden
                    className={cn(
                      'mt-0.5 size-4 shrink-0',
                      step.done
                        ? 'i-ri-checkbox-circle-fill text-text-success'
                        : step.error
                          ? 'i-ri-error-warning-fill text-text-destructive'
                          : step.active
                            ? 'i-ri-loader-4-line animate-spin text-text-accent motion-reduce:animate-none'
                            : 'i-ri-time-line text-text-tertiary',
                    )}
                  />
                </div>
                {isRepairing(trace, step.id) && (
                  <div className="system-xs-regular text-text-accent">{retrying}</div>
                )}
                {step.error && (
                  <div className="system-xs-regular wrap-anywhere text-text-destructive">
                    {step.issue || t(($) => $['workflowGenerator.generateFailed'])}
                  </div>
                )}
                <div className="flex flex-wrap gap-1">
                  {step.nodes.map((node) => (
                    <span
                      key={node.id}
                      className="mt-2 rounded-md bg-background-section px-2 py-1 system-xs-medium text-text-secondary"
                    >
                      {node.title} · {node.type}
                    </span>
                  ))}
                </div>
              </div>
            </li>
          )
        })}
      </ol>
    </div>
  )
}

type Props = {
  trace: Trace
  error?: string
  steps?: FlowStep[]
  children?: ReactNode
  result?: ReactNode
  runs?: NodeTracing[]
  action?: ReactNode
  view: string
  onView: (view: string) => void
  onLocate?: (id: string) => void
  debug: boolean
  onCloseDebug: () => void
  history?: ReactNode
}

export function Workspace({
  trace,
  error,
  steps = businessSteps(trace),
  children,
  result,
  runs,
  action,
  view,
  onView,
  onLocate,
  debug,
  onCloseDebug,
  history,
}: Props) {
  const { t } = useTranslation(['workflowGenerator', 'runLog', 'common'])
  const touchRef = useRef<{ x: number; y: number } | null>(null)
  const [target, setTarget] = useState<HTMLDivElement | null>(null)
  const progress = <Steps trace={trace} steps={steps} error={error} />
  const graph = trace.graph?.nodes.length ? (trace.graph as GeneratedGraph) : undefined
  function swipe(e: TouchEvent) {
    const start = touchRef.current
    touchRef.current = null
    const end = e.changedTouches[0]
    if (!start || !end) return
    const dx = end.clientX - start.x
    if (Math.abs(dx) < 60 || Math.abs(dx) < 1.5 * Math.abs(end.clientY - start.y)) return
    const next = views[views.indexOf(view) + (dx < 0 ? 1 : -1)]
    if (next) onView(next)
  }
  return (
    <div className="relative min-h-0 min-w-0 flex-1 bg-background-section [--workflow-min-width:0px]">
      <Tabs
        value={view}
        onValueChange={(value) => onView(String(value))}
        className="flex size-full flex-col"
        inert={debug}
        onTouchStart={(event) => {
          const point = event.touches[0]
          const scroller = (event.target as Element).closest('[data-business-scroll]')
          touchRef.current =
            point &&
            event.touches.length === 1 &&
            (!scroller || scroller.scrollWidth <= scroller.clientWidth) &&
            !(event.target as Element).closest('.react-flow, input, textarea, pre')
              ? { x: point.clientX, y: point.clientY }
              : null
        }}
        onTouchEnd={swipe}
        onTouchCancel={() => {
          touchRef.current = null
        }}
      >
        <div className="flex h-12 shrink-0 items-center justify-between gap-2 overflow-x-auto border-b border-divider-subtle bg-background-default px-3 sm:px-5">
          <TabsList
            className="h-full shrink-0"
            aria-label={t(($) => $['workflowGenerator.modes.workflow'])}
          >
            <TabsTab value="flow">{t(($) => $['workflowGenerator.flow'])}</TabsTab>
            <TabsTab value="workflow">{t(($) => $['workflowGenerator.modes.workflow'])}</TabsTab>
            <TabsTab value="results">{t(($) => $['workflowGenerator.results'])}</TabsTab>
            <TabsIndicator />
          </TabsList>
          {action}
        </div>
        <div className="relative isolate min-h-0 grow overflow-hidden">
          <TabsPanel value="flow" keepMounted className="absolute inset-0 overflow-auto">
            {steps.length ? (
              <BusinessDiagram trace={trace} steps={steps} onLocate={onLocate} runs={runs} />
            ) : (
              progress
            )}
          </TabsPanel>
          {/* React Flow sets visibility on individual nodes. Keep the canvas measurable,
              but composite its whole layer off-screen when a sibling panel is active. */}
          <TabsPanel
            value="workflow"
            keepMounted
            inert={view !== 'workflow'}
            aria-hidden={view !== 'workflow'}
            className="absolute inset-0 isolate overflow-auto [&[hidden]]:block!"
            style={view === 'workflow' ? undefined : { opacity: 0, pointerEvents: 'none' }}
          >
            <ResultsTargetContext value={target}>
              {children ??
                (view === 'workflow' && graph ? (
                  <Suspense fallback={progress}>
                    <WorkflowPreview
                      key={trace.id}
                      nodes={graph.nodes}
                      edges={graph.edges}
                      viewport={graph.viewport}
                    />
                  </Suspense>
                ) : (
                  progress
                ))}
            </ResultsTargetContext>
          </TabsPanel>
          <TabsPanel
            value="results"
            keepMounted
            className="absolute inset-0 overflow-auto bg-background-default"
          >
            <div ref={setTarget} className="h-full empty:hidden" />
            {result}
          </TabsPanel>
        </div>
      </Tabs>
      {debug && (
        <aside
          aria-label={t(($) => $.tracing, { ns: 'runLog' })}
          className="absolute inset-0 z-30 overflow-auto bg-background-default px-4 pb-5"
        >
          <div className="sticky top-0 z-20 flex items-center justify-between border-b border-divider-subtle bg-background-default py-2">
            <h2 className="system-md-semibold text-text-primary">
              {t(($) => $.tracing, { ns: 'runLog' })}
            </h2>
            <Button size="sm" variant="ghost" onClick={onCloseDebug}>
              {t(($) => $['operation.close'], { ns: 'common' })}
            </Button>
          </div>
          <Dashboard trace={trace} live={trace.spans.some((s) => s.duration_ms === null)} />
          {history}
        </aside>
      )}
    </div>
  )
}

export function Split({
  left,
  children,
  width,
  onWidth,
}: {
  left: ReactNode
  children?: ReactNode
  width: number
  onWidth: (width: number) => void
}) {
  const { t } = useTranslation(['workflowGenerator'])
  const id = useId()
  const startRef = useRef(0)
  return (
    <div className="flex size-full min-h-0 min-w-0 flex-1 flex-col-reverse overflow-hidden lg:flex-row">
      <div
        id={id}
        className={cn(
          'relative flex min-h-0 min-w-0 flex-col bg-background-body',
          children
            ? 'h-[45%] min-h-[min(48%,13rem)] shrink-0 border-divider-subtle max-lg:border-t lg:h-full lg:w-(--chat-width) lg:max-w-[44%] lg:border-e'
            : 'w-full grow',
          // Leave room for the dev-only React Scan toolbar when the composer spans the window.
          IS_DEV && (children ? 'max-lg:pb-12' : 'pb-12'),
        )}
        style={{ '--chat-width': `${width}px` } as React.CSSProperties}
      >
        {left}
        {children && (
          <ResizeHandle
            side="right"
            controls={id}
            value={width}
            min={300}
            max={660}
            onResize={onWidth}
            label={t(($) => $['workflowGenerator.instruction'])}
            className="absolute inset-y-0 -end-1 z-40 hidden w-2 cursor-col-resize touch-none hover:bg-state-accent-active lg:block"
            onPointerDown={(e) => {
              startRef.current =
                e.clientX - (e.currentTarget.parentElement?.getBoundingClientRect().width ?? width)
              e.currentTarget.setPointerCapture(e.pointerId)
            }}
            onPointerMove={(e) => {
              if (e.currentTarget.hasPointerCapture(e.pointerId))
                onWidth(Math.max(300, Math.min(660, e.clientX - startRef.current)))
            }}
          />
        )}
      </div>
      {children}
    </div>
  )
}
