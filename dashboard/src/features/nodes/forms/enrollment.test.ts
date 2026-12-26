import { describe, expect, it } from 'bun:test'
import { panelBase, installationStage, previewConnection } from './enrollment'

describe('node enrollment', () => {
  it('uses the external API origin and retains a reverse proxy path', () => {
    expect(panelBase('https://dashboard.test', '/control/')).toBe('https://dashboard.test/control')
    expect(panelBase('https://dashboard.test', 'https://panel.test:443/')).toBe('https://panel.test')
  })
  it('falls back to local installation for insecure or loopback origins', () => {
    for (const origin of ['http://panel.test', 'https://localhost', 'https://127.0.0.1:8000', 'https://[::1]']) expect(panelBase(origin, '')).toBe('')
    expect(panelBase('https://panel.test', 'http://server.test')).toBe('')
  })
  it('accepts completed registrations without any progress', () => {
    expect(installationStage({ node_id: 9, status: 'connected', stage: 0, expires: 0, updated: 1 })).toBe('online')
    expect(installationStage({ node_id: null, status: null, stage: 3, expires: 0, updated: 1 })).toBe('expired')
  })
})

it('previews the endpoint and fingerprint without exposing the API key', async () => {
  const { default: fixtures } = await import('../../../../../tests/node-connections.json')
  for (const [address, protocol, maintenance, value] of fixtures) {
    expect(previewConnection(String(value))).toEqual({
      address: String(address),
      protocol: String(protocol),
      port: 62050,
      maintenance: Number(maintenance),
      fingerprint: '101112131415161718191a1b1c1d1e1f202122232425262728292a2b2c2d2e2f',
    })
  }
  expect(previewConnection('pasarguard://bad')).toBeUndefined()
})
