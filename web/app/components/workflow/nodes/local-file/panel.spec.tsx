import type { LocalFileData } from './default'
import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useNodes } from 'reactflow'
import { createNode } from '@/app/components/workflow/__tests__/fixtures'
import { renderWorkflowFlowComponent } from '@/app/components/workflow/__tests__/workflow-test-env'
import { consoleQuery } from '@/service/console'
import { createConsoleQueryWrapper } from '@/test/console/query-data'
import { seedToolProviders } from '@/test/console/tool-providers'
import { BlockEnum } from '../../types'
import Panel from './panel'

const data: LocalFileData = {
  type: BlockEnum.LocalFile,
  title: 'Local file',
  desc: '',
  operation: 'read',
  path: '',
  mock_content: '',
  variables: [],
}

function ConnectedPanel() {
  const nodes = useNodes<LocalFileData>()
  return (
    <Panel
      id="file"
      data={nodes[0]?.data ?? data}
      panelProps={{
        getInputVars: () => [],
        toVarInputs: () => [],
        runInputData: {},
        runInputDataRef: { current: {} },
        setRunInputData: vi.fn(),
        runResult: null,
      }}
    />
  )
}

it('keeps the path while switching from preview text to a write variable', async () => {
  const user = userEvent.setup()
  const { queryClient } = createConsoleQueryWrapper()
  seedToolProviders(queryClient, {
    builtInTools: [],
    customTools: [],
    workflowTools: [],
    mcpTools: [],
  })
  queryClient.setQueryData(consoleQuery.spec.schemaDefinitions.get.queryKey(), [])
  renderWorkflowFlowComponent(<ConnectedPanel />, {
    queryClient,
    nodes: [createNode({ id: 'file', data })],
  })
  await user.type(
    screen.getByRole('textbox', { name: 'workflow.nodes.localFile.path' }),
    'note.txt',
  )
  await user.type(screen.getByRole('textbox', { name: 'workflow.common.preview' }), 'test')
  await user.click(screen.getByRole('radio', { name: 'workflow.nodes.localFile.write' }))
  expect(screen.getByRole('textbox', { name: 'workflow.nodes.localFile.path' })).toHaveValue(
    'note.txt',
  )
  expect(screen.queryByRole('textbox', { name: 'workflow.common.preview' })).not.toBeInTheDocument()
  expect(screen.getByText('workflow.nodes.common.inputVars')).toBeInTheDocument()
})
