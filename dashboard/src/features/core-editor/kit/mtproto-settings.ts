// The telemt settings the MTProto core editor shows as fields, beyond the proxy basics in mtproto-config.ts: only the
// ones people change. Everything else in telemt 3.5.14's config reference is edited in the JSON.
// A setting that is not set takes telemt's default.

type SettingBase = {
  /** Dotted config path, such as `general.use_middle_proxy`. */
  key: string
  /** English label; the translation lives under `coreEditor.mtproto.settings.<key>`. */
  label: string
  /** Optional English hint; translated under `coreEditor.mtproto.settingHints.<key>`. */
  hint?: string
}

export type MtprotoSetting =
  | (SettingBase & { kind: 'boolean'; defaultValue: boolean })
  | (SettingBase & { kind: 'number'; min: number; max: number; placeholder?: string })
  | (SettingBase & { kind: 'select'; defaultValue: string; options: readonly string[] })
  | (SettingBase & { kind: 'text'; placeholder?: string; pattern?: RegExp })

const U16 = 65535
const U64 = Number.MAX_SAFE_INTEGER

export const MTPROTO_SETTINGS: readonly MtprotoSetting[] = [
  { key: 'general.use_middle_proxy', kind: 'boolean', defaultValue: true, label: 'Use middle proxy' },
  { key: 'network.ipv6', kind: 'boolean', defaultValue: false, label: 'IPv6' },
  { key: 'censorship.mask', kind: 'boolean', defaultValue: true, label: 'Mask non-proxy traffic' },
  { key: 'server.proxy_protocol', kind: 'boolean', defaultValue: false, label: 'Accept PROXY protocol' },
  {
    key: 'general.ad_tag',
    kind: 'text',
    pattern: /^(?:[0-9a-fA-F]{32}|(?=.{1,512}$)(?=.*\{)(?:[0-9a-fA-F]|\{[A-Z][A-Z0-9_]{0,63}\})+)$/,
    placeholder: '32 hex characters from @MTProxybot',
    label: 'Ad tag',
  },
  { key: 'censorship.unknown_sni_action', kind: 'select', defaultValue: 'drop', options: ['drop', 'mask', 'accept', 'reject_handshake'], label: 'Unknown SNI action' },
  { key: 'access.user_max_tcp_conns_global_each', kind: 'number', min: 0, max: U64, placeholder: 'No limit', label: 'Max connections per user' },
  { key: 'access.user_max_unique_ips_global_each', kind: 'number', min: 0, max: U64, placeholder: 'No limit', label: 'Max IPs per user' },
]

export type MtprotoSettingIssueKind = 'type' | 'range' | 'option' | 'pattern'

export type MtprotoSettingIssue = { key: string; kind: MtprotoSettingIssueKind; min?: number; max?: number }

function asObject(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : undefined
}

/** The value at a dotted path, or `undefined` when a part is missing or not an object. JSON null counts as not set. */
export function readMtprotoSetting(config: Record<string, unknown>, key: string): unknown {
  let current: unknown = config
  for (const part of key.split('.')) {
    const object = asObject(current)
    if (!object) return undefined
    current = object[part]
  }
  return current ?? undefined
}

/** A new config with the value written at a dotted path; `undefined` removes the key and any section it leaves empty. */
export function writeMtprotoSetting(config: Record<string, unknown>, key: string, value: unknown): Record<string, unknown> {
  const [head, ...rest] = key.split('.')
  const next: Record<string, unknown> = { ...config }
  if (rest.length === 0) {
    if (value === undefined) delete next[head]
    else next[head] = value
    return next
  }
  const child = writeMtprotoSetting(asObject(config[head]) ?? {}, rest.join('.'), value)
  if (Object.keys(child).length === 0 && value === undefined) delete next[head]
  else next[head] = child
  return next
}

function settingIssue(setting: MtprotoSetting, value: unknown): MtprotoSettingIssue | null {
  if (value === undefined) return null
  const key = setting.key
  switch (setting.kind) {
    case 'boolean':
      return typeof value === 'boolean' ? null : { key, kind: 'type' }
    case 'number':
      if (typeof value !== 'number' || !Number.isInteger(value)) return { key, kind: 'type' }
      return value < setting.min || value > setting.max ? { key, kind: 'range', min: setting.min, max: setting.max } : null
    case 'select':
      return setting.options.includes(value as string) ? null : { key, kind: 'option' }
    case 'text':
      if (typeof value !== 'string') return { key, kind: 'type' }
      return setting.pattern && value !== '' && !setting.pattern.test(value) ? { key, kind: 'pattern' } : null
  }
}

// ---- Native listeners ------------------------------------------------------------------------

function listenersOf(config: Record<string, unknown>): unknown[] {
  const listeners = asObject(config.server)?.listeners
  return Array.isArray(listeners) ? listeners : []
}

function isNativeListener(listener: unknown): boolean {
  const object = asObject(listener)
  return object !== undefined && (object.transport == null || object.transport === 'mtproxy')
}

/** The IPs of the native (MTProxy) listeners, in order. */
export function readNativeListenerIps(config: Record<string, unknown>): string[] {
  return listenersOf(config)
    .filter(isNativeListener)
    .map(listener => {
      const ip = asObject(listener)?.ip
      return typeof ip === 'string' ? ip : ''
    })
}

/**
 * A new config whose native listeners have these IPs: the n-th IP goes to the n-th native listener (its other keys kept),
 * extra IPs become new listeners, missing ones are removed. WEB listeners and anything else stay where they are.
 * No listeners at all means telemt's own defaults (listen_addr_ipv4 and listen_addr_ipv6).
 */
export function writeNativeListenerIps(config: Record<string, unknown>, ips: readonly string[]): Record<string, unknown> {
  const listeners = listenersOf(config)
  let nativeIndex = 0
  const kept: unknown[] = []
  for (const listener of listeners) {
    if (!isNativeListener(listener)) {
      kept.push(listener)
      continue
    }
    if (nativeIndex < ips.length) kept.push({ ...asObject(listener), ip: ips[nativeIndex] })
    nativeIndex += 1
  }
  const added = ips.slice(nativeIndex).map(ip => ({ ip }))
  // New native listeners go before WEB listeners, like the template's order.
  const firstOther = kept.findIndex(listener => !isNativeListener(listener))
  const next = firstOther === -1 ? [...kept, ...added] : [...kept.slice(0, firstOther), ...added, ...kept.slice(firstOther)]
  return writeMtprotoSetting(config, 'server.listeners', next.length ? next : undefined)
}

/** Remove the selected native listener itself, preserving every remaining listener's options. */
export function removeNativeListener(config: Record<string, unknown>, index: number): Record<string, unknown> {
  let nativeIndex = 0
  const listeners = listenersOf(config).filter(listener => !isNativeListener(listener) || nativeIndex++ !== index)
  return writeMtprotoSetting(config, 'server.listeners', listeners.length ? listeners : undefined)
}

// ---- Upstreams -------------------------------------------------------------------------------

export type MtprotoUpstreamType = 'direct' | 'socks4' | 'socks5' | 'shadowsocks'
export const MTPROTO_UPSTREAM_TYPES: readonly MtprotoUpstreamType[] = ['direct', 'socks4', 'socks5', 'shadowsocks']

export type MtprotoUpstreamFields = {
  type: string
  /** socks4 and socks5: host:port. */
  address: string
  /** socks4 only. */
  userId: string
  /** socks5 only. */
  username: string
  password: string
  /** shadowsocks only: ss:// URL. */
  url: string
  /** `null`: not set (telemt uses 1). */
  weight: number | null
  enabled: boolean
}

export type MtprotoUpstreamIssueKind = 'list' | 'type' | 'address' | 'url' | 'weight'
export type MtprotoUpstreamIssue = { index: number; kind: MtprotoUpstreamIssueKind }

const UPSTREAM_STRING_KEYS = { address: 'address', userId: 'user_id', username: 'username', password: 'password', url: 'url' } as const

function stringOr(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

export function readMtprotoUpstreams(config: Record<string, unknown>): MtprotoUpstreamFields[] {
  const upstreams = config.upstreams
  if (!Array.isArray(upstreams)) return []
  return upstreams.map(item => {
    const upstream = asObject(item) ?? {}
    return {
      type: stringOr(upstream.type),
      address: stringOr(upstream.address),
      userId: stringOr(upstream.user_id),
      username: stringOr(upstream.username),
      password: stringOr(upstream.password),
      url: stringOr(upstream.url),
      weight: typeof upstream.weight === 'number' && Number.isInteger(upstream.weight) ? upstream.weight : null,
      enabled: upstream.enabled !== false,
    }
  })
}

export function emptyMtprotoUpstream(): MtprotoUpstreamFields {
  return { type: 'direct', address: '', userId: '', username: '', password: '', url: '', weight: null, enabled: true }
}

/** The upstream at `index` with the patch written over it; other keys stay, empty strings remove their key. */
export function writeMtprotoUpstream(config: Record<string, unknown>, index: number, patch: Partial<MtprotoUpstreamFields>): Record<string, unknown> {
  const upstreams = Array.isArray(config.upstreams) ? [...config.upstreams] : []
  const upstream: Record<string, unknown> = { ...asObject(upstreams[index]) }
  if (patch.type !== undefined) upstream.type = patch.type
  for (const [field, key] of Object.entries(UPSTREAM_STRING_KEYS) as [keyof typeof UPSTREAM_STRING_KEYS, string][]) {
    const value = patch[field]
    if (value === undefined) continue
    if (value === '') delete upstream[key]
    else upstream[key] = value
  }
  if (patch.weight !== undefined) {
    if (patch.weight === null) delete upstream.weight
    else upstream.weight = patch.weight
  }
  if (patch.enabled !== undefined) {
    // telemt's default is enabled, so only `false` is written.
    if (patch.enabled) delete upstream.enabled
    else upstream.enabled = false
  }
  upstreams[index] = upstream
  return { ...config, upstreams }
}

export function addMtprotoUpstream(config: Record<string, unknown>): Record<string, unknown> {
  const upstreams = Array.isArray(config.upstreams) ? config.upstreams : []
  return { ...config, upstreams: [...upstreams, { type: 'direct' }] }
}

export function removeMtprotoUpstream(config: Record<string, unknown>, index: number): Record<string, unknown> {
  const upstreams = Array.isArray(config.upstreams) ? config.upstreams.filter((_, i) => i !== index) : []
  const next = { ...config, upstreams }
  if (upstreams.length === 0) delete (next as Record<string, unknown>).upstreams
  return next
}

function upstreamIssues(config: Record<string, unknown>): MtprotoUpstreamIssue[] {
  const upstreams = config.upstreams
  if (upstreams === undefined || upstreams === null) return []
  if (!Array.isArray(upstreams)) return [{ index: -1, kind: 'list' }]
  const issues: MtprotoUpstreamIssue[] = []
  upstreams.forEach((item, index) => {
    const upstream = asObject(item)
    if (!upstream || !MTPROTO_UPSTREAM_TYPES.includes(upstream.type as MtprotoUpstreamType)) {
      issues.push({ index, kind: 'type' })
      return
    }
    if ((upstream.type === 'socks4' || upstream.type === 'socks5') && (typeof upstream.address !== 'string' || upstream.address.trim() === '')) {
      issues.push({ index, kind: 'address' })
    }
    if (upstream.type === 'shadowsocks' && (typeof upstream.url !== 'string' || !upstream.url.trim().toLowerCase().startsWith('ss://'))) {
      issues.push({ index, kind: 'url' })
    }
    const weight = upstream.weight
    if (weight != null && (typeof weight !== 'number' || !Number.isInteger(weight) || weight < 0 || weight > U16)) {
      issues.push({ index, kind: 'weight' })
    }
  })
  return issues
}

// ---- All checks ------------------------------------------------------------------------------

export type MtprotoSettingsIssues = {
  settings: MtprotoSettingIssue[]
  listeners: number[]
  upstreams: MtprotoUpstreamIssue[]
}

/** Problems in the settings these sections edit; each blocks saving, as telemt would refuse to start. */
export function mtprotoSettingsIssues(config: Record<string, unknown>): MtprotoSettingsIssues {
  const settings: MtprotoSettingIssue[] = []
  for (const setting of MTPROTO_SETTINGS) {
    const issue = settingIssue(setting, readMtprotoSetting(config, setting.key))
    if (issue) settings.push(issue)
  }
  const listeners = readNativeListenerIps(config).flatMap((ip, index) => (ip.trim() === '' ? [index] : []))
  return { settings, listeners, upstreams: upstreamIssues(config) }
}

export function hasMtprotoSettingsIssues(issues: MtprotoSettingsIssues): boolean {
  return issues.settings.length > 0 || issues.listeners.length > 0 || issues.upstreams.length > 0
}
