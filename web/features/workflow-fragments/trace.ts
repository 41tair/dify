import type { FragmentWorkflowEventResponse as Frame } from '@dify/contracts/api/console/workflow-generate/types.gen'
import { useSyncExternalStore } from 'react'
import { v4 } from 'uuid'

export type Span = Pick<
  Frame,
  'stage' | 'task' | 'detail' | 'error' | 'start_ms' | 'duration_ms'
> & { round: number }

export type Trace = {
  id: string
  instruction: string
  origin: number
  round: number
  spans: Span[]
  appId?: string
  graph?: Frame['graph']
  question?: string
  messages?: { id: string; text: string; assistant?: boolean }[]
  view?: string
  width?: number
  draft?: string
}

const memory = new Map<string, Trace[]>()
const listeners = new Set<() => void>()
const emptyHistory: Trace[] = []

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

// The server and the first hydration render must agree before reading tab-local history.
export function useTraceHistory(scope: string) {
  return useSyncExternalStore(
    subscribe,
    () => historyFor(scope),
    () => emptyHistory,
  )
}

export const now = () => performance.timeOrigin + performance.now()

export function begin(instruction: string): Trace {
  return { origin: now(), id: v4(), instruction, spans: [], round: 1 }
}

export function record(trace: Trace, span: Omit<Span, 'round'>): Trace {
  const index = trace.spans.findIndex(
    (s) =>
      s.round === trace.round &&
      s.stage === span.stage &&
      s.task === span.task &&
      s.duration_ms === null,
  )
  const next = {
    ...span,
    round: trace.round,
    detail: { ...trace.spans[index]?.detail, ...span.detail },
  }
  return {
    ...trace,
    spans: index < 0 ? [...trace.spans, next] : trace.spans.map((s, i) => (i === index ? next : s)),
  }
}

export function mark(
  trace: Trace,
  stage: string,
  finish = false,
  error = '',
  detail: Span['detail'] = {},
): Trace {
  const elapsed = now() - trace.origin
  const start =
    trace.spans.find((s) => s.round === trace.round && s.stage === stage && s.duration_ms === null)
      ?.start_ms ?? elapsed
  return record(trace, {
    stage,
    task: '',
    start_ms: start,
    duration_ms: finish ? elapsed - start : null,
    error,
    detail,
  })
}

export function acceptFrame(trace: Trace, frame: Frame, receivedAt = now() - trace.origin): Trace {
  const { stage, task, start_ms, duration_ms, error, detail } = frame
  // Server timings are relative to the first SSE frame, not to the browser submit.
  // A buffered frame can tighten the estimate. Shift the whole server block together
  // so parallel spans keep their real offsets and the block fits inside this request.
  const server = trace.spans.findIndex((s) => s.round === trace.round && s.stage === 'server')
  const request = trace.spans.find((s) => s.round === trace.round && s.stage === 'request')
  const previous = trace.spans[server]?.start_ms ?? receivedAt
  const offset = Math.max(
    request?.start_ms ?? 0,
    Math.min(previous, receivedAt - start_ms - (duration_ms ?? 0)),
  )
  const aligned =
    server >= 0 && offset < previous
      ? {
          ...trace,
          spans: trace.spans.map((s, index) =>
            index < server || s.round !== trace.round || ['flow', 'clarification'].includes(s.stage)
              ? s
              : { ...s, start_ms: offset + (s.start_ms - previous) },
          ),
        }
      : trace
  const next = record(aligned, {
    stage,
    task,
    start_ms: offset + start_ms,
    duration_ms,
    error,
    detail,
  })
  if (frame.event === 'plan') return next
  return { ...next, graph: frame.graph, question: frame.question }
}

export function finishOpen(trace: Trace, error: string) {
  const elapsed = now() - trace.origin
  return {
    ...trace,
    spans: trace.spans.map((s) =>
      s.duration_ms === null ? { ...s, error, duration_ms: elapsed - s.start_ms } : s,
    ),
  }
}

export const isWait = (s: Span) => s.stage === 'clarification' || s.stage === 'await_test'

export const isRepairing = (trace: Trace, task?: string) =>
  trace.spans.some(
    (s) =>
      s.round === trace.round &&
      s.stage === 'repair' &&
      s.duration_ms === null &&
      (task === undefined || s.task === task),
  )

// Compress only intervals where a person was waiting AND no work was in progress.
// Both ends of every bar use the same clock, even when two waits overlap.
export function timelineClock(spans: Span[], elapsed: number) {
  const events = spans
    .flatMap((s) => {
      const wait = isWait(s)
      const start = s.start_ms
      const end = s.duration_ms === null ? elapsed : start + s.duration_ms
      return [
        { at: start, wait, delta: 1 },
        { at: end, wait, delta: -1 },
      ]
    })
    .sort((a, b) => a.at - b.at)
  const idle: [number, number][] = []
  let waits = 0
  let work = 0
  let last = 0
  for (const event of events) {
    if (waits > 0 && work === 0 && event.at > last) idle.push([last, event.at])
    if (event.wait) waits += event.delta
    else work += event.delta
    last = event.at
  }
  return (at: number) =>
    at - idle.reduce((ms, [start, end]) => ms + Math.max(0, Math.min(at, end) - start), 0)
}

export function metrics(trace: Trace, liveElapsed = 0) {
  const spans = trace.spans
  const elapsed = Math.max(liveElapsed, ...spans.map((s) => s.start_ms + (s.duration_ms ?? 0)))
  const total = (stage: string, tasksOnly = false) =>
    spans.reduce(
      (ms, s) =>
        s.stage === stage && (!tasksOnly || s.task)
          ? ms + (s.duration_ms ?? elapsed - s.start_ms)
          : ms,
      0,
    )
  const fragments = spans.filter((s) => s.stage === 'fragment')
  const slowest = fragments.reduce<Span | undefined>(
    (prev, s) => ((prev?.duration_ms ?? -1) < (s.duration_ms ?? 0) ? s : prev),
    undefined,
  )
  const end = (stage: string) => {
    const span = spans.find((s) => s.stage === stage && s.duration_ms !== null && !s.error)
    return span && span.start_ms + (span.duration_ms ?? 0)
  }
  const active = timelineClock(spans, elapsed)(elapsed)
  return {
    elapsed,
    interactive: end('canvas'),
    firstSuccess: end('test'),
    flow: end('flow'),
    waiting: elapsed - active,
    active,
    clarification: total('clarification'),
    awaitTest: total('await_test'),
    planning: total('planner'),
    parallel: total('parallel'),
    inference: total('model', true),
    slowest,
    fragments,
  }
}

// Tab-local and scoped to both identities. Never put model prompts in URLs or analytics.
export function historyFor(scope: string): Trace[] {
  const cached = memory.get(scope)
  if (cached) return cached
  try {
    const stored = sessionStorage.getItem(`wf-fragments:${scope}`)
    if (!stored) return emptyHistory
    const history = JSON.parse(stored) as Trace[]
    if (!Array.isArray(history)) return emptyHistory
    memory.set(scope, history)
    return history
  } catch {
    return emptyHistory
  }
}

export function save(scope: string, trace: Trace) {
  const history = [trace, ...historyFor(scope).filter((item) => item.id !== trace.id)].slice(0, 10)
  memory.set(scope, [...history])
  for (const listener of listeners) listener()
  while (history.length) {
    try {
      sessionStorage.setItem(`wf-fragments:${scope}`, JSON.stringify(history))
      return
    } catch {
      history.pop()
    }
  }
}

export function duration(ms?: number | null) {
  if (ms == null) return '…'
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${ms.toFixed(ms < 1 ? 2 : 1)} ms`
}
