import type { FlowStep } from './plan'
import type { Trace } from './trace'
import { z } from 'zod'

const presentation = z.object({
  start: z.string().min(1),
  outcome: z.string().optional(),
  stages: z.array(
    z.object({
      title: z.string().min(1),
      description: z.string().optional(),
      tasks: z.array(z.string()).min(1),
      paths: z.array(z.object({ when: z.string(), action: z.string() })).optional(),
    }),
  ),
})

export type Milestone = {
  id: string
  title: string
  description?: string
  steps: FlowStep[]
  kind: 'start' | 'activity' | 'decision' | 'path' | 'end'
  sources: string[]
}

// Older traces have only the planner's task instructions. Don't surface provider or tool identifiers.
function customerText(value: string) {
  return value
    .replace(
      /(?:使用|调用|通过|用|\busing\b|\bvia\b|\bwith\b)\s*`?\b[a-z][a-z0-9]*(_[a-z0-9]+)+\b`?/gi,
      ' ',
    )
    .replace(/\s+/g, ' ')
    .trim()
}

export function describeFlow(
  trace: Trace,
  steps: FlowStep[],
  labels: { input: string; output: string; link: string },
) {
  const plan = trace.spans.find((s) => s.stage === 'planner' && s.round === trace.round)?.detail
  const title = typeof plan?.name === 'string' ? plan.name : trace.instruction.split('\n')[0]
  const candidate = presentation.safeParse(plan?.business_flow)
  const data = candidate.success ? candidate.data : undefined
  const byId = new Map(steps.map((s) => [s.id, s]))
  const grouped = data?.stages.flatMap((s) => s.tasks) ?? []
  const positions = new Map(
    data?.stages.flatMap((stage, i) => stage.tasks.map((id) => [id, i] as const)),
  )
  const revised = trace.spans.some((s) => s.stage === 'apply' && s.duration_ms !== null && !s.error)
  // A manually changed graph may no longer match the original business grouping.
  const valid =
    data &&
    grouped.length === steps.length &&
    positions.size === steps.length &&
    grouped.every((id) => byId.has(id)) &&
    !revised &&
    steps.every((step) =>
      step.sources.every(
        (source) => (positions.get(source) ?? -1) <= (positions.get(step.id) ?? -1),
      ),
    )
  const label =
    typeof plan?.label === 'string' && plan.label !== 'Input' ? plan.label : labels.input
  const start = valid ? data.start : label
  const stages = valid
    ? data.stages
    : steps.map((step) => ({
        title:
          customerText((revised ? step.nodes[0]?.title : undefined) || step.goal) ||
          customerText(step.nodes[0]?.title ?? '') ||
          labels.output,
        tasks: [step.id],
        description: undefined,
        paths: undefined,
      }))
  const outputNodes = trace.graph?.nodes.find((node) => node.data.type === 'end')?.data.outputs
  const isLink =
    Array.isArray(outputNodes) &&
    outputNodes.length === 1 &&
    outputNodes[0]?.value_selector?.[1] === 'url'
  const outcome = valid && data.outcome ? data.outcome : isLink ? labels.link : ''
  const items: Milestone[] = []
  const exits = new Map<string, string[]>()
  if (plan?.input !== 'none' && (valid || label !== labels.input || plan?.input)) {
    items.push({ id: 'start', title: start, steps: [], kind: 'start', sources: [] })
  }
  for (const stage of stages) {
    const related = stage.tasks.flatMap((id) => byId.get(id) ?? [])
    const parentIds = new Set(
      related.flatMap((s) => s.sources).flatMap((key) => exits.get(key) ?? []),
    )
    const sources = parentIds.size ? [...parentIds] : items[0]?.kind === 'start' ? ['start'] : []
    const id = `activity:${stage.tasks.join('/')}`
    const paths = stage.paths ?? []
    items.push({
      id,
      title: stage.title,
      description: stage.description,
      kind: paths.length ? 'decision' : 'activity',
      steps: related,
      sources,
    })
    const alternatives = paths.map((path, index) => {
      const branch = `${id}:path:${index}`
      items.push({
        id: branch,
        title: path.action,
        description: path.when,
        kind: 'path',
        steps: [],
        sources: [id],
      })
      return branch
    })
    for (const task of stage.tasks) exits.set(task, alternatives.length ? alternatives : [id])
  }
  if (outcome && !trace.question && !plan?.question) {
    const used = new Set(items.flatMap((s) => s.sources))
    items.push({
      id: 'end',
      kind: 'end',
      steps: [],
      title: outcome,
      sources: items.filter((s) => !used.has(s.id)).map((s) => s.id),
    })
  }
  const levels = new Map<string, number>()
  const rows: Milestone[][] = []
  for (const item of items) {
    const level = Math.max(-1, ...item.sources.map((id) => levels.get(id) ?? -1)) + 1
    levels.set(item.id, level)
    const row = (rows[level] ??= [])
    row.push(item)
  }
  return { title, rows }
}
