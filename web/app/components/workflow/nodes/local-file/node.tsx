import type { NodeProps } from '../../types'
import type { LocalFileData } from './default'
import { useTranslation } from 'react-i18next'

export default function LocalFileNode({ data }: NodeProps<LocalFileData>) {
  const { t } = useTranslation(['workflow'])
  return (
    <div className="truncate px-3 pb-2 text-xs text-text-secondary">
      {data.operation === 'read'
        ? t(($) => $['nodes.localFile.read'])
        : t(($) => $['nodes.localFile.write'])}
      {' · '}
      {data.path}
    </div>
  )
}
