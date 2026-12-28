import type { WorkflowGraph } from '@dify/contracts/api/console/workflow-generate/types.gen'

// Environment values belong to the draft, never to the generator request.
export function environmentNames(graph: WorkflowGraph) {
  const names = new Set<string>()
  function visit(value: unknown) {
    if (typeof value === 'string') {
      for (const match of value.matchAll(/\{\{#env\.([a-zA-Z_]\w*)#\}\}/g)) names.add(match[1]!)
    } else if (Array.isArray(value)) {
      if (value.length === 2 && value[0] === 'env' && typeof value[1] === 'string')
        names.add(value[1])
      else value.forEach(visit)
    } else if (value && typeof value === 'object') Object.values(value).forEach(visit)
  }
  for (const node of graph.nodes) visit(node.data)
  return [...names]
}
