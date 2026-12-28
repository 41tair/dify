import type { Span, Trace } from './trace'
import { Button } from '@langgenius/dify-ui/button'
import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { duration, isWait, metrics, now, timelineClock } from './trace'

const mainStages = new Set([
  'refine',
  'apply',
  'flow',
  'response',
  'resolve',
  'planner',
  'clarification',
  'parallel',
  'fragment',
  'repair',
  'assemble',
  'create',
  'draft',
  'rollback',
  'load',
  'canvas',
  'await_test',
  'test',
])

function useElapsed(trace: Trace, live: boolean) {
  const [time, setTime] = useState(() => now())
  useEffect(() => {
    if (!live) return
    const timer = window.setInterval(() => setTime(now()), 200)
    return () => window.clearInterval(timer)
  }, [live])
  return live ? Math.max(0, time - trace.origin) : 0
}

function TimelineRow({
  span,
  total,
  clock,
}: {
  span: Span
  total: number
  clock: (at: number) => number
}) {
  const { task, stage, detail, start_ms, duration_ms, error } = span
  const { t } = useTranslation(['workflowGenerator', 'workflow', 'common'])
  const titles: Record<string, string> = {
    planner: t(($) => $['workflowGenerator.trace.planning']),
    flow: t(($) => $['workflowGenerator.flow']),
    clarification: t(($) => $['workflowGenerator.trace.clarification']),
    parallel: t(($) => $['workflowGenerator.trace.parallel']),
    repair: [
      task,
      t(($) => $['nodes.common.retry.retriesLabel'], { ns: 'workflow' }),
      detail.attempt,
    ]
      .filter(Boolean)
      .join(' · '),
    create: t(($) => $['workflowGenerator.applyToNew']),
    draft: t(($) => $['operation.save'], { ns: 'common' }),
    canvas: t(($) => $['workflowGenerator.trace.interactive']),
    await_test: t(($) => $['workflowGenerator.trace.awaitTest']),
    test: t(($) => $['common.run'], { ns: 'workflow' }),
    apply: t(($) => $['workflowGenerator.studioApply']),
  }
  const goal = typeof detail.goal === 'string' ? detail.goal : task
  const start = clock(start_ms)
  const elapsed = Math.max(
    0,
    (duration_ms === null ? total : clock(start_ms + duration_ms)) - start,
  )
  const [expanded, setExpanded] = useState(false)
  return (
    <details
      className="border-b border-divider-subtle"
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary className="flex cursor-pointer items-center gap-2 rounded-md px-1 py-1.5 hover:bg-state-base-hover focus-visible:outline-2">
        <span className="w-1/3 shrink-0 truncate" title={goal ? `${goal} · ${stage}` : stage}>
          {error ? '× ' : duration_ms === null ? '… ' : '✓ '}
          <span className="me-1 text-text-quaternary">#{span.round}</span>
          {detail.reused === true && (
            <span className="me-1 text-text-accent">
              {t(($) => $['workflowGenerator.trace.reused'])}
            </span>
          )}
          {stage === 'fragment' ? goal : (titles[stage] ?? (task ? `${task} · ${stage}` : stage))}
          {stage === 'clarification' && typeof detail.question === 'string' && (
            <span className="ms-1 text-text-tertiary">{detail.question}</span>
          )}
        </span>
        <span dir="ltr" className="w-20 shrink-0 text-end text-text-tertiary tabular-nums">
          +{duration(start)}
        </span>
        <span
          aria-hidden="true"
          dir="ltr"
          className="relative h-3 flex-1 rounded-sm bg-background-section"
        >
          {[25, 50, 75].map((tick) => (
            <span
              key={tick}
              className="absolute inset-y-0 border-s border-divider-regular"
              style={{ left: `${tick}%` }}
            />
          ))}
          <span
            className={`absolute inset-y-0.5 min-w-0.5 rounded-sm ${error ? 'bg-state-destructive-solid' : isWait(span) ? 'bg-state-warning-solid' : 'bg-state-accent-solid'}`}
            style={{
              left: `min(${(100 * start) / total}%, 100% - 2px)`,
              width: `${(100 * elapsed) / total}%`,
              opacity: duration_ms === null ? 0.5 : 1,
            }}
          />
        </span>
        <span dir="ltr" className="w-20 shrink-0 text-end tabular-nums">
          {duration(elapsed)}
        </span>
      </summary>
      {expanded && (
        <pre className="max-h-64 overflow-auto rounded-md bg-background-section p-2 font-mono text-xs break-all whitespace-pre-wrap">
          {JSON.stringify(span, null, 2)}
        </pre>
      )}
    </details>
  )
}

function Timeline({
  spans,
  elapsed,
  clock,
}: {
  spans: Span[]
  elapsed: number
  clock: (at: number) => number
}) {
  const { t } = useTranslation(['runLog'])
  return (
    <div className="overflow-x-auto">
      <div className="min-w-136">
        <div className="sticky top-0 z-10 flex items-center gap-2 bg-background-default px-1 py-1 text-text-tertiary">
          <span className="w-1/3 shrink-0">{t(($) => $['meta.steps'])}</span>
          <span className="w-20 shrink-0 text-end">{t(($) => $['meta.startTime'])}</span>
          <span dir="ltr" className="flex flex-1 justify-between tabular-nums">
            <span>0</span>
            <span>{duration(elapsed)}</span>
          </span>
          <span className="w-20 shrink-0 text-end">{t(($) => $['meta.time'])}</span>
        </div>
        {spans.map((span) => (
          <TimelineRow
            key={`${span.round}-${span.stage}-${span.task}-${span.start_ms}`}
            span={span}
            total={elapsed || 1}
            clock={clock}
          />
        ))}
      </div>
    </div>
  )
}

export function Dashboard({ trace, live = false }: { trace: Trace; live?: boolean }) {
  const { t } = useTranslation(['workflowGenerator', 'runLog', 'common'])
  const elapsed = useElapsed(trace, live)
  const stats = metrics(trace, elapsed)
  const [activeOnly, setActiveOnly] = useState(false)
  const [detail, setDetail] = useState(false)
  const clock = activeOnly ? timelineClock(trace.spans, stats.elapsed) : (at: number) => at
  const ordered = trace.spans
    .filter((s) => !(activeOnly && isWait(s)) && (detail || mainStages.has(s.stage) || s.error))
    .sort((a, b) => a.start_ms - b.start_ms)
  const timing = [
    [t(($) => $['meta.time'], { ns: 'runLog' }), stats.elapsed],
    [t(($) => $['workflowGenerator.trace.active']), stats.active],
    [t(($) => $['workflowGenerator.trace.clarification']), stats.clarification],
    [t(($) => $['workflowGenerator.trace.awaitTest']), stats.awaitTest],
    [t(($) => $['workflowGenerator.flow']), stats.flow],
    [t(($) => $['workflowGenerator.trace.interactive']), stats.interactive],
    [t(($) => $['workflowGenerator.trace.success']), stats.firstSuccess],
    [t(($) => $['workflowGenerator.trace.parallel']), stats.parallel],
  ] as const
  return (
    <div className="min-w-0 system-xs-regular text-text-secondary">
      <div className="grid grid-cols-2 gap-2 py-3 sm:grid-cols-4">
        {timing.map(([label, value]) => (
          <div key={label} className="rounded-lg bg-background-section p-2">
            <div className="truncate text-text-tertiary" title={label}>
              {label}
            </div>
            <div className="mt-1 system-md-semibold text-text-primary tabular-nums">
              {value == null ? '—' : duration(value)}
            </div>
          </div>
        ))}
      </div>
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <Button
          size="sm"
          variant={detail ? 'primary' : 'secondary'}
          aria-pressed={detail}
          onClick={() => setDetail(!detail)}
        >
          {t(($) => $.detail, { ns: 'runLog' })}
        </Button>
        {trace.spans.some(isWait) && (
          <Button
            size="sm"
            type="button"
            variant={activeOnly ? 'primary' : 'secondary'}
            aria-pressed={activeOnly}
            onClick={() => setActiveOnly(!activeOnly)}
          >
            {t(($) => $['workflowGenerator.trace.active'])}
          </Button>
        )}
        <Button
          className="ms-auto"
          size="sm"
          variant="secondary"
          onClick={() => {
            const blob = new Blob([JSON.stringify({ ...trace, metrics: stats }, null, 2)], {
              type: 'application/json',
            })
            const link = document.createElement('a')
            link.href = URL.createObjectURL(blob)
            link.download = `workflow-${trace.id}.json`
            link.click()
            URL.revokeObjectURL(link.href)
          }}
        >
          {t(($) => $['operation.download'], { ns: 'common' })} JSON
        </Button>
      </div>
      {detail && (
        <div className="mb-3 flex flex-wrap gap-x-5 gap-y-1 border-y border-divider-subtle py-2 tabular-nums">
          <span>
            {t(($) => $['workflowGenerator.trace.planning'])} · {duration(stats.planning)}
          </span>
          <span>
            {t(($) => $['workflowGenerator.trace.inference'])} · {duration(stats.inference)}
          </span>
          {stats.slowest && (
            <span>
              {t(($) => $['workflowGenerator.trace.slowest'])} · {stats.slowest.task} ·{' '}
              {duration(stats.slowest.duration_ms)}
            </span>
          )}
        </div>
      )}
      <Timeline spans={ordered} clock={clock} elapsed={clock(stats.elapsed)} />
      {trace.graph && (
        <details>
          <summary className="cursor-pointer py-1 system-xs-semibold">
            DSL · {trace.graph.nodes.length}
          </summary>
          <pre className="max-h-64 overflow-auto whitespace-pre-wrap">
            {JSON.stringify(trace.graph, null, 2)}
          </pre>
        </details>
      )}
    </div>
  )
}
