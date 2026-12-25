import assert from 'node:assert/strict'
import { test } from 'node:test'
import { liveTestRequests } from './outbound-test-requests'
import { importRawToProfile } from './xray-adapter'
import { collectOutboundSelectors } from './xray-burst-observatory'

test('a live test of all outbounds covers every testable one, in requests a node accepts', () => {
  const proxies = Array.from({ length: 20 }, (_, i) => ({ tag: `proxy-${i}`, protocol: 'socks', settings: { address: '192.0.2.1', port: 1080 + i } }))
  const { profile } = importRawToProfile({
    dns: { servers: ['1.1.1.1'] },
    inbounds: [],
    outbounds: [{ tag: 'direct', protocol: 'freedom' }, { tag: 'block', protocol: 'blackhole' }, ...proxies],
  })
  const requests = liveTestRequests(profile, collectOutboundSelectors(profile), { mode: 'http', timeout: 5 })

  assert.deepEqual(
    requests.map(request => request.tags.length),
    [16, 5],
  )
  assert.deepEqual(
    requests.flatMap(request => request.tags),
    ['direct', ...proxies.map(proxy => proxy.tag)],
  )
  for (const request of requests) {
    // Any outbound can connect through another one, so each request carries all of them.
    assert.equal(request.outbounds.length, 22)
    assert.deepEqual(request.outbounds[2].settings, { address: '192.0.2.1', port: 1080 })
    assert.deepEqual(request.dns?.servers, ['1.1.1.1'])
    assert.equal(request.mode, 'http')
  }
})
