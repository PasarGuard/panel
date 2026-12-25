import { test } from 'node:test'
import assert from 'node:assert/strict'
import { getSelectedRowIds, refreshSelectedRows } from './rowSelection.ts'

const row = (id: number, status = 'active') => ({ id, status })

test('selected ids come from the checked rows', () => {
  assert.deepEqual(getSelectedRowIds({ '1': true, '2': false, '7': true }), [1, 7])
})

test('rows selected on another page stay selected', () => {
  const selected = { 1: row(1) }
  assert.equal(refreshSelectedRows(selected, [row(5), row(6)], []), selected)
})

test('a refresh updates selected rows and drops the ones that left the page', () => {
  const selected = { 1: row(1), 2: row(2), 9: row(9) }
  const renewed = row(1, 'disabled')
  assert.deepEqual(refreshSelectedRows(selected, [renewed, row(3)], [1, 2]), { 1: renewed, 9: row(9) })
})
