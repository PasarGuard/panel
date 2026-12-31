import { expect, test } from 'bun:test'
import { mapHostTransportSettingsForApi } from './host-form'

test('preserves native KCP overrides when editing a host', () => {
  const kcp_settings = { cwnd_multiplier: 3, max_sending_window: 65536 }
  expect(mapHostTransportSettingsForApi({ kcp_settings })?.kcp_settings).toEqual(kcp_settings)
})
