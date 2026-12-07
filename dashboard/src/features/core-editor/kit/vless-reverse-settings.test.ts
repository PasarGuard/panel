import assert from 'node:assert/strict'
import { test } from 'node:test'
import { flattenOutboundSettings, mergeEditorBodyIntoOutbound, outboundEditorBodyFromOutbound } from './outbound-editor-json'
import { importRawToProfile, profileToPersistedConfig, validateProfileForPersist } from './xray-adapter'

const endpoint = { address: 'example.com', port: 443, id: '43cb1108-1a2e-41a5-98ff-6ec13dd91b72', encryption: 'none' }
const reverse = {
  tag: 'r-inbound',
  sniffing: { enabled: true, destOverride: ['http', 'tls'], metadataOnly: false, routeOnly: true, domainsExcluded: ['example.org'], ipsExcluded: ['192.0.2.0/24'] },
}

function importOutbound(settings: Record<string, unknown>) {
  return importRawToProfile({ outbounds: [{ protocol: 'vless', tag: 'vless-out', settings, streamSettings: { security: 'tls' } }] }).profile
}

test('VLESS reverse sniffing survives the outbound editor and profile persistence', () => {
  const profile = importOutbound(endpoint)
  const [outbound] = profile.outbounds!
  const { address, port, id } = endpoint
  const edited = mergeEditorBodyIntoOutbound(outbound, { settings: { address, port, id, reverse } })
  assert.deepEqual(outboundEditorBodyFromOutbound(edited).settings, { ...endpoint, reverse })

  const saved = validateProfileForPersist({ ...profile, outbounds: [edited] })
  assert.ok(saved.ok)
  const [reloaded] = importRawToProfile(saved.config).profile.outbounds!
  assert.deepEqual(flattenOutboundSettings(reloaded), { ...endpoint, reverse })
})

test('edits and removals replace imported VLESS reverse settings', () => {
  const profile = importOutbound({ ...endpoint, reverse })
  const [outbound] = profile.outbounds!

  const disabled = { ...reverse, sniffing: { ...reverse.sniffing, enabled: false, domainsExcluded: [] } }
  for (const settings of [{ ...endpoint, reverse: disabled }, { ...endpoint, reverse: { tag: reverse.tag } }, endpoint]) {
    const edited = mergeEditorBodyIntoOutbound(outbound, { settings })
    const config = profileToPersistedConfig({ ...profile, outbounds: [edited] })
    const [reloaded] = importRawToProfile(config).profile.outbounds!
    assert.deepEqual(flattenOutboundSettings(reloaded), settings)
  }
})
