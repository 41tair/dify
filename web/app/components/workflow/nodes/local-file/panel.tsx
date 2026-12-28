import type { NodePanelProps } from '../../types'
import type { LocalFileData } from './default'
import { Input } from '@langgenius/dify-ui/input'
import { SegmentedControl, SegmentedControlItem } from '@langgenius/dify-ui/segmented-control'
import { Textarea } from '@langgenius/dify-ui/textarea'
import { useTranslation } from 'react-i18next'
import { useNodesReadOnly } from '../../hooks/use-workflow'
import { VarType } from '../../types'
import Field from '../_base/components/field'
import OutputVars, { VarItem } from '../_base/components/output-vars'
import VarReferencePicker from '../_base/components/variable/var-reference-picker'
import useNodeCrud from '../_base/hooks/use-node-crud'

export default function LocalFilePanel({ id, data }: NodePanelProps<LocalFileData>) {
  const { t } = useTranslation(['workflow'])
  const { nodesReadOnly: readOnly } = useNodesReadOnly()
  const { inputs, setInputs } = useNodeCrud<LocalFileData>(id, data)
  const pathLabel = t(($) => $['nodes.localFile.path'])
  const preview = t(($) => $['common.preview'])
  return (
    <>
      <div className="space-y-4 p-4">
        <SegmentedControl<LocalFileData['operation']>
          disabled={readOnly}
          aria-label={t(($) => $['blocks.local-file'])}
          value={inputs.operation}
          onValueChange={(operation) => setInputs({ ...inputs, operation, variables: [] })}
        >
          <SegmentedControlItem value="read">
            {t(($) => $['nodes.localFile.read'])}
          </SegmentedControlItem>
          <SegmentedControlItem value="write">
            {t(($) => $['nodes.localFile.write'])}
          </SegmentedControlItem>
        </SegmentedControl>
        <Field title={pathLabel} required>
          <Input
            aria-label={pathLabel}
            readOnly={readOnly}
            value={inputs.path}
            placeholder="reports/summary.txt"
            onValueChange={(path) => setInputs({ ...inputs, path })}
          />
        </Field>
        {inputs.operation === 'read' ? (
          <Field title={preview}>
            <Textarea
              aria-label={preview}
              readOnly={readOnly}
              value={inputs.mock_content}
              onValueChange={(mock_content) => setInputs({ ...inputs, mock_content })}
            />
          </Field>
        ) : (
          <Field title={t(($) => $['nodes.common.inputVars'])} required>
            <VarReferencePicker
              nodeId={id}
              readonly={readOnly}
              isShowNodeName
              value={inputs.variables[0]?.value_selector ?? []}
              filterVar={(v) => v.type === VarType.string}
              onChange={(value) => {
                if (Array.isArray(value))
                  setInputs({
                    ...inputs,
                    variables: [{ variable: 'content', value_selector: value }],
                  })
              }}
            />
          </Field>
        )}
        <p className="body-xs-regular text-text-tertiary">
          {t(($) => $['blocksAbout.local-file'])}
        </p>
      </div>
      <OutputVars>
        <VarItem
          name="output"
          type="string"
          description={
            inputs.operation === 'read'
              ? t(($) => $['nodes.docExtractor.outputVars.text'])
              : pathLabel
          }
        />
      </OutputVars>
    </>
  )
}
