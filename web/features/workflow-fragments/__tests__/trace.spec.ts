import type { Span } from '../trace'
import { acceptFrame, begin, metrics, record } from '../trace'

it('distinguishes overlapping inference, interactive time, human waits and the first successful test', () => {
  const span = (
    stage: string,
    start_ms: number,
    duration_ms: number | null,
    task = '',
    error = '',
  ): Span => ({ stage, start_ms, duration_ms, task, error, round: 1, detail: {} })
  const trace = begin('Summarize')
  trace.spans = [
    span('planner', 0, 10),
    span('clarification', 10, 100),
    span('parallel', 110, 60),
    span('model', 110, 60, 'a'),
    span('model', 120, 50, 'b'),
    span('fragment', 110, 60, 'a'),
    span('fragment', 120, 50, 'b'),
    span('canvas', 170, 20),
    span('await_test', 190, 50),
    span('test', 240, 40, '', 'failed'),
    span('await_test', 280, 70),
    span('test', 350, null),
  ]
  expect(metrics(trace).firstSuccess).toBeUndefined()
  const completed = record(trace, span('test', 350, 100))
  expect(metrics(completed)).toMatchObject({
    inference: 110,
    parallel: 60,
    interactive: 190,
    firstSuccess: 450,
    waiting: 220,
    slowest: { task: 'a' },
  })
})

it('aligns streamed spans within their request even when several events arrive together', () => {
  const frame = {
    event: 'plan' as const,
    stage: 'server',
    task: '',
    start_ms: 0,
    duration_ms: null,
    detail: {},
    error: '',
  }
  let trace = begin('Summarize')
  trace = acceptFrame(trace, frame, 40)
  trace = acceptFrame(trace, { ...frame, stage: 'planner', start_ms: 10 }, 55)
  trace = acceptFrame(trace, { ...frame, stage: 'planner', start_ms: 10, duration_ms: 80 }, 145)
  trace = acceptFrame(trace, { ...frame, stage: 'parallel', start_ms: 90, duration_ms: 100 }, 215)
  trace = acceptFrame(trace, { ...frame, event: 'result', duration_ms: 200 }, 225)
  expect(trace.spans.map((s) => [s.stage, s.start_ms, s.duration_ms])).toEqual([
    ['server', 25, 200],
    ['planner', 35, 80],
    ['parallel', 115, 100],
  ])
  const next = acceptFrame({ ...trace, round: 2 }, frame, 1200)
  expect(next.spans.at(-1)?.start_ms).toBe(1200)
  expect(next.spans[0]?.start_ms).toBe(25)
})

it('measures unanswered questions live and excludes only idle gaps across rounds', () => {
  const trace = begin('Orders')
  const span = (stage: string, start_ms: number, duration_ms: number | null, round = 1): Span => ({
    stage,
    start_ms,
    duration_ms,
    round,
    error: '',
    task: '',
    detail: {},
  })
  trace.spans = [span('request', 0, 50), span('clarification', 50, null)]
  expect(metrics(trace, 125)).toMatchObject({ elapsed: 125, clarification: 75, active: 50 })
  trace.spans = [
    span('request', 0, 50),
    span('clarification', 50, 100),
    span('fragment', 60, 60),
    span('request', 150, 40, 2),
    span('clarification', 190, 80, 2),
    span('await_test', 250, 50, 2),
    span('test', 300, 50, 2),
  ]
  expect(metrics(trace)).toMatchObject({
    elapsed: 350,
    clarification: 180,
    awaitTest: 50,
    waiting: 150,
    active: 200,
  })
})
