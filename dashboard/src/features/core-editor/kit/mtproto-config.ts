// Form fields of an MTProto (telemt) core, read from and written to its JSON config.
// The rules themselves come from @pasarguard/telemt-config-kit, which matches the panel's app/core/mtproto.py.
import {
  TELEMT_DEFAULT_PORT,
  TELEMT_WEB_DEFAULT_SECRET_MODE,
  defaultInboundTag,
  resolveTelemtModes,
  validateTelemtCoreConfig,
  type TelemtValidationIssue,
  type TelemtWebSecretMode,
} from '@pasarguard/core-kit/mtproto'

export { TELEMT_DEFAULT_MODES, TLS_DOMAIN_PLACEHOLDER, isValidWebBasePath } from '@pasarguard/core-kit/mtproto'

export type MtprotoModes = { classic: boolean; secure: boolean; tls: boolean }

export type MtprotoFields = {
  inboundTag: string
  /** `null`: `server.port` is JSON null (not set, telemt uses 443) or not a whole number. */
  port: number | null
  tlsDomain: string
  /** `censorship.tls_domains`: extra fake TLS domains (string entries only). */
  tlsDomains: string[]
  modes: MtprotoModes
  /** `null` while WEB is off: no `web.enabled = true` and no listener with `transport = "web"`. */
  web: MtprotoWebFields | null
}

export type MtprotoWebSecretMode = TelemtWebSecretMode

export type MtprotoWebVhostFields = {
  host: string
  basePath: string
  publicAddr: string
  decoyUpstream: string
  secretMode: MtprotoWebSecretMode
  /** Index of the `web.vhosts` entry the row was read from, so its other keys stay with it when rows are removed; unset for a new row. */
  source?: number
}

export type MtprotoWebFields = {
  /** The port of the first `transport = "web"` listener; `null` when it has none or it is not a whole number. */
  listenerPort: number | null
  vhosts: MtprotoWebVhostFields[]
}

/** The form field an issue belongs to; each has a translated message under `coreEditor.mtproto.issue`. */
export type MtprotoConfigIssue = 'inboundTag' | 'port' | 'modes' | 'tlsDomain' | 'tlsDomains' | 'listenerPort' | 'webListener' | 'webVhost' | 'webBasePath'

/** A kit issue with the form field it belongs to, or `null` when no form field shows it (it then shows in the issue list). */
export type MtprotoIssue = TelemtValidationIssue & { field: MtprotoConfigIssue | null }

const DEFAULT_WEB_LISTENER_PORT = 18080

function asObject(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : undefined
}

function stringOr(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function listenersOf(config: Record<string, unknown>): unknown[] {
  const listeners = asObject(config.server)?.listeners
  return Array.isArray(listeners) ? listeners : []
}

function isWebListener(listener: unknown): boolean {
  return asObject(listener)?.transport === 'web'
}

function readTlsDomains(config: Record<string, unknown>): string[] {
  const domains = asObject(config.censorship)?.tls_domains
  return Array.isArray(domains) ? domains.filter((domain): domain is string => typeof domain === 'string') : []
}

function readWebVhost(value: unknown, source: number): MtprotoWebVhostFields {
  const vhost = asObject(value)
  return {
    source,
    host: stringOr(vhost?.host),
    basePath: stringOr(vhost?.base_path),
    publicAddr: stringOr(vhost?.public_addr),
    decoyUpstream: stringOr(asObject(vhost?.decoy)?.upstream),
    secretMode: asObject(vhost?.user_profile)?.secret_mode === 'plain' ? 'plain' : TELEMT_WEB_DEFAULT_SECRET_MODE,
  }
}

function readWebVhosts(config: Record<string, unknown>): MtprotoWebVhostFields[] {
  const vhosts = asObject(config.web)?.vhosts
  return Array.isArray(vhosts) ? vhosts.map((vhost, index) => readWebVhost(vhost, index)) : []
}

function readWeb(config: Record<string, unknown>): MtprotoWebFields | null {
  const listener = listenersOf(config).find(isWebListener)
  if (asObject(config.web)?.enabled !== true && listener === undefined) return null
  const port = asObject(listener)?.port
  return { listenerPort: typeof port === 'number' && Number.isInteger(port) ? port : null, vhosts: readWebVhosts(config) }
}

function sameVhost(a: MtprotoWebVhostFields, b: MtprotoWebVhostFields): boolean {
  return a.source === b.source && a.host === b.host && a.basePath === b.basePath && a.publicAddr === b.publicAddr && a.decoyUpstream === b.decoyUpstream && a.secretMode === b.secretMode
}

function sameWeb(a: MtprotoWebFields | null, b: MtprotoWebFields | null): boolean {
  if (a === null || b === null) return a === b
  return a.listenerPort === b.listenerPort && a.vhosts.length === b.vhosts.length && a.vhosts.every((vhost, index) => sameVhost(vhost, b.vhosts[index]))
}

function sameStrings(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every((value, index) => value === b[index])
}

export function emptyMtprotoWebVhost(): MtprotoWebVhostFields {
  return { host: '', basePath: '', publicAddr: '', decoyUpstream: '', secretMode: TELEMT_WEB_DEFAULT_SECRET_MODE }
}

/** What the form writes when WEB is switched on: a free private port and the config's vhosts (one empty vhost if it has none). */
export function mtprotoWebDefaults(config: Record<string, unknown>): MtprotoWebFields {
  const port = asObject(config.server)?.port ?? TELEMT_DEFAULT_PORT
  const vhosts = readWebVhosts(config)
  return { listenerPort: port === DEFAULT_WEB_LISTENER_PORT ? DEFAULT_WEB_LISTENER_PORT + 1 : DEFAULT_WEB_LISTENER_PORT, vhosts: vhosts.length ? vhosts : [emptyMtprotoWebVhost()] }
}

export function readMtprotoFields(config: Record<string, unknown>): MtprotoFields {
  const tag = config.inbound_tag
  const port = asObject(config.server)?.port
  const domain = asObject(config.censorship)?.tls_domain
  return {
    inboundTag: typeof tag === 'string' ? tag : tag == null ? defaultInboundTag : String(tag),
    port: port === undefined ? TELEMT_DEFAULT_PORT : typeof port === 'number' && Number.isInteger(port) ? port : null,
    tlsDomain: typeof domain === 'string' ? domain : '',
    tlsDomains: readTlsDomains(config),
    modes: resolveTelemtModes(config),
    web: readWeb(config),
  }
}

/** The row's own vhost (`fields.source`) with the form's fields written over it; only changed fields are written, so other keys and values stay. */
function applyWebVhost(previousVhosts: unknown[], fields: MtprotoWebVhostFields): unknown {
  const previous = fields.source === undefined ? undefined : previousVhosts[fields.source]
  const old = asObject(previous)
  const was = old && fields.source !== undefined ? readWebVhost(old, fields.source) : null
  if (was && sameVhost(was, fields)) return previous
  const vhost: Record<string, unknown> = { ...old }
  if (!was || was.host !== fields.host) vhost.host = fields.host
  if (!was || was.basePath !== fields.basePath) {
    if (fields.basePath !== '') vhost.base_path = fields.basePath
    else delete vhost.base_path
  }
  if (!was || was.publicAddr !== fields.publicAddr) vhost.public_addr = fields.publicAddr
  // The form edits the http_upstream decoy only, the one mode the panel accepts.
  if (!was || was.decoyUpstream !== fields.decoyUpstream) vhost.decoy = { ...asObject(vhost.decoy), mode: 'http_upstream', upstream: fields.decoyUpstream }
  if (was ? was.secretMode !== fields.secretMode : fields.secretMode !== TELEMT_WEB_DEFAULT_SECRET_MODE) {
    vhost.user_profile = { ...asObject(vhost.user_profile), secret_mode: fields.secretMode }
  }
  return vhost
}

/** telemt's default public listeners, which it opens only while `server.listeners` is empty. */
function defaultNativeListeners(server: Record<string, unknown>): Record<string, unknown>[] {
  const ipv4 = server.listen_addr_ipv4
  const ipv6 = server.listen_addr_ipv6
  return [{ ip: typeof ipv4 === 'string' && ipv4 !== '' ? ipv4 : '0.0.0.0' }, { ip: typeof ipv6 === 'string' && ipv6 !== '' ? ipv6 : '::' }]
}

function newWebListener(port: number | null): Record<string, unknown> {
  // A front (Caddy, nginx) on the same host forwards to it and sends the client address in one X-Forwarded-For header.
  return { ip: '127.0.0.1', ...(port === null ? {} : { port }), transport: 'web', web_client_ip_source: 'x_forwarded_for', web_trusted_proxy_cidrs: ['127.0.0.1/32'] }
}

function applyWeb(next: Record<string, unknown>, config: Record<string, unknown>, web: MtprotoWebFields | null, current: MtprotoWebFields | null) {
  const server: Record<string, unknown> = { ...asObject(next.server) }
  const listeners = listenersOf(config)
  if (web === null) {
    const kept = listeners.filter(listener => !isWebListener(listener))
    if (kept.length) server.listeners = kept
    else delete server.listeners
    next.server = server
    delete next.web
    return
  }
  const webIndex = listeners.findIndex(isWebListener)
  if (webIndex === -1) {
    // Without this, adding the WEB listener would switch telemt's default native listeners off.
    server.listeners = [...(listeners.length ? listeners : defaultNativeListeners(server)), newWebListener(web.listenerPort)]
  } else if (web.listenerPort !== current?.listenerPort) {
    const listener: Record<string, unknown> = { ...asObject(listeners[webIndex]) }
    if (web.listenerPort === null) delete listener.port
    else listener.port = web.listenerPort
    server.listeners = listeners.map((item, index) => (index === webIndex ? listener : item))
  }
  next.server = server
  const section: Record<string, unknown> = { ...asObject(config.web) }
  const previous = Array.isArray(section.vhosts) ? section.vhosts : []
  section.enabled = true
  section.vhosts = web.vhosts.map(vhost => applyWebVhost(previous, vhost))
  next.web = section
}

/** A new config with the form's fields written; every other key is kept. An empty TLS domain removes the key. */
export function applyMtprotoFields(config: Record<string, unknown>, fields: MtprotoFields): Record<string, unknown> {
  const current = readMtprotoFields(config)
  const general = asObject(config.general) ?? {}
  const next: Record<string, unknown> = {
    ...config,
    inbound_tag: fields.inboundTag,
    general: { ...general, modes: { ...(asObject(general.modes) ?? {}), ...fields.modes } },
    server: { ...(asObject(config.server) ?? {}), port: fields.port },
  }
  const censorship = asObject(config.censorship)
  if (fields.tlsDomain !== '') {
    next.censorship = { ...censorship, tls_domain: fields.tlsDomain }
  } else if (censorship) {
    const rest = { ...censorship }
    delete rest.tls_domain
    next.censorship = rest
  }
  // The lists are written only when changed, so entries the form does not read (non-strings) stay as they are.
  if (!sameStrings(fields.tlsDomains, current.tlsDomains)) {
    const rest: Record<string, unknown> = { ...asObject(next.censorship) }
    if (fields.tlsDomains.length) rest.tls_domains = [...fields.tlsDomains]
    else delete rest.tls_domains
    next.censorship = rest
  }
  if (!sameWeb(fields.web, current.web)) applyWeb(next, config, fields.web, current.web)
  return next
}

/** The index in a `/server/listeners/<n>/...` path, or -1. */
function listenerIndex(path: string): number {
  const match = /^\/server\/listeners\/(\d+)(\/|$)/.exec(path)
  return match ? Number(match[1]) : -1
}

function issueField(config: Record<string, unknown>, issue: TelemtValidationIssue): MtprotoConfigIssue | null {
  const { code, path } = issue
  switch (code) {
    case 'TELEMT_INBOUND_TAG_INVALID':
      return 'inboundTag'
    case 'TELEMT_MODE_INVALID':
    case 'TELEMT_NO_MODE_ENABLED':
      return 'modes'
    case 'TELEMT_TLS_DOMAIN_REQUIRED':
    case 'TELEMT_TLS_DOMAIN_INVALID':
    case 'TELEMT_TLS_DOMAIN_PLACEHOLDER':
      return path.startsWith('/censorship/tls_domains') ? 'tlsDomains' : 'tlsDomain'
    case 'TELEMT_TLS_DOMAINS_INVALID':
      return 'tlsDomains'
    case 'TELEMT_PORT_INVALID': {
      if (path === '/server/port') return 'port'
      const index = listenerIndex(path)
      return index >= 0 && isWebListener(listenersOf(config)[index]) ? 'webListener' : 'listenerPort'
    }
    case 'TELEMT_LISTENER_PORT_MISMATCH':
      return 'listenerPort'
    case 'TELEMT_WEB_LISTENER_INVALID':
      return 'webListener'
    case 'TELEMT_WEB_INVALID':
      return path === '/web/vhosts' ? 'webVhost' : 'webListener'
    case 'TELEMT_WEB_BASE_PATH_INVALID':
      return 'webBasePath'
    case 'TELEMT_WEB_VHOST_INVALID':
    case 'TELEMT_WEB_DECOY_INVALID':
    case 'TELEMT_WEB_PROFILE_INVALID':
      return 'webVhost'
    default:
      return null
  }
}

/** Every issue the panel would reject, in the kit's order, each with the form field that shows it. */
export function mtprotoIssues(config: unknown): MtprotoIssue[] {
  const result = validateTelemtCoreConfig(config)
  if (result.ok) return []
  const root = asObject(config) ?? {}
  return result.issues.map(issue => ({ ...issue, field: issueField(root, issue) }))
}

/** The message for an issue: the field's translated message, or the kit's own text with its path. */
export function mtprotoIssueText(issue: MtprotoIssue, t: (key: string) => string): string {
  return issue.field ? t(`coreEditor.mtproto.issue.${issue.field}`) : `${issue.path}: ${issue.message}`
}
