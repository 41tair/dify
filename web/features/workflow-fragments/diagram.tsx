import type { Milestone } from './business-flow'
import type { FlowStep } from './plan'
import type { Trace } from './trace'
import type { NodeTracing } from '@/types/workflow'
import { Button } from '@langgenius/dify-ui/button'
import { cn } from '@langgenius/dify-ui/cn'
import { useId, useLayoutEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { describeFlow } from './business-flow'
import styles from './diagram.module.css'

// Measure the business milestones only. React Flow can be panned or zoomed independently.
function useConnectors(layout: string) {
  const mapRef = useRef<HTMLDivElement>(null)
  const [lines, setLines] = useState<{ key: string; d: string }[]>([])
  useLayoutEffect(() => {
    const map = mapRef.current
    if (!map || !layout) return
    const cards = Array.from(map.querySelectorAll<HTMLElement>('[data-milestone]'))
    function draw() {
      if (!map?.offsetWidth) return
      const horizontal = getComputedStyle(map).flexDirection === 'row'
      const rtl = getComputedStyle(map).direction === 'rtl'
      const byId = new Map(cards.map((card) => [card.dataset.milestone, card]))
      const paths = []
      const gap = Number.parseFloat(getComputedStyle(map).rowGap) || 0
      for (const card of cards) {
        for (const source of card.dataset.sources?.split(' ') ?? []) {
          const parent = byId.get(source)
          if (!parent) continue
          const key = [source, card.dataset.milestone].join('>')
          if (horizontal) {
            const x = parent.offsetLeft + (rtl ? 0 : parent.offsetWidth)
            const end = card.offsetLeft + (rtl ? card.offsetWidth + 4 : -4)
            paths.push({ key, d: `M${x} ${parent.offsetTop + parent.offsetHeight / 2} H${end}` })
          } else {
            const x = parent.offsetLeft + parent.offsetWidth / 2
            const y = parent.offsetTop + parent.offsetHeight
            const end = card.offsetLeft + card.offsetWidth / 2
            const bottom = card.offsetTop - 4
            // A dependency can skip a whole row. Route around the intervening cards.
            if (bottom - y > gap) {
              const lane = x < map.offsetWidth / 2 ? -8 : map.offsetWidth + 8
              const points = [
                `M${x} ${y}`,
                `V${y + gap / 2}`,
                `H${lane}`,
                `V${bottom - gap / 2}`,
                `H${end}`,
                `V${bottom}`,
              ]
              paths.push({ key, d: points.join(' ') })
              continue
            }
            const mid = (bottom + y) / 2
            const control = [x, mid, end, mid, end, bottom].join(' ')
            paths.push({ key, d: `M${x} ${y} C${control}` })
          }
        }
      }
      setLines(paths)
    }
    const observer = new ResizeObserver(draw)
    observer.observe(map)
    for (const card of cards) observer.observe(card)
    draw()
    return () => observer.disconnect()
  }, [layout])
  return { mapRef, lines }
}

function iconFor(item: Milestone) {
  if (item.kind === 'decision') return 'i-ri-git-branch-line text-util-colors-orange-orange-600'
  if (item.kind === 'path') return 'i-ri-corner-down-right-line text-util-colors-orange-orange-600'
  if (item.kind === 'end') return 'i-ri-flag-fill text-text-success'
  if (item.kind === 'start')
    return /excel|xlsx/i.test(item.title)
      ? 'i-ri-file-excel-fill text-util-colors-green-green-600'
      : 'i-ri-inbox-archive-line text-text-accent'
  if (/drive/i.test(item.title)) return 'i-ri-drive-fill text-util-colors-blue-blue-600'
  if (/pdf/i.test(item.title)) return 'i-ri-file-pdf-2-fill text-util-colors-red-red-600'
  return 'i-ri-sparkling-line text-util-colors-violet-violet-600'
}

type Props = {
  trace: Trace
  steps: FlowStep[]
  onLocate?: (id: string) => void
  runs?: NodeTracing[]
}

export function BusinessDiagram({ trace, steps, onLocate, runs }: Props) {
  const { t } = useTranslation(['workflow', 'workflowGenerator', 'runLog'])
  const labels = {
    input: t(($) => $['common.input']),
    output: t(($) => $['common.output']),
    link: t(($) => $['nodes.note.editor.link']),
  }
  const { title, rows } = describeFlow(trace, steps, labels)
  const [selected, setSelected] = useState('')
  const active = rows.flat().find((item) => item.id === selected)
  const linked = active?.steps.flatMap((s) => s.nodes) ?? []
  const events = runs?.filter((run) => linked.some((node) => node.id === run.node_id))
  const markerId = useId()
  const { mapRef, lines } = useConnectors(
    JSON.stringify(
      rows.map((row) =>
        row.map((item) => [
          item.id,
          item.sources,
          !!onLocate && item.steps.some((s) => s.nodes.length),
        ]),
      ),
    ),
  )
  const columns = Math.max(1, ...rows.map((row) => row.length))
  const linear =
    columns === 1 && rows.length <= 4 && rows.every((row, i) => !i || row[0]?.sources.length === 1)
  const count = steps.filter((step) => step.done).length
  return (
    <div className={cn(styles.surface, 'flex min-h-full flex-col bg-background-section')}>
      <div className="mx-auto my-auto w-full max-w-360 px-4 py-4 @lg:px-8 @lg:py-8 @3xl:px-12">
        <div className="mx-auto mb-4 flex max-w-3xl flex-col items-center gap-3 text-center @lg:mb-8">
          <h2 className="text-xl font-semibold tracking-tight text-balance wrap-anywhere text-text-primary @2xl:text-2xl">
            {title}
          </h2>
          {count < steps.length && (
            <div className="flex items-center gap-2 system-xs-medium text-text-secondary">
              <progress
                className="h-1 w-28 accent-current"
                value={count}
                max={steps.length}
                aria-label={t(($) => $['workflowGenerator.phases.building'], {
                  ns: 'workflowGenerator',
                })}
              />
              {count} / {steps.length}
            </div>
          )}
        </div>
        <div className={styles.viewport} data-business-scroll>
          <div
            ref={mapRef}
            className={styles.map}
            data-linear={linear}
            style={{ minWidth: columns > 2 ? `${columns * 156}px` : undefined }}
          >
            <svg
              className="pointer-events-none absolute inset-0 size-full overflow-visible text-text-quaternary"
              aria-hidden
            >
              <defs>
                <marker
                  id={markerId}
                  markerWidth="6"
                  markerHeight="8"
                  refX="5"
                  refY="4"
                  orient="auto"
                >
                  <path d="M0 0 L5 4 L0 8" fill="none" stroke="currentColor" strokeWidth="1.25" />
                </marker>
              </defs>
              {lines.map(({ key, d }) => (
                <path
                  key={key}
                  d={d}
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinejoin="round"
                  markerEnd={`url(#${markerId})`}
                />
              ))}
            </svg>
            {rows.map((row) => (
              <div className={styles.row} key={row[0]?.id} data-branches={row.length > 1}>
                {row.map((item) => {
                  const { kind, id } = item
                  const failed = item.steps.some((step) => step.error)
                  const loading = item.steps.some((step) => step.active)
                  const interactive = !!onLocate && item.steps.some((step) => step.nodes.length)
                  const caption =
                    kind === 'path'
                      ? item.description
                      : kind === 'decision'
                        ? t(($) => $['common.branch'])
                        : kind === 'start'
                          ? labels.input
                          : kind === 'end'
                            ? labels.output
                            : row.length > 1
                              ? t(($) => $['common.parallel'])
                              : null
                  const content = (
                    <>
                      <span
                        aria-hidden
                        className={cn(
                          'flex size-11 shrink-0 items-center justify-center rounded-xl',
                          kind === 'decision' || kind === 'path'
                            ? 'bg-state-warning-hover'
                            : kind === 'end'
                              ? 'bg-state-success-hover'
                              : 'bg-background-section',
                        )}
                      >
                        <span
                          className={cn(
                            'size-6',
                            failed
                              ? 'i-ri-error-warning-fill text-text-destructive'
                              : loading
                                ? 'i-ri-loader-4-line animate-spin text-text-accent motion-reduce:animate-none'
                                : iconFor(item),
                          )}
                        />
                      </span>
                      <span className="flex min-w-0 flex-col gap-1 wrap-anywhere">
                        {caption && (
                          <span
                            className={cn(
                              'system-xs-medium text-text-tertiary',
                              kind === 'path' && 'text-text-warning-secondary',
                            )}
                          >
                            {caption}
                          </span>
                        )}
                        <span className="text-[15px] leading-6 font-semibold text-text-primary">
                          {item.title}
                        </span>
                        {kind !== 'path' && item.description && (
                          <span className="system-sm-regular text-text-secondary">
                            {item.description}
                          </span>
                        )}
                      </span>
                    </>
                  )
                  const props = { 'data-milestone': id, 'data-sources': item.sources.join(' ') }
                  return interactive ? (
                    <button
                      key={id}
                      {...props}
                      type="button"
                      data-interactive="true"
                      data-active={active === item}
                      aria-expanded={active === item}
                      className={cn(
                        styles.card,
                        'focus-visible:outline-2 focus-visible:outline-text-accent',
                      )}
                      onClick={() => setSelected(active === item ? '' : id)}
                    >
                      {content}
                    </button>
                  ) : (
                    <div key={id} {...props} className={styles.card}>
                      {content}
                    </div>
                  )
                })}
              </div>
            ))}
          </div>
        </div>
        {active && onLocate && linked.length > 0 && (
          <div className="sticky bottom-2 z-10 mx-auto mt-6 max-h-52 max-w-xl overflow-auto rounded-xl border border-divider-regular bg-background-default p-4 shadow-xs">
            <div className="mb-2 system-sm-semibold text-text-primary">{active.title}</div>
            <div className="flex flex-wrap gap-2">
              {linked.map((node) => (
                <Button
                  size="sm"
                  variant="secondary"
                  className="max-w-full"
                  key={node.id}
                  onClick={() => onLocate(node.id)}
                >
                  <span className="i-ri-focus-3-line size-4" aria-hidden />
                  <span className="truncate">{node.title}</span>
                </Button>
              ))}
            </div>
            {events?.map((event) => (
              <details key={event.id} className="mt-3 system-xs-regular text-text-secondary">
                <summary className="cursor-pointer">
                  {event.title} · {event.status} · {t(($) => $.result, { ns: 'runLog' })}
                </summary>
                <pre className="max-h-48 overflow-auto whitespace-pre-wrap">
                  {event.error || JSON.stringify(event.outputs, null, 2)}
                </pre>
              </details>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}
