import assert from 'node:assert/strict'
import { test } from 'node:test'
import { importRawToProfile, profileToPersistedConfig, validateProfileForPersist } from './xray-adapter'
import { patchProfileLog, readTopLevelObject, setProfileLog, setTopLevelObject } from './xray-config-sections'

const outbounds = [{ protocol: 'freedom', tag: 'DIRECT' }]

test('the Log editor accepts the documented level key and clears legacy settings from the source', () => {
  const { profile } = importRawToProfile({ outbounds, log: { loglevel: 'info', access: '/var/log/xray/access.log', dnsLog: true } })
  const edited = patchProfileLog(profile, { loglevel: undefined, logLevel: 'debug', access: undefined, maskAddress: '/16+/32' })
  const saved = validateProfileForPersist(edited)
  assert.ok(saved.ok)
  const expected = { logLevel: 'debug', dnsLog: true, maskAddress: '/16+/32' }
  assert.deepEqual(saved.config.log, expected)

  const reloaded = importRawToProfile(saved.config).profile
  assert.deepEqual(reloaded.log, expected)
  assert.equal(profileToPersistedConfig(setProfileLog(reloaded, undefined)).log, undefined)
})

test('disabling Burst Observatory removes it from the exported config while preserving the other observatory', () => {
  const observatory = { subjectSelector: ['DIRECT'], probeInterval: '1m' }
  const burstObservatory = { subjectSelector: ['DIR'], pingConfig: { sampling: 10, connectivity: 'https://example.com/connectivity' } }
  const { profile } = importRawToProfile({ outbounds, observatory, burstObservatory })
  const edited = setTopLevelObject(profile, 'burstObservatory', { ...burstObservatory, pingConfig: { sampling: 5, httpMethod: 'GET' } })
  const saved = profileToPersistedConfig(edited)
  assert.deepEqual(saved.burstObservatory, { subjectSelector: ['DIR'], pingConfig: { sampling: 5, httpMethod: 'GET' } })

  const reloaded = importRawToProfile(saved).profile
  assert.deepEqual(readTopLevelObject(reloaded, 'burstObservatory'), saved.burstObservatory)
  const disabled = profileToPersistedConfig(setTopLevelObject(reloaded, 'burstObservatory', undefined))
  assert.equal(disabled.burstObservatory, undefined)
  assert.deepEqual(disabled.observatory, observatory)
})
