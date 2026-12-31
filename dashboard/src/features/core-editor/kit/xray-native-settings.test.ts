import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createNewXrayProfile, importRawToProfile, profileToPersistedConfig, validateProfileForPersist } from './xray-adapter'
import { DEFAULT_XRAY_CORE_CONFIG } from '@/lib/default-xray-core-config'

test('default Direct outbounds are editable and retain their firewall on save', () => {
  const profile = createNewXrayProfile()
  const block = profile.outbounds?.find(outbound => outbound.tag === 'BLOCK')
  assert.ok(block?.protocol === 'freedom')
  assert.ok(block.settings?.firewall?.[0])

  const saved = validateProfileForPersist(profile)
  assert.ok(saved.ok, JSON.stringify(saved))
  assert.deepEqual(saved.config.outbounds, DEFAULT_XRAY_CORE_CONFIG.outbounds)
  assert.deepEqual(saved.config.routing, DEFAULT_XRAY_CORE_CONFIG.routing)

  const editedBlock = {
    ...block,
    settings: { ...block.settings, firewall: [{ ...block.settings.firewall[0], delay: 5 }] },
  }
  const edited = validateProfileForPersist({
    ...profile,
    outbounds: profile.outbounds?.map(outbound => outbound === block ? editedBlock : outbound),
  })
  assert.ok(edited.ok, JSON.stringify(edited))
  assert.deepEqual((edited.config.outbounds as Record<string, unknown>[])[1], {
    protocol: 'direct',
    tag: 'BLOCK',
    settings: { firewall: [{ action: 'block', delay: 5, logLevel: 'none' }] },
  })
})

test('v26.11.9 settings migrate on import and survive subsequent edits', () => {
  const raw = {
    ...DEFAULT_XRAY_CORE_CONFIG,
    outbounds: [
      {
        protocol: 'vless',
        tag: 'PROXY',
        mux: { enabled: true, concurrency: 8 },
        settings: {
          vnext: [{ address: 'example.com', port: 443, users: [{ id: '11111111-1111-4111-8111-111111111111', encryption: 'none' }] }],
        },
      },
      { protocol: 'freedom', tag: 'DIRECT', settings: { finalRules: [{ action: 'block', blockDelay: 0 }] } },
      { protocol: 'blackhole', tag: 'BLOCK', settings: { response: { type: 'http' } } },
    ],
  }
  const { profile } = importRawToProfile(raw)
  assert.equal(validateProfileForPersist(profile).ok, true)
  const compiled = profileToPersistedConfig(profile)
  const rows = compiled.outbounds as Record<string, unknown>[]
  assert.equal('mux' in rows[0], false)
  assert.deepEqual(rows[0].settings, {
    address: 'example.com',
    port: 443,
    id: '11111111-1111-4111-8111-111111111111',
    encryption: 'none',
    multiplex: { maxInnerConns: 128, xudpMaxInnerConns: 0, xudpProxyUDP443: 'reject' },
  })
  assert.deepEqual(rows[1].settings, { firewall: [{ action: 'block', delay: 0 }] })
  assert.deepEqual(rows[2].settings, { firewall: [{ action: 'block', delay: 0, logLevel: 'none', reply: { type: 'http' } }] })
  assert.deepEqual(profileToPersistedConfig(importRawToProfile(compiled).profile), compiled)
})

test('legacy reverse and ambiguous legacy endpoints block persistence', () => {
  for (const raw of [
    { ...DEFAULT_XRAY_CORE_CONFIG, reverse: { portals: [] } },
    { ...DEFAULT_XRAY_CORE_CONFIG, outbounds: [{ protocol: 'http', tag: 'DIRECT', settings: { servers: [{}, {}] } }] },
  ])
    assert.equal(validateProfileForPersist(importRawToProfile(raw).profile).ok, false)
})

test('native user levels, KCP limits and Tsudoku survive a dashboard save', () => {
  const mask = { type: 'tsudoku', settings: { password: '11111111-1111-4111-8111-111111111111', paddingRate: 0, lowEntropy: false } }
  const streamSettings = { network: 'kcp', kcpSettings: { cwndMultiplier: 2, maxSendingWindow: 65536 }, finalmask: { udp: [mask] } }
  const input = {
    inbounds: [],
    routing: { rules: [{ userLevel: '0,3-4', outboundTag: 'DIRECT' }] },
    outbounds: [{ protocol: 'freedom', tag: 'DIRECT', streamSettings }],
  }
  const { profile } = importRawToProfile(input)
  const saved = validateProfileForPersist(profile)
  assert.ok(saved.ok, JSON.stringify(saved))
  assert.deepEqual(saved.config.routing, input.routing)
  assert.deepEqual((saved.config.outbounds as typeof input.outbounds)[0].streamSettings, streamSettings)
})
