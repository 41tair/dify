import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createConsoleQueryWrapper } from '@/test/console/query-data'
import { DesktopAction } from '../built-in-publisher/desktop-action'

const send = vi.hoisted(() => vi.fn().mockResolvedValue({ sent: true }))
vi.mock('@/service/console', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/service/console')>()
  const { withConsoleResponses } = await import('@/test/console/service-responses')
  return {
    ...actual,
    consoleQuery: withConsoleResponses(actual.consoleQuery, {
      'apps.byAppId.desktop.get': () => ({
        devices: [
          { id: 'a', name: 'Home' },
          { id: 'b', name: 'Office' },
        ],
      }),
      'apps.byAppId.desktop.post': (input) => send(input),
    }),
  }
})

it('sends the published version only to the selected desktop and shows acknowledgement', async () => {
  const user = userEvent.setup()
  const { wrapper } = createConsoleQueryWrapper()
  const appId = 'a0c19883-12b4-4d63-aa19-f45292627afd'
  render(<DesktopAction appId={appId} disabled={false} />, { wrapper })
  await user.click(screen.getByRole('button', { name: /desktop.send/i }))
  const office = await screen.findByRole('button', { name: /Office/ })
  expect(send).not.toHaveBeenCalled()
  await user.click(office)
  expect(await screen.findByRole('status')).toHaveTextContent('common.api.success')
  expect(send).toHaveBeenCalledWith({ params: { app_id: appId }, body: { device_id: 'b' } })
})
