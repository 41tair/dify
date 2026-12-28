'use client'

import type { FragmentWorkflowEventResponse as Frame } from '@dify/contracts/api/console/workflow-generate/types.gen'
import type { Trace } from './trace'
import type { GeneratedGraph } from '@/app/components/workflow/workflow-generator/types'
import { Button } from '@langgenius/dify-ui/button'
import { Textarea } from '@langgenius/dify-ui/textarea'
import { useTimeout } from '@langgenius/dify-ui/use-timeout'
import { useSuspenseQuery } from '@tanstack/react-query'
import { useAtomValue } from 'jotai'
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useStudioListHref } from '@/app/components/apps/list-navigation-state'
import { TextLink } from '@/app/components/base/text-link'
import { applyToNewApp } from '@/app/components/workflow/workflow-generator/apply'
import {
  workspacePermissionKeysAtom,
  workspacePermissionKeysLoadingAtom,
} from '@/context/permission-state'
import { currentWorkspaceIdAtom } from '@/context/workspace-state'
import { userProfileQueryOptions } from '@/features/account-profile/client'
import { systemFeaturesQueryOptions } from '@/features/system-features/client'
import Link from '@/next/link'
import { useRouter } from '@/next/navigation'
import { consoleClient } from '@/service/console'
import { streamGeneratorEvents } from '@/service/event-stream'
import { getRedirectionPath } from '@/utils/app-redirection'
import { hasPermission } from '@/utils/permission'
import { Dashboard } from './dashboard'
import { failedValidation } from './plan'
import { acceptFrame, begin, finishOpen, isRepairing, mark, save, useTraceHistory } from './trace'
import { Split, Workspace } from './workspace'

export default function Composer() {
  const workspace = useAtomValue(currentWorkspaceIdAtom)
  const permissions = useAtomValue(workspacePermissionKeysAtom)
  const loading = useAtomValue(workspacePermissionKeysLoadingAtom)
  const { t } = useTranslation(['app', 'common'])
  const back = useStudioListHref('/apps')
  const {
    data: { profile },
  } = useSuspenseQuery(userProfileQueryOptions())
  const scope = `${workspace}:${profile.id}`
  if (!workspace || loading) return null
  if (!hasPermission(permissions, 'app.create_and_management')) {
    return (
      <div className="m-auto flex flex-col items-center gap-4">
        <h1>{t(($) => $.noAccessResourcePermission)}</h1>
        <TextLink render={<Link href={back} />}>
          {t(($) => $['operation.back'], { ns: 'common' })}
        </TextLink>
      </div>
    )
  }
  return <GenerationForm key={scope} scope={scope} back={back} />
}

function GenerationForm({ scope, back }: { scope: string; back: string }) {
  const { t } = useTranslation([
    'workflowGenerator',
    'workflow',
    'common',
    'modelProvider',
    'app',
    'runLog',
    'appAnnotation',
  ])
  const router = useRouter()
  const { data: features } = useSuspenseQuery(systemFeaturesQueryOptions())
  const [turns, setTurns] = useState<
    { id: string; message: string; question: string; options: string[] }[]
  >([])
  const [view, setView] = useState('flow')
  const [width, setWidth] = useState(392)
  const preferencesRef = useRef({ view, width, draft: '' })
  const [manual, setManual] = useState(false)
  const [showTrace, setShowTrace] = useState(false)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const threadRef = useRef<HTMLDivElement>(null)
  const composingRef = useRef(false)
  const compositionEnd = useTimeout()
  const titleId = useId()
  const lastTurn = turns.at(-1)
  const question = lastTurn?.question
  const choices = lastTurn?.options ?? []
  const [pending, setPending] = useState(false)
  const choosing = choices.length > 0 && !manual && !pending
  const [text, setText] = useState('')
  const [active, setActive] = useState<Trace>()
  const history = useTraceHistory(scope)
  const [error, setError] = useState('')
  const requestRef = useRef<AbortController | null>(null)
  useEffect(() => () => requestRef.current?.abort(), [])

  useLayoutEffect(() => {
    const viewport = threadRef.current
    if (viewport) viewport.scrollTop = viewport.scrollHeight
    if (!pending && !choosing && turns.length > 0) inputRef.current?.focus({ preventScroll: true })
  }, [pending, turns, choosing])

  function submit(choice?: string) {
    const message = (choice ?? text).trim()
    if (pending && active?.graph) return
    if (!message) {
      setError(t(($) => $['workflowGenerator.instructionRequired']))
      return
    }
    const previous = pending || active?.question ? active : undefined
    const instruction = previous
      ? [previous.instruction, previous.question, message].filter(Boolean).join('\n')
      : [...turns.flatMap((turn) => [turn.message, turn.question]), message].join('\n')
    if (instruction.length > 10000) {
      setError(t(($) => $['workflowGenerator.errors.INSTRUCTION_TOO_LONG']))
      return
    }
    if (previous) requestRef.current?.abort()
    let run: Trace = previous
      ? {
          ...(pending
            ? finishOpen(previous, 'Superseded')
            : finishOpen(
                mark(previous, 'clarification', true, '', { answer: message }),
                'Superseded',
              )),
          round: previous.round + 1,
          instruction,
          question: undefined,
        }
      : begin(instruction)
    run.messages = [
      ...(previous?.messages ??
        turns.flatMap((turn) => [
          { id: turn.id, text: turn.message },
          { id: `${turn.id}-q`, text: turn.question, assistant: true },
        ])),
      { id: `${run.id}-${run.round}`, text: message },
    ]
    const fallback = t(($) => $['workflowGenerator.generateFailed'])
    const update = (value: Trace) => {
      run = value
      setActive(value)
    }
    function archive() {
      save(scope, { ...run, ...preferencesRef.current })
    }
    function fail(reason: string) {
      update(finishOpen(run, reason))
      archive()
      setError(reason)
      setPending(false)
      setManual(true)
      setText(turns.length ? message : instruction)
    }
    setError('')
    preferencesRef.current.draft = ''
    setText('')
    setPending(true)
    update(mark(mark(run, 'request'), 'response'))
    let received = false
    let settled = false
    let cancelled = false
    async function apply(frame: Frame) {
      if (!frame.graph?.nodes.length) {
        fail(t(($) => $['workflowGenerator.errors.validationFailed']))
        return
      }
      let stage = ''
      try {
        const app = await applyToNewApp({
          mode: 'workflow',
          instruction: run.instruction,
          appName: frame.app_name,
          graph: frame.graph as GeneratedGraph,
          onStage(next) {
            if (stage) update(mark(run, stage, true, next === 'rollback' ? 'DraftSyncError' : ''))
            stage = next
            update(mark(run, next))
          },
        })
        update(mark({ ...run, appId: app.appId }, stage, true))
        if (requestRef.current?.signal.aborted) {
          archive()
          return
        }
        update(mark(run, 'load'))
        archive()
        router.push(
          getRedirectionPath(
            { id: app.appId, mode: app.appMode, permission_keys: app.permissionKeys },
            { isRbacEnabled: features.rbac_enabled },
          ),
        )
      } catch (e) {
        if (stage === 'rollback')
          update(
            mark(
              run,
              stage,
              true,
              e instanceof Error && e.name === 'WorkflowApplyOrphanError' ? e.name : '',
            ),
          )
        fail(e instanceof Error ? e.message : t(($) => $['workflowGenerator.applyFailed']))
      }
    }
    let asked = false
    function ask(prompt: string, options: string[]) {
      asked = true
      update(
        mark(
          {
            ...run,
            question: prompt,
            messages: [
              ...(run.messages ?? []),
              { id: `${run.id}-q${run.round}`, text: prompt, assistant: true },
            ],
          },
          'clarification',
          false,
          '',
          { question: prompt, options },
        ),
      )
      setManual(false)
      setTurns([
        ...turns,
        {
          id: `${run.id}-${run.round}`,
          message: instruction
            .slice(turns.flatMap((turn) => [turn.message, turn.question]).join('\n').length)
            .trim(),
          question: prompt,
          options,
        },
      ])
      setPending(false)
      archive()
    }
    function streamFailed(reason: string) {
      if (settled || cancelled) return
      settled = true
      if (!asked) {
        fail(reason)
        return
      }
      // The decision still stands if speculative fragment generation was interrupted.
      const finished = finishOpen(run, reason)
      update({
        ...finished,
        spans: finished.spans.map((span, i) =>
          span.stage === 'clarification' ? run.spans[i]! : span,
        ),
      })
      archive()
    }
    streamGeneratorEvents<Frame, Frame>(
      (options) =>
        consoleClient.workflowGenerate.fragments.post(
          { body: { instruction: run.instruction } },
          options,
        ),
      {
        getAbortController: (controller) => {
          requestRef.current = controller
          controller.signal.addEventListener(
            'abort',
            () => {
              cancelled = true
              if (!settled || run.question) save(scope, finishOpen(run, 'AbortError'))
            },
            { once: true },
          )
        },
        onPlan(frame) {
          if (cancelled || settled) return
          if (!received) {
            received = true
            update(mark(run, 'response', true))
          }
          update(acceptFrame(run, frame))
          if (
            frame.stage === 'planner' &&
            Array.isArray(frame.detail.tasks) &&
            frame.duration_ms !== null &&
            !frame.error
          )
            update(mark(run, 'flow', true))
          const { question, options } = frame.detail
          if (
            frame.stage === 'planner' &&
            !frame.error &&
            !asked &&
            typeof question === 'string' &&
            Array.isArray(options) &&
            options.length === 3 &&
            options.every((value) => typeof value === 'string')
          ) {
            ask(question, options)
          }
        },
        onResult(frame) {
          if (cancelled || settled || requestRef.current?.signal.aborted) return
          settled = true
          const turnQuestion = run.question
          update(mark(acceptFrame(run, frame), 'request', true, frame.error))
          if (asked) {
            update({ ...run, question: turnQuestion })
            archive()
            return
          }
          if (frame.error) {
            const resolveFailed = run.spans.some(
              (s) => s.round === run.round && s.stage === 'resolve' && s.error,
            )
            if (resolveFailed && frame.error === 'ProviderTokenNotInitError') {
              fail(t(($) => $['modelProvider.noneConfigured'], { ns: 'modelProvider' }))
              return
            }
            if (
              !resolveFailed &&
              ['ValidationError', 'InvalidFragmentError'].includes(frame.error)
            ) {
              const issue = failedValidation(run, frame.error)
              fail(
                [t(($) => $['workflowGenerator.errors.validationFailed']), issue]
                  .filter(Boolean)
                  .join(' · '),
              )
              return
            }
            fail(resolveFailed ? t(($) => $['workflowGenerator.errors.MODEL_ERROR']) : fallback)
          } else if (frame.question) {
            const options = frame.options ?? []
            ask(frame.question, options)
          } else void apply(frame)
        },
        onError: (message) => streamFailed(message || fallback),
        onCompleted: () => streamFailed(fallback),
      },
    )
  }
  const title = t(($) => $['workflowGenerator.title'], {
    mode: t(($) => $['workflowGenerator.modes.workflow']),
  })
  const tracing = t(($) => $.tracing, { ns: 'runLog' })
  const saving = pending && !!active?.graph
  const historyItems = history.filter((item) => item.id !== active?.id)
  const building = active?.spans.some((s) => s.round === active.round && s.stage === 'parallel')
  const historyPanel = historyItems.length > 0 && (
    <details className="mt-2 system-xs-regular text-text-secondary" open={!active}>
      <summary className="cursor-pointer">
        {t(($) => $['common.runHistory'], { ns: 'workflow' })}
      </summary>
      {historyItems.map((trace) => (
        <HistoryEntry key={trace.id} trace={trace} />
      ))}
    </details>
  )
  const left = (
    <div className="flex min-h-0 grow flex-col bg-background-body text-text-primary">
      <div className="flex h-12 shrink-0 items-center gap-3 border-b border-divider-subtle bg-background-default px-4 max-lg:h-10">
        <Link
          href={back}
          className="flex size-8 shrink-0 items-center justify-center rounded-lg text-text-secondary hover:bg-state-base-hover focus-visible:outline-2"
          aria-label={t(($) => $['operation.back'], { ns: 'common' })}
        >
          <span aria-hidden className="i-ri-arrow-left-line size-5 rtl:rotate-180" />
        </Link>
        <h1 id={titleId} className="truncate system-md-semibold">
          {title}
        </h1>
        {(active || history.length > 0) && (
          <Button
            className="ms-auto shrink-0"
            variant={showTrace ? 'secondary' : 'ghost'}
            aria-expanded={showTrace}
            onClick={() => setShowTrace(!showTrace)}
          >
            <span aria-hidden className="i-ri-history-line size-4" />
            {tracing}
          </Button>
        )}
      </div>
      <div className="flex min-h-0 grow flex-col-reverse lg:flex-row">
        <div className="mx-auto flex min-h-0 w-full max-w-3xl grow flex-col px-4">
          <div
            className="flex min-h-0 grow flex-col overflow-y-auto overscroll-contain"
            ref={threadRef}
          >
            {!pending && !question && (
              <div className="m-auto flex w-full flex-col items-center gap-4 py-8 text-center">
                <span
                  aria-hidden
                  className="flex size-12 items-center justify-center rounded-2xl bg-state-accent-active text-text-accent"
                >
                  <span className="i-ri-sparkling-line size-6" />
                </span>
                <h2 className="text-2xl font-semibold tracking-tight">
                  {t(($) => $['newApp.starter.workflowTitle'], { ns: 'app' })}
                </h2>
                <div className="flex flex-wrap justify-center gap-2">
                  {[
                    t(($) => $['newApp.starter.translate'], { ns: 'app' }),
                    t(($) => $['workflowGenerator.examples.workflow.translate']),
                    t(($) => $['newApp.starter.tickets'], { ns: 'app' }),
                  ].map((example) => (
                    <Button
                      key={example}
                      size="sm"
                      variant="secondary"
                      onClick={() => {
                        setText(example)
                        inputRef.current?.focus()
                      }}
                    >
                      {example}
                    </Button>
                  ))}
                </div>
              </div>
            )}
            <div
              role="log"
              aria-labelledby={titleId}
              className="mt-auto flex flex-col gap-5 py-5 text-sm leading-6 wrap-anywhere whitespace-pre-wrap"
            >
              {!pending &&
                turns.map((turn) => (
                  <div className="flex flex-col gap-5" key={turn.id}>
                    <div className="max-w-[85%] self-end rounded-2xl rounded-ee-sm bg-state-accent-active px-4 py-2.5">
                      {turn.message}
                    </div>
                    <div className="flex items-start gap-3">
                      <span
                        aria-hidden
                        className="mt-0.5 i-ri-sparkling-line size-5 shrink-0 text-text-accent"
                      />
                      <p>{turn.question}</p>
                    </div>
                  </div>
                ))}
              {pending && (
                <>
                  {active?.messages?.map((item) => (
                    <div
                      key={item.id}
                      className={
                        item.assistant
                          ? 'text-text-secondary'
                          : 'max-w-[85%] self-end rounded-2xl rounded-ee-sm bg-state-accent-active px-4 py-2.5'
                      }
                    >
                      {item.text}
                    </div>
                  ))}
                  <div className="flex items-center gap-2 text-text-secondary">
                    <span
                      aria-hidden
                      className="i-ri-loader-4-line size-4 animate-spin motion-reduce:animate-none"
                    />
                    {active && isRepairing(active)
                      ? t(($) => $['nodes.common.retry.retrying'], { ns: 'workflow' })
                      : building
                        ? t(($) => $['workflowGenerator.phases.building'])
                        : t(($) => $['workflowGenerator.phases.planning'])}
                  </div>
                </>
              )}
            </div>
          </div>
          <form
            hidden={saving}
            aria-labelledby={titleId}
            className="mb-4 max-h-[70%] shrink-0 overflow-auto rounded-2xl border border-divider-regular bg-background-default p-2 shadow-md focus-within:border-text-accent lg:mb-5"
            onSubmit={(e) => {
              e.preventDefault()
              submit()
            }}
          >
            {choosing && !pending && (
              <div role="group" aria-label={question} className="flex flex-col gap-1.5 pb-2">
                {[...choices, null].map((option, index) => (
                  <Button
                    type="button"
                    key={option === null ? 'custom' : `choice-${option}`}
                    variant="ghost"
                    className="h-auto min-h-11 w-full justify-start gap-3 px-3 py-2 text-start whitespace-normal"
                    onClick={() => {
                      if (option !== null) {
                        submit(option)
                        return
                      }
                      setError('')
                      setManual(true)
                    }}
                  >
                    <span className="inline-flex size-6 shrink-0 items-center justify-center rounded-md bg-state-accent-active system-sm-semibold text-text-accent">
                      {String.fromCharCode(65 + index)}
                    </span>
                    <span className="min-w-0 wrap-anywhere">
                      {option ?? t(($) => $['workflowGenerator.customAnswer'])}
                    </span>
                  </Button>
                ))}
              </div>
            )}
            {!choosing && (
              <Textarea
                ref={inputRef}
                rows={2}
                className="min-h-16 w-full resize-none border-0 bg-transparent shadow-none"
                aria-label={question || t(($) => $['workflowGenerator.instruction'])}
                value={text}
                onValueChange={(value) => {
                  if (pending) preferencesRef.current.draft = value
                  setText(value)
                }}
                required
                readOnly={saving}
                maxLength={10000}
                placeholder={
                  question || pending
                    ? t(($) => $['editModal.answerPlaceholder'], { ns: 'appAnnotation' })
                    : t(($) => $['workflowGenerator.instructionPlaceholder'])
                }
                onCompositionStart={() => {
                  compositionEnd.clear()
                  composingRef.current = true
                }}
                onCompositionEnd={() => {
                  compositionEnd.start(50, () => {
                    composingRef.current = false
                  })
                }}
                onKeyDown={(event) => {
                  if (
                    event.key !== 'Enter' ||
                    event.shiftKey ||
                    event.nativeEvent.isComposing ||
                    composingRef.current
                  )
                    return
                  event.preventDefault()
                  event.currentTarget.form?.requestSubmit()
                }}
              />
            )}
            {error && (
              <span
                className="block max-h-32 overflow-auto px-2 system-sm-regular wrap-anywhere text-text-destructive"
                role="alert"
              >
                {error}
              </span>
            )}
            <div className="flex items-center justify-end gap-2">
              {manual && !pending && (
                <Button
                  type="button"
                  className="me-auto"
                  variant="ghost"
                  onClick={() => {
                    setManual(false)
                    setError('')
                  }}
                >
                  <span aria-hidden className="i-ri-arrow-left-line size-4 rtl:rotate-180" />
                  {t(($) => $['operation.back'], { ns: 'common' })}
                </Button>
              )}
              {active && !pending && (
                <Button
                  type="button"
                  variant="ghost"
                  onClick={() => {
                    if (active.question) {
                      requestRef.current?.abort()
                      save(scope, finishOpen(active, 'Reset'))
                    }
                    setTurns([])
                    setManual(false)
                    setActive(undefined)
                    setText('')
                    setError('')
                    setShowTrace(false)
                    inputRef.current?.focus()
                  }}
                >
                  {t(($) => $['operation.reset'], { ns: 'common' })}
                </Button>
              )}
              {!choosing && (
                <Button type="submit" variant="primary" loading={saving} disabled={!text.trim()}>
                  {question || pending
                    ? t(($) => $['operation.send'], { ns: 'common' })
                    : t(($) => $['workflowGenerator.generate'])}
                  <span aria-hidden className="i-ri-arrow-up-line size-4" />
                </Button>
              )}
            </div>
          </form>
        </div>
      </div>
    </div>
  )
  return (
    <Split
      width={width}
      onWidth={(value) => {
        preferencesRef.current.width = value
        setWidth(value)
      }}
      left={left}
    >
      {active ? (
        <Workspace
          trace={active}
          error={error}
          debug={showTrace}
          onCloseDebug={() => setShowTrace(false)}
          view={view}
          onView={(value) => {
            preferencesRef.current.view = value
            setView(value)
          }}
          history={historyPanel}
          result={
            <div className="flex h-full items-center justify-center p-4 system-sm-medium text-text-tertiary">
              {active.question || error || t(($) => $['workflowGenerator.phases.building'])}
            </div>
          }
        />
      ) : (
        showTrace && <aside className="min-h-0 flex-1 overflow-auto p-4">{historyPanel}</aside>
      )}
    </Split>
  )
}

function HistoryEntry({ trace }: { trace: Trace }) {
  const [open, setOpen] = useState(false)
  return (
    <details
      className="mt-2 border-t border-divider-subtle pt-2"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary className="cursor-pointer truncate">
        {new Date(trace.origin).toLocaleString()} · {trace.instruction}
      </summary>
      {open && <Dashboard trace={trace} />}
    </details>
  )
}
