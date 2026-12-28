import type { Span, Trace } from './trace'

export type FlowNode = { id: string; title: string; type: string }
export type FlowStep = {
  id: string
  goal: string
  sources: string[]
  nodes: FlowNode[]
  error?: string
  issue?: string
  done: boolean
  active: boolean
}

const stringValue = (v: unknown) => (typeof v === 'string' ? v : '')
const strings = (value: unknown) =>
  Array.isArray(value) ? value.filter((s): s is string => typeof s === 'string') : []
const object = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' ? (value as Record<string, unknown>) : {}

// Only surface compiler diagnostics. Provider responses and raw prompts stay in tracing.
function validationIssue(span: Span): string | undefined {
  if (span.error === 'InvalidFragmentError')
    return stringValue(span.detail.issue).slice(0, 500) || undefined
  if (span.error !== 'ValidationError' || !Array.isArray(span.detail.issues)) return
  const { loc, msg } = object(span.detail.issues[0])
  const path = Array.isArray(loc)
    ? loc.filter((part) => typeof part === 'string' || typeof part === 'number').join('.')
    : ''
  return [path, stringValue(msg)].filter(Boolean).join(' · ').slice(0, 500) || undefined
}

export function failedValidation(trace: Trace, error: string) {
  // An earlier invalid attempt may have been repaired successfully.
  const failure = trace.spans.find(
    (s) =>
      s.round === trace.round &&
      s.error === error &&
      ['planner', 'fragment', 'validate_graph', 'coverage'].includes(s.stage),
  )
  if (!failure) {
    const result = trace.spans.find(
      (s) => s.round === trace.round && s.stage === 'server' && s.error === error,
    )
    return result && validationIssue(result)
  }
  return [stringValue(failure.detail.goal) || failure.task, validationIssue(failure)]
    .filter(Boolean)
    .join(' · ')
}

// The plan arrives before any DSL. Join it to the compiler's id map, never to completion order.
export function businessSteps(
  trace: Trace,
  liveNodes?: FlowNode[],
  edges?: { source: string; target: string }[],
): FlowStep[] {
  const spans = trace.spans.filter((s) => s.round === trace.round)
  const tasks = spans.find((s) => s.stage === 'planner')?.detail.tasks
  const mapping = spans.find((s) => s.stage === 'ids')?.detail ?? {}
  const steps: FlowStep[] = []
  const owners = new Map<string, string>()
  if (Array.isArray(tasks))
    for (const raw of tasks) {
      const { id, goal, sources } = object(raw)
      if (typeof id !== 'string' || typeof goal !== 'string') continue
      const fragment = spans.find((s) => s.stage === 'fragment' && s.task === id)
      const ids = strings(mapping[id])
      const dsl = object(fragment?.detail.dsl).nodes
      const nodes = liveNodes
        ? liveNodes.filter((n) => ids.includes(n.id) || ids.some((key) => n.id === `${key}-file`))
        : Array.isArray(dsl)
          ? dsl.map((node, i) => ({
              id: ids[i] ?? String(i),
              title: stringValue(object(node).title ?? ''),
              type: stringValue(object(node).type ?? ''),
            }))
          : []
      if (liveNodes && !nodes.length) continue
      for (const node of nodes) owners.set(node.id, id)
      steps.push({
        id,
        goal,
        sources: strings(sources),
        nodes,
        done: fragment?.duration_ms != null && !fragment.error,
        active: fragment?.duration_ms === null,
        error: fragment?.error,
        issue: fragment?.error ? validationIssue(fragment) : undefined,
      })
    }
  if (liveNodes) {
    for (const node of liveNodes) {
      if (owners.has(node.id) || ['start', 'end'].includes(node.type)) continue
      const id = `node:${node.id}`
      owners.set(node.id, id)
      steps.push({ id, goal: node.title, sources: [], nodes: [node], done: true, active: false })
    }
    if (edges)
      for (const step of steps) {
        step.sources = Array.from(
          new Set(
            edges
              .filter((edge) => owners.get(edge.target) === step.id)
              .map((edge) => owners.get(edge.source))
              .filter((id): id is string => !!id && id !== step.id),
          ),
        )
      }
  }
  if (!liveNodes || !edges) return steps
  // New manual nodes may have been inserted before a task already in the plan.
  const remaining = new Map(steps.map((step) => [step.id, step]))
  const ordered: FlowStep[] = []
  while (remaining.size) {
    const next = Array.from(remaining.values()).find((step) =>
      step.sources.every((source) => !remaining.has(source)),
    )
    if (!next) break
    ordered.push(next)
    remaining.delete(next.id)
  }
  return [...ordered, ...remaining.values()]
}
