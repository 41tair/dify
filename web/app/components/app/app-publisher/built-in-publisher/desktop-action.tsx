import { useMutation, useQuery } from '@tanstack/react-query'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { consoleQuery } from '@/service/console'
import SuggestedAction from '../suggested-action'

function OnlineDevices({ appId }: { appId: string }) {
  const { t } = useTranslation(['common', 'workflow'])
  const params = { app_id: appId }
  const devices = useQuery(
    consoleQuery.apps.byAppId.desktop.get.queryOptions({
      input: { params },
      staleTime: 0,
      refetchInterval: 10000,
    }),
  )
  const send = useMutation(consoleQuery.apps.byAppId.desktop.post.mutationOptions())
  if (devices.isPending) return <p role="status">{t(($) => $.loading)}</p>
  if (devices.isError)
    return (
      <SuggestedAction onClick={() => void devices.refetch()}>
        {t(($) => $['operation.retry'])}
      </SuggestedAction>
    )
  if (!devices.data.devices.length)
    return (
      <p role="status" className="p-2 text-text-tertiary">
        {t(($) => $['desktop.empty'], { ns: 'workflow' })}
      </p>
    )
  return (
    <div className="max-h-44 overflow-y-auto ps-3">
      {devices.data.devices.map((device) => {
        const selected = send.variables?.body.device_id === device.id
        return (
          <SuggestedAction
            key={device.id}
            icon={<span className="i-ri-computer-line size-4" />}
            disabled={send.isPending}
            onClick={() => send.mutate({ params, body: { device_id: device.id } })}
            endIcon={
              selected && send.isSuccess ? (
                <span role="status" className="text-text-success">
                  {t(($) => $['api.success'])}
                </span>
              ) : selected && send.isPending ? (
                t(($) => $.loading)
              ) : (
                t(($) => $['operation.send'])
              )
            }
          >
            {device.name}
          </SuggestedAction>
        )
      })}
    </div>
  )
}

export function DesktopAction({ appId, disabled }: { appId: string; disabled: boolean }) {
  const { t } = useTranslation(['workflow'])
  const [open, setOpen] = useState(false)
  return (
    <>
      <SuggestedAction
        disabled={disabled}
        icon={<span className="i-ri-computer-line size-4" />}
        onClick={() => setOpen(!open)}
        endIcon={
          <span
            aria-hidden
            className={open ? 'i-ri-arrow-up-s-line size-4' : 'i-ri-arrow-down-s-line size-4'}
          />
        }
      >
        {t(($) => $['desktop.send'])}
      </SuggestedAction>
      {open && !disabled && <OnlineDevices appId={appId} />}
    </>
  )
}
