import type { Span } from '../trace'
import { render } from 'vitest-browser-react'
import { Dashboard } from '../dashboard'
import { begin } from '../trace'

it('positions sequential and parallel bars on a shared clock and can exclude human waiting', async () => {
  const span = (stage: string, start_ms: number, duration_ms: number, task = ''): Span => ({
    stage,
    start_ms,
    duration_ms,
    task,
    detail: {},
    round: 1,
    error: '',
  })
  const trace = begin('Summarize and translate')
  trace.spans = [
    span('request', 0, 4000),
    span('planner', 100, 900),
    span('parallel', 1000, 2000),
    span('fragment', 1000, 2000, 'summarize'),
    span('fragment', 1000, 1500, 'translate'),
    span('assemble', 3000, 1000),
    span('await_test', 4000, 15000),
    span('test', 19000, 1000),
  ]
  const screen = await render(<Dashboard trace={trace} />)
  // The position and length of each visible bar encode the measured time, including concurrency.
  const bar = (label: string) => {
    const row = screen.getByTitle(label).first().element().closest('summary')!
    const track = row.querySelector('[aria-hidden="true"]')!
    const bounds = track.getBoundingClientRect()
    const rect = track.lastElementChild!.getBoundingClientRect()
    expect(bounds.width).toBeGreaterThan(0)
    return { start: (rect.left - bounds.left) / bounds.width, width: rect.width / bounds.width }
  }
  expect(bar('planner').start).toBeCloseTo(0.005, 3)
  expect(bar('parallel').start).toBeCloseTo(0.05, 3)
  expect(bar('summarize · fragment').start).toBeCloseTo(bar('translate · fragment').start, 3)
  expect(bar('assemble').start).toBeCloseTo(0.15, 3)
  expect(bar('test').start).toBeCloseTo(0.95, 3)
  await screen.getByRole('button', { name: /trace.active/ }).click()
  expect(bar('parallel').start).toBeCloseTo(0.2, 3)
  expect(bar('parallel').width).toBeCloseTo(0.4, 3)
  expect(bar('assemble').start).toBeCloseTo(0.6, 3)
  expect(bar('test').start).toBeCloseTo(0.8, 3)
})
