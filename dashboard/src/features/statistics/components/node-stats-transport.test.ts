import { expect, test } from 'bun:test'
import { nodeStatsTransport } from './node-stats-transport'

test('visibility changes resume only the selected node stats transport', () => {
  expect(nodeStatsTransport(7, true)).toBe('stream')
  expect(nodeStatsTransport(7, true, true)).toBe('poll')
  for (const fallback of [true, false]) {
    expect(nodeStatsTransport(7, false, fallback)).toBe('paused')
    expect(nodeStatsTransport(7, true, fallback)).toBe(fallback ? 'poll' : 'stream')
    expect(nodeStatsTransport(undefined, true, fallback)).toBe('paused')
  }
})
