import { useEffect, useState } from 'react'
import { EventSource } from 'eventsource'
import { getStreamNodeStatsUrl, type NodeRealtimeStats, useRealtimeNodeStats } from '@/service/api'
import { getAuthToken } from '@/utils/authStorage'
import { joinURL } from 'ufo'
import { nodeStatsTransport } from './node-stats-transport'

type Sample = { nodeId: number; data?: NodeRealtimeStats; fallback?: boolean }

export function useLiveNodeStats(nodeId?: number) {
  const [sample, setSample] = useState<Sample>()
  const [visible, setVisible] = useState(() => !document.hidden)
  const current = sample?.nodeId === nodeId ? sample : undefined
  const transport = nodeStatsTransport(nodeId, visible, current?.fallback)

  useEffect(() => {
    const onVisibilityChange = () => setVisible(!document.hidden)
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => document.removeEventListener('visibilitychange', onVisibilityChange)
  }, [])

  useEffect(() => {
    if (!nodeId) {
      setSample(undefined)
      return
    }

    if (transport !== 'stream') return

    let active = true
    let timeout: ReturnType<typeof setTimeout>
    const url = new URL(joinURL(import.meta.env.VITE_BASE_API || '/', getStreamNodeStatsUrl(nodeId)), window.location.origin)
    const source = new EventSource(url, {
      fetch: (input, init) => {
        const headers = new Headers(init?.headers)
        headers.set('Authorization', 'Bearer ' + getAuthToken())
        return fetch(input, { ...init, headers })
      },
    })
    // Older servers and buffering reverse proxies can still use the polling endpoint.
    const fallback = () => {
      if (!active) return
      active = false
      clearTimeout(timeout)
      source.close()
      setSample({ nodeId, fallback: true })
    }
    source.onerror = fallback
    timeout = setTimeout(fallback, 6000)
    source.onmessage = event => {
      if (!active) return
      try {
        const data = JSON.parse(event.data) as NodeRealtimeStats
        if (typeof data.cpu_usage !== 'number') return fallback()
        clearTimeout(timeout)
        timeout = setTimeout(fallback, 6000)
        setSample({ nodeId, data })
      } catch {
        fallback()
      }
    }
    return () => {
      active = false
      clearTimeout(timeout)
      source.close()
    }
  }, [nodeId, transport])

  const polling = useRealtimeNodeStats(nodeId || 0, {
    query: { enabled: transport === 'poll', refetchInterval: 1500, staleTime: 0, gcTime: 0 },
  })
  if (current?.fallback) return polling
  return { data: current?.data, isLoading: !!nodeId && !current?.data }
}
