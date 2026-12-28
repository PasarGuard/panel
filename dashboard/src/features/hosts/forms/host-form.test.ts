import { expect, test } from 'bun:test'
import { muxSettingsForApi } from './host-form'

test('a copied host keeps its Xray mux settings, whose names differ between reading and writing', () => {
  const read = {
    sing_box: { enable: true },
    xray: { enabled: true, maxInnerConns: 0, xudpMaxInnerConns: 32, maxReuseTimes: 5, xudpMaxReuseTimes: 6, concurrency: 8, xudpConcurrency: 16, xudpProxyUDP443: 'allow' as const },
  }
  expect(muxSettingsForApi(read)).toEqual({
    sing_box: { enable: true },
    xray: { enabled: true, maxInnerConns: 0, xudpMaxInnerConns: 32, maxReuseTimes: 5, xudpMaxReuseTimes: 6, concurrency: 8, xudp_concurrency: 16, xudp_proxy_udp_443: 'allow' },
  })
  expect(muxSettingsForApi(null)).toBeNull()
})
