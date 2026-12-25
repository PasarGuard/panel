// A failed stream stays on polling for this node, even after a tab is hidden and shown.
export function nodeStatsTransport(nodeId: number | undefined, visible: boolean, fallback = false) {
  if (!nodeId || !visible) return 'paused'
  return fallback ? 'poll' : 'stream'
}
