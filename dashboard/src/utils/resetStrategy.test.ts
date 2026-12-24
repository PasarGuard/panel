import { test } from 'node:test'
import assert from 'node:assert/strict'

import { resetStrategyForSubmit } from './resetStrategy.ts'

test('an admin who may change the strategy sends the chosen one', () => {
  assert.equal(resetStrategyForSubmit('month', { allowed: true, editing: true, hasDataLimit: true }), 'month')
  assert.equal(resetStrategyForSubmit('month', { allowed: true, editing: false, hasDataLimit: true }), 'month')
  assert.equal(resetStrategyForSubmit('month', { allowed: true, editing: true, hasDataLimit: false }), 'no_reset')
})

test('an admin who may not change the strategy leaves a saved one untouched', () => {
  const strategy = resetStrategyForSubmit('no_reset', { allowed: false, editing: true, hasDataLimit: true })
  assert.equal(strategy, undefined)
  // The field is then missing from the request, which the API reads as "keep"
  assert.equal(JSON.stringify({ note: 'x', data_limit_reset_strategy: strategy }), '{"note":"x"}')
})

test('an admin who may not use strategies creates without one', () => {
  assert.equal(resetStrategyForSubmit('month', { allowed: false, editing: false, hasDataLimit: true }), 'no_reset')
})

test('an admin who may not change the strategy still clears it with the data limit', () => {
  assert.equal(resetStrategyForSubmit('month', { allowed: false, editing: true, hasDataLimit: false }), 'no_reset')
})
