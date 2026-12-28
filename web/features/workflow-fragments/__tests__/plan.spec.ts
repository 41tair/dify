import { businessSteps } from '../plan'
import { begin, record } from '../trace'

it('links compiler ids to live nodes and reads the current canvas edges after manual edits', () => {
  const trace = begin('Convert and upload')
  const frame = { task: '', error: '', start_ms: 0, duration_ms: 5 }
  const plan = record(trace, {
    ...frame,
    stage: 'planner',
    detail: {
      tasks: [
        { id: 'convert', goal: 'Produce a PDF', sources: ['input'] },
        { id: 'upload', goal: 'Send file', sources: ['convert'] },
      ],
    },
  })
  const mapped = record(plan, {
    ...frame,
    stage: 'ids',
    detail: { upload: ['3000'], convert: ['2000'] },
  })
  const steps = businessSteps(
    mapped,
    [
      { id: '2000', type: 'tool', title: 'Convert' },
      { id: '2000-file', type: 'list-operator', title: 'Select PDF' },
      { id: 'extra', type: 'code', title: 'Verify' },
      { id: '3000', type: 'tool', title: 'Upload' },
    ],
    [
      { source: '2000', target: '2000-file' },
      { source: '2000-file', target: 'extra' },
      { source: 'extra', target: '3000' },
    ],
  )
  expect(steps[0]?.nodes.map((node) => node.id)).toEqual(['2000', '2000-file'])
  expect(steps.find((step) => step.id === 'upload')?.sources).toEqual(['node:extra'])
  expect(steps.find((step) => step.id === 'node:extra')?.sources).toEqual(['convert'])
})
