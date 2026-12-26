import { test } from 'node:test'
import assert from 'node:assert/strict'

import { applyPendingMonacoJson, useCoreEditorStore } from '@/features/core-editor/state/core-editor-store'

const store = () => useCoreEditorStore.getState()

/** The advanced section stores typed text at once and applies it to the draft on a delay. */
function type(change: (config: Record<string, unknown>) => void) {
  store().initNew('xray')
  const config = JSON.parse(store().monacoJson)
  change(config)
  store().setMonacoJson(JSON.stringify(config))
}

test('JSON typed a moment ago is part of the draft before it is saved', () => {
  type(config => {
    config.log = { loglevel: 'debug' }
  })
  assert.notEqual(store().xrayProfile?.log?.loglevel, 'debug')

  assert.deepEqual(applyPendingMonacoJson(), { ok: true })

  assert.equal(store().xrayProfile?.log?.loglevel, 'debug')
  assert.equal(store().monacoDirty, false)
})

test('invalid JSON is reported and the typed text is kept', () => {
  store().initNew('xray')
  store().setMonacoJson('{ "log": ')

  assert.equal(applyPendingMonacoJson().ok, false)
  assert.equal(store().monacoJson, '{ "log": ')
  assert.equal(store().monacoDirty, true)
})

test('nothing is applied when the editor has no pending text', () => {
  store().initNew('xray')
  const profile = store().xrayProfile

  assert.deepEqual(applyPendingMonacoJson(), { ok: true })
  assert.equal(store().xrayProfile, profile)
})
