import type { WorkflowGraph } from '@dify/contracts/api/console/workflow-generate/types.gen'
import type { Trace } from './trace'
import type { GeneratedGraph } from '@/app/components/workflow/workflow-generator/types'
import { zWorkflowGraph } from '@dify/contracts/api/console/workflow-generate/zod.gen'
import { Button } from '@langgenius/dify-ui/button'
import { Textarea } from '@langgenius/dify-ui/textarea'
import { useTimeout } from '@langgenius/dify-ui/use-timeout'
import { isEqual } from 'es-toolkit/predicate'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useStore as useFlowStore, useReactFlow } from 'reactflow'
import { v4 } from 'uuid'
import { useHooksStore } from '@/app/components/workflow/hooks-store/store'
import { useCollaborativeWorkflow } from '@/app/components/workflow/hooks/use-collaborative-workflow'
import { useNodesReadOnly } from '@/app/components/workflow/hooks/use-workflow'
import {
  useWorkflowHistory,
  WorkflowHistoryEvent,
} from '@/app/components/workflow/hooks/use-workflow-history'
import { useStore } from '@/app/components/workflow/store/workflow'
import { initialEdges, initialNodes } from '@/app/components/workflow/utils/workflow-init'
import { environmentNames } from '@/app/components/workflow/workflow-generator/environment'
import { workflowGeneratorErrorSelectors } from '@/app/components/workflow/workflow-generator/error-message'
import { diffGraphs } from '@/app/components/workflow/workflow-generator/graph-diff'
import { WORKFLOW_GENERATION_TIMEOUT_MS } from '@/config'
import { generateWorkflowStream } from '@/service/workflow-generator'
import { mark } from './trace'

type Proposal = { base: WorkflowGraph; next: WorkflowGraph; message: string; summary?: string }
type Props = {
  trace: Trace
  commit: (change: (trace: Trace) => Trace) => void
  enabled: boolean
  showWorkflow: () => void
}

// Only send persisted node fields. Run data, selection, and local editor decoration are transient.
function clean(data: Record<string, unknown>) {
  return Object.fromEntries(
    Object.entries(data).filter(([key]) => !key.startsWith('_') && key !== 'selected'),
  )
}

export function Refine({ trace, commit, enabled, showWorkflow }: Props) {
  const { t } = useTranslation(['workflowGenerator', 'workflow', 'common', 'runLog'])
  const [text, setText] = useState(trace.draft ?? '')
  const [pending, setPending] = useState<{ message: string; plan?: string }>()
  const [saving, setSaving] = useState(false)
  const timeout = useTimeout()
  const environment = useStore((state) => state.environmentVariables)
  const setShowEnvPanel = useStore((state) => state.setShowEnvPanel)
  const [error, setError] = useState('')
  const [proposal, setProposal] = useState<Proposal>()
  const requestRef = useRef<AbortController | null>(null)
  const threadRef = useRef<HTMLDivElement>(null)
  const flow = useReactFlow()
  const graph = useCollaborativeWorkflow()
  const { nodesReadOnly, getNodesReadOnly } = useNodesReadOnly()
  const { saveStateToHistory } = useWorkflowHistory()
  const sync = useHooksStore((s) => s.doSyncWorkflowDraft)
  const selected = useFlowStore((s) => s.getNodes().find((n) => n.data.selected)?.id)
  const target = selected ? flow.getNode(selected) : undefined
  const model = trace.spans.find((s) => s.stage === 'resolve' && s.detail.name)?.detail
  const messages = trace.messages ?? [{ id: trace.id, text: trace.instruction }]
  const diff = proposal && diffGraphs(proposal.base, proposal.next)
  const requiredNames = useMemo(() => (proposal ? environmentNames(proposal.next) : []), [proposal])
  const missing = requiredNames.filter(
    (name) => !environment.some((variable) => variable.name === name),
  )
  const busy = !!pending || saving
  const disabled = !enabled || nodesReadOnly || busy
  useEffect(
    () => () => {
      requestRef.current?.abort()
      requestRef.current = null
    },
    [],
  )
  useEffect(() => {
    const thread = threadRef.current
    if (thread && (proposal || trace.messages?.length || pending || saving))
      thread.scrollTop = thread.scrollHeight
  }, [trace.messages, pending, saving, proposal])
  function snapshot() {
    const { nodes, edges } = graph.getState()
    const base = {
      nodes: nodes.map(({ id, type, data, position, parentId, extent }) => ({
        id,
        type,
        position,
        parentId,
        extent,
        data: clean(data),
      })),
      edges: edges.map(({ id, type, source, target, sourceHandle, targetHandle, data }) => ({
        id,
        type,
        source,
        target,
        sourceHandle,
        targetHandle,
        data: clean(data ?? {}),
      })),
      viewport: flow.getViewport(),
    }
    // The generated validator strips extra React Flow fields including
    // sourceHandle and parentId. Validate the shape but keep the wiring.
    if (!zWorkflowGraph.safeParse(base).success)
      throw new Error(t(($) => $['workflowGenerator.errors.validationFailed']))
    return base as WorkflowGraph
  }
  function cancel() {
    if (!requestRef.current) return
    requestRef.current.abort()
    requestRef.current = null
    timeout.clear()
    setPending(undefined)
    commit((current) => mark(current, 'refine', true, 'AbortError'))
  }

  function refine() {
    const message = text.trim()
    if (!message || disabled || proposal || requestRef.current || getNodesReadOnly()) return
    const fallback = t(($) => $['workflowGenerator.generateFailed'])
    if (typeof model?.provider !== 'string' || typeof model.name !== 'string') {
      setError(t(($) => $['workflowGenerator.modelRequired']))
      return
    }
    let base: WorkflowGraph
    try {
      base = snapshot()
    } catch {
      setError(t(($) => $['workflowGenerator.errors.validationFailed']))
      return
    }
    setPending({ message })
    setError('')
    commit((current) =>
      mark({ ...current, draft: message }, 'refine', false, '', { message, selected }),
    )
    let controller: AbortController
    function finish(reason = '', detail = '') {
      if (requestRef.current !== controller) return false
      timeout.clear()
      requestRef.current = null
      setPending(undefined)
      setError(detail)
      commit((current) => mark(current, 'refine', true, reason, detail ? { issue: detail } : {}))
      return true
    }
    generateWorkflowStream(
      {
        instruction: target
          ? `Selected node ${target.id} (${target.data.title})\n${message}`
          : message,
        mode: 'workflow',
        model_config: { provider: model.provider, name: model.name, mode: 'chat' },
        current_graph: base,
      },
      {
        getAbortController: (c) => {
          controller = c
          requestRef.current = c
          timeout.start(WORKFLOW_GENERATION_TIMEOUT_MS, () => {
            if (
              finish(
                'TimeoutError',
                t(($) => $['workflowGenerator.errors.timeout']),
              )
            )
              c.abort()
          })
        },
        onPlan: (plan) => {
          if (requestRef.current !== controller) return
          setPending({ message, plan: plan.description || plan.title || '' })
        },
        onResult: (response) => {
          if (requestRef.current !== controller) return
          if (response.errors?.length) {
            const diagnostics = response.errors.map((issue) => {
              const node =
                issue.node_id &&
                t(($) => $['workflowGenerator.errors.atNode'], { node: issue.node_id })
              const label = t(workflowGeneratorErrorSelectors[issue.code])
              return [label, node, issue.code === 'INVALID_HTTP_BODY' ? issue.detail : '']
                .filter(Boolean)
                .join(' · ')
            })
            finish(response.errors[0]!.code, [...new Set(diagnostics)].join('\n'))
            return
          }
          if (response.error || !response.graph?.nodes?.length) {
            finish('InvalidResult', fallback)
            return
          }
          if (finish())
            setProposal({ base, next: response.graph, message, summary: response.message })
        },
        onError: () => finish('StreamError', fallback),
        onCompleted: () => finish('IncompleteStream', fallback),
      },
    )
  }

  async function apply() {
    if (!proposal || disabled || getNodesReadOnly() || missing.length) return
    setSaving(true)
    setError('')
    commit((run) => mark(run, 'apply'))
    try {
      const current = snapshot()
      if (
        !isEqual(proposal.base.nodes, current.nodes) ||
        !isEqual(proposal.base.edges, current.edges)
      ) {
        setProposal(undefined)
        throw new Error(t(($) => $['workflowGenerator.errors.hash_collision']))
      }
      const next = proposal.next as GeneratedGraph
      const nodes = initialNodes(next.nodes, next.edges)
      const edges = initialEdges(next.edges, next.nodes)
      if (!graph.setNodes(nodes) || !graph.setEdges(edges))
        throw new Error(t(($) => $['workflowGenerator.applyFailed']))
      saveStateToHistory(WorkflowHistoryEvent.NodeChange)
      showWorkflow()
      setProposal(undefined)
      if (!(await sync(false, { onError: () => {} })))
        throw new Error(t(($) => $['common.draftSaveFailed'], { ns: 'workflow' }))
      setText('')
      commit((run) =>
        mark(
          {
            ...run,
            graph: proposal.next,
            draft: undefined,
            messages: [
              ...messages,
              { id: v4(), text: proposal.message },
              {
                id: v4(),
                assistant: true,
                text: t(($) => $['common.autoSaved'], { ns: 'workflow' }),
              },
            ],
          },
          'apply',
          true,
        ),
      )
    } catch (e) {
      const reason = e instanceof Error ? e.name : 'Error'
      commit((run) => mark(run, 'apply', true, reason))
      setError(e instanceof Error ? e.message : t(($) => $['workflowGenerator.applyFailed']))
    } finally {
      setSaving(false)
    }
  }
  return (
    <>
      <div
        role="log"
        ref={threadRef}
        className="flex min-h-0 grow flex-col gap-3 overflow-y-auto p-4 system-sm-regular wrap-anywhere whitespace-pre-wrap text-text-primary"
      >
        {messages.map((m) => (
          <div
            key={m.id}
            className={
              m.assistant
                ? 'py-1'
                : 'max-w-[90%] self-end rounded-2xl rounded-ee-sm bg-state-accent-active px-4 py-2.5'
            }
          >
            {m.text}
          </div>
        ))}
        <div className="flex items-center gap-2 text-text-secondary">
          <span aria-hidden className="i-ri-checkbox-circle-fill size-4 text-text-success" />
          {enabled
            ? t(($) => $['workflowGenerator.trace.interactive'])
            : t(($) => $['workflowGenerator.phases.building'])}
        </div>
        {(pending || proposal || saving) && (
          <div className="max-w-[90%] self-end rounded-2xl rounded-ee-sm bg-state-accent-active px-4 py-2.5">
            {pending?.message ?? proposal?.message ?? text}
          </div>
        )}
        {pending && (
          <div role="status" className="flex flex-col gap-2 text-text-secondary">
            {pending.plan && <p>{pending.plan}</p>}
            <div className="flex items-center gap-2">
              <span
                aria-hidden
                className="i-ri-loader-4-line size-4 animate-spin motion-reduce:animate-none"
              />
              {pending.plan === undefined
                ? t(($) => $['workflowGenerator.phases.planning'])
                : t(($) => $['workflowGenerator.phases.building'])}
            </div>
          </div>
        )}
        {saving && <div role="status">{t(($) => $['operation.saving'], { ns: 'common' })}</div>}
        {proposal && diff && (
          <div className="rounded-xl bg-background-default p-3">
            {proposal.summary && <p className="mb-2">{proposal.summary}</p>}
            {t(($) => $['workflowGenerator.diff.summary'], {
              added: diff.added.length,
              removed: diff.removed.length,
              changed: diff.changed.length,
            })}
            <ul className="mt-2 system-xs-regular text-text-secondary">
              {proposal.next.nodes
                .filter((n) => diff.added.includes(n.id) || diff.changed.includes(n.id))
                .map((n) => {
                  const url =
                    typeof n.data.url === 'string' && URL.canParse(n.data.url)
                      ? new URL(n.data.url)
                      : null
                  return (
                    <li key={n.id}>
                      {diff.added.includes(n.id) ? '+' : '↻'}{' '}
                      {typeof n.data.title === 'string' ? n.data.title : n.id} {url?.origin}
                    </li>
                  )
                })}
              {proposal.base.nodes
                .filter((n) => diff.removed.includes(n.id))
                .map((n) => (
                  <li key={n.id}>− {typeof n.data.title === 'string' ? n.data.title : n.id}</li>
                ))}
            </ul>
            {!!requiredNames.length && (
              <div className="mt-2 rounded-lg bg-background-section p-2 system-xs-regular">
                {t(($) => $['env.envPanelTitle'], { ns: 'workflow' })}
                {requiredNames.map((name) => (
                  <div key={name} className="mt-1">
                    {name}{' '}
                    {missing.includes(name) &&
                      t(($) => $['common.configureRequired'], { ns: 'workflow' })}
                  </div>
                ))}
                <Button
                  size="sm"
                  className="mt-2"
                  disabled={saving}
                  onClick={() => {
                    showWorkflow()
                    setShowEnvPanel(true)
                  }}
                >
                  {t(($) => $['common.configure'], { ns: 'workflow' })}
                </Button>
              </div>
            )}
            <div className="mt-2 flex justify-end gap-2">
              <Button variant="ghost" disabled={busy} onClick={() => setProposal(undefined)}>
                {t(($) => $['operation.cancel'], { ns: 'common' })}
              </Button>
              <Button
                variant="primary"
                disabled={disabled || !!missing.length}
                onClick={() => void apply()}
              >
                {t(($) => $['workflowGenerator.studioApply'])}
              </Button>
            </div>
          </div>
        )}
      </div>
      {error && (
        <div
          role="alert"
          className="mx-3 max-h-40 overflow-auto p-2 system-xs-regular wrap-anywhere whitespace-pre-wrap text-text-destructive"
        >
          {error}
        </div>
      )}
      {pending && (
        <Button type="button" className="m-3 self-end" onClick={cancel}>
          {t(($) => $['operation.cancel'], { ns: 'common' })}
        </Button>
      )}
      {!busy && !proposal && (
        <form
          onSubmit={(e) => {
            e.preventDefault()
            refine()
          }}
          className="m-3 shrink-0 rounded-2xl border border-divider-regular bg-background-default p-2 shadow-sm focus-within:border-text-accent"
        >
          <label className="block px-2 system-xs-medium text-text-secondary">
            {target?.data.title ??
              t(($) => $['workflowGenerator.refineTitle'], { mode: 'Workflow' })}
            <Textarea
              rows={2}
              maxLength={9500}
              value={text}
              onValueChange={(value) => {
                setText(value)
                setError('')
              }}
              placeholder={t(($) => $['workflowGenerator.refineInstructionPlaceholder'])}
              className="w-full resize-none border-0 bg-transparent shadow-none"
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault()
                  e.currentTarget.form?.requestSubmit()
                }
              }}
            />
          </label>
          <div className="flex justify-end">
            <Button type="submit" variant="primary" disabled={disabled || !text.trim()}>
              {t(($) => $['operation.send'], { ns: 'common' })}
            </Button>
          </div>
        </form>
      )}
    </>
  )
}
