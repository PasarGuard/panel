import type { EnrollmentState } from '@/service/api'

export function panelBase(origin: string, base: string = '') {
  try {
    const url = new URL(base || '/', origin)
    if (!origin.startsWith('https://') || url.protocol !== 'https:' || url.username || url.password || url.search || url.hash || /^(localhost|127\.|\[::1\])/.test(url.hostname)) return ''
    return url.href.replace(/\/$/, '')
  } catch {
    return ''
  }
}

export function installationStage(state: EnrollmentState) {
  if (state.node_id) {
    if (state.status === 'connected') return 'online'
    if (state.status === 'error') return 'failed'
    return 'verifying'
  }
  if (state.expires * 1000 <= Date.now()) return 'expired'
  return ['waiting', 'dependencies', 'installing', 'starting'][state.stage] ?? 'waiting'
}

// Only display public fields. The panel validates the complete payload on import.
export function previewConnection(value: string) {
  const match = /^pasarguard:\/\/([a-zA-Z0-9_-]{76,408})$/.exec(value.trim())
  if (!match) return
  try {
    const raw = atob(match[1].replace(/-/g, '+').replace(/_/g, '/'))
    const bytes = Uint8Array.from(raw, c => c.charCodeAt(0))
    const view = new DataView(bytes.buffer)
    const flags = bytes[0]
    const host = bytes.slice(1, -52)
    let address: string
    if ((flags & 3) === 0 && host.length === 4) address = host.join('.')
    else if ((flags & 3) === 1 && host.length === 16) {
      const blocks = Array.from({ length: 8 }, (_, i) => view.getUint16(1 + i * 2).toString(16))
      address = new URL('https://[' + blocks.join(':') + ']').hostname.slice(1, -1)
    } else if ((flags & 3) === 2 && /^[a-zA-Z0-9.-]+$/.test(raw.slice(1, -52))) address = raw.slice(1, -52).toLowerCase()
    else return
    const port = view.getUint16(bytes.length - 52)
    const maintenance = view.getUint16(bytes.length - 50)
    if (flags >> 4 || Boolean(flags & 8) !== (maintenance === 0) || !port || port === maintenance) return
    const fingerprint = Array.from(bytes.slice(-32), b => b.toString(16).padStart(2, '0')).join('')
    return { address, port, maintenance, protocol: flags & 4 ? 'rest' : 'grpc', fingerprint }
  } catch {
    return
  }
}
