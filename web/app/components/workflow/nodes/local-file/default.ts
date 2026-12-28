import type { TFunction } from 'i18next'
import type { CommonNodeType, NodeDefault, Variable } from '../../types'
import { BlockClassification } from '../../block-selector/types'
import { BlockEnum } from '../../types'
import { genNodeMetaData } from '../../utils/gen-node-meta-data'

export type LocalFileData = CommonNodeType & {
  operation: 'read' | 'write'
  path: string
  mock_content: string
  variables: Variable[]
}

const localFile: NodeDefault<LocalFileData> = {
  metaData: genNodeMetaData({
    classification: BlockClassification.Transform,
    sort: 5,
    type: BlockEnum.LocalFile,
  }),
  defaultValue: { operation: 'read', path: '', mock_content: '', variables: [] },
  checkValid(data, t: TFunction<['workflow']>) {
    const missing = !data.path.trim()
      ? t(($) => $['nodes.localFile.path'])
      : data.operation === 'write' && !data.variables[0]?.value_selector.length
        ? t(($) => $['nodes.common.inputVars'])
        : ''
    return {
      isValid: !missing,
      errorMessage: missing ? t(($) => $['errorMsg.fieldRequired'], { field: missing }) : '',
    }
  },
}
export default localFile
