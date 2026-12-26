import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createDefaultInbound, type Inbound } from '@pasarguard/xray-config-kit'

import { mergeSniffingAcrossRebuild } from '@/features/core-editor/components/xray/xray-inbounds-section'

const inbound = (sniffing?: object) => ({ ...createDefaultInbound({ protocol: 'vless', tag: 'in', port: 443, clientDefaults: 'empty' }), ...(sniffing ? { sniffing } : {}) }) as Inbound

test('sniffing settings survive a rebuild for another transport or security', () => {
  const sniffing = { enabled: true, destOverride: ['http', 'tls'], routeOnly: true }
  const next = mergeSniffingAcrossRebuild(inbound(sniffing), inbound())
  assert.deepEqual((next as { sniffing?: unknown }).sniffing, sniffing)
})

test('an inbound without sniffing settings stays without them', () => {
  assert.equal('sniffing' in mergeSniffingAcrossRebuild(inbound(), inbound()), false)
})
