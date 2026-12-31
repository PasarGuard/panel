import { DEFAULT_XRAY_CORE_CONFIG } from '@/lib/default-xray-core-config'
import { upgradeXrayConfig, buildXrayConfig, importXrayConfig, normalizeProfile } from '@pasarguard/xray-config-kit'
import type { Issue, JsonObject, JsonValue, Profile } from '@pasarguard/xray-config-kit'
import type { CoreKitValidationIssue } from '@pasarguard/core-kit'
import { validateCoreConfig } from '@pasarguard/core-kit'
import { filterCoreKitIssuesHidingInboundClients } from './inbound-clients-issue-filter'
import { flattenOutboundSettings, flattenProxyOutboundSettings } from './outbound-editor-json'
import { sanitizeProfileInbounds } from './sanitize-inbound'
import { validateXrayGeodata } from './xray-geodata'

function isEmptyCompiledConfig(config: unknown): boolean {
  return typeof config === 'object' && config !== null && !Array.isArray(config) && Object.keys(config as object).length === 0
}

function prepareProfileForKit(profile: Profile): Profile {
  const prepared = stripHysteriaInboundAuth(stripRealityInboundXverForKit(sanitizeProfileInbounds(normalizeProfile(JSON.parse(JSON.stringify(profile)) as Profile))))
  const raw = prepared.raw?.source ? { ...prepared.raw, source: normalizeDirectProtocolForKit(prepared.raw.source) } : prepared.raw
  const inbounds = prepared.inbounds.map(inbound => {
    if (!('streamAdvanced' in inbound) || !inbound.streamAdvanced) return inbound
    const streamAdvanced = { ...inbound.streamAdvanced }
    if (streamAdvanced.finalmask) streamAdvanced.finalmask = omitFinalmaskEmptyStrings(streamAdvanced.finalmask) as typeof streamAdvanced.finalmask
    // The kit validates and compiles this typed copy of FinalMask's QUIC settings.
    if (streamAdvanced.quicParams) streamAdvanced.quicParams = omitFinalmaskEmptyStrings(streamAdvanced.quicParams) as typeof streamAdvanced.quicParams
    return { ...inbound, streamAdvanced }
  })
  return { ...prepared, inbounds, raw }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isJsonValue(value: unknown): value is JsonValue {
  if (value === null) return true
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return true
  if (Array.isArray(value)) return value.every(isJsonValue)
  if (!isRecord(value)) return false
  return Object.values(value).every(v => v === undefined || isJsonValue(v))
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return isRecord(value) ? value : null
}

// The kit models Direct as "freedom". Keep the original source spelling for dashboard saves.
function normalizeDirectProtocolForKit(config: JsonObject): JsonObject {
  if (!Array.isArray(config.outbounds) || !config.outbounds.some(outbound => isRecord(outbound) && outbound.protocol === 'direct')) return config
  const outbounds = config.outbounds.map(outbound =>
    isRecord(outbound) && outbound.protocol === 'direct' ? { ...outbound, protocol: 'freedom' } : outbound,
  )
  return { ...config, outbounds }
}

function restoreDirectProtocol(profile: Profile, config: Record<string, unknown>): Record<string, unknown> {
  const source = profile.raw?.source?.outbounds
  if (!Array.isArray(source) || !Array.isArray(config.outbounds)) return config
  const tags = new Set(source.filter(outbound => isRecord(outbound) && outbound.protocol === 'direct').map(outbound => asRecord(outbound)?.tag))
  if (tags.size === 0) return config
  return {
    ...config,
    outbounds: config.outbounds.map(outbound =>
      isRecord(outbound) && outbound.protocol === 'freedom' && tags.has(outbound.tag) ? { ...outbound, protocol: 'direct' } : outbound,
    ),
  }
}

function realityXverValue(value: unknown): number | undefined {
  const n = typeof value === 'number' ? value : typeof value === 'string' && value.trim() !== '' ? Number(value) : NaN
  if (!Number.isFinite(n) || !Number.isInteger(n) || n < 0) return undefined
  return n
}

function inboundSettingString(rawInbound: unknown, key: string): string | undefined {
  const settings = asRecord(asRecord(rawInbound)?.settings)
  const value = settings?.[key]
  return typeof value === 'string' ? value : undefined
}

function patchVlessInboundEncryptionFromRaw(profile: Profile, raw: unknown): Profile {
  if (!isRecord(raw)) return profile
  const rawInbounds = raw.inbounds
  if (!Array.isArray(rawInbounds)) return profile

  const inbounds = profile.inbounds.map((inbound, index) => {
    if (inbound.protocol !== 'vless') return inbound
    const rawInbound = rawInbounds[index]
    const encryption = inboundSettingString(rawInbound, 'encryption')
    if (encryption === undefined) return inbound
    return { ...inbound, encryption } as typeof inbound
  })

  return { ...profile, inbounds }
}

function patchRealityInboundXverFromRaw(profile: Profile, raw: unknown): Profile {
  if (!isRecord(raw)) return profile
  const rawInbounds = raw.inbounds
  if (!Array.isArray(rawInbounds)) return profile

  const inbounds = profile.inbounds.map((inbound, index) => {
    const security = asRecord((inbound as { security?: unknown }).security)
    if (security?.type !== 'reality') return inbound
    const rawInbound = asRecord(rawInbounds[index])
    const streamSettings = asRecord(rawInbound?.streamSettings)
    const realitySettings = asRecord(streamSettings?.realitySettings)
    const xver = realityXverValue(realitySettings?.xver)
    if (xver === undefined) return inbound
    return {
      ...inbound,
      security: {
        ...security,
        xver,
      },
    } as unknown as typeof inbound
  })

  return { ...profile, inbounds }
}

function preserveInboundStreamSettingsFromRaw(profile: Profile, raw: unknown): Profile {
  if (!isRecord(raw)) return profile
  const rawInbounds = raw.inbounds
  if (!Array.isArray(rawInbounds)) return profile

  let changed = false
  const inbounds = profile.inbounds.map((inbound, index) => {
    if (inbound.protocol === 'unmanaged') return inbound
    if ('transport' in inbound && 'security' in inbound) return inbound

    const rawInbound = asRecord(rawInbounds[index])
    const streamSettings = rawInbound?.streamSettings
    if (!isJsonValue(streamSettings)) return inbound

    const currentRaw = Array.isArray((inbound as { raw?: unknown }).raw) ? [...((inbound as { raw?: unknown }).raw as unknown[])] : []
    const hasStreamPatch = currentRaw.some(entry => isRecord(entry) && entry.path === '/streamSettings')
    if (hasStreamPatch) return inbound

    changed = true
    return {
      ...inbound,
      raw: [
        ...currentRaw,
        {
          op: 'add',
          path: '/streamSettings',
          value: streamSettings,
        },
      ],
    } as typeof inbound
  })

  return changed ? { ...profile, inbounds } : profile
}

function preserveInboundSockoptFromRaw(profile: Profile, raw: unknown): Profile {
  if (!isRecord(raw)) return profile
  const rawInbounds = raw.inbounds
  if (!Array.isArray(rawInbounds)) return profile

  let changed = false
  const inbounds = profile.inbounds.map((inbound, index) => {
    if (inbound.protocol === 'unmanaged' || inbound.protocol === 'tun') return inbound

    const rawInbound = asRecord(rawInbounds[index])
    const streamSettings = asRecord(rawInbound?.streamSettings)
    const sockopt = asRecord(streamSettings?.sockopt)
    if (!sockopt || Object.keys(sockopt).length === 0 || !isJsonValue(sockopt)) return inbound

    const streamAdvanced = asRecord((inbound as { streamAdvanced?: unknown }).streamAdvanced)
    const currentSockopt = asRecord(streamAdvanced?.sockopt)
    if (currentSockopt && Object.keys(currentSockopt).length > 0) return inbound

    changed = true
    return {
      ...inbound,
      streamAdvanced: {
        ...(streamAdvanced ?? {}),
        sockopt: JSON.parse(JSON.stringify(sockopt)) as JsonValue,
      },
    } as typeof inbound
  })

  return changed ? { ...profile, inbounds } : profile
}

function stripRealityInboundXverForKit(profile: Profile): Profile {
  const inbounds = profile.inbounds.map(inbound => {
    const security = asRecord((inbound as { security?: unknown }).security)
    if (security?.type !== 'reality' || !Object.prototype.hasOwnProperty.call(security, 'xver')) return inbound
    const { xver: _xver, ...restSecurity } = security
    return { ...inbound, security: restSecurity } as unknown as typeof inbound
  })

  return { ...profile, inbounds }
}

function stripHysteriaInboundAuth(profile: Profile): Profile {
  let changed = false
  const inbounds = profile.inbounds.map(inbound => {
    if (inbound.protocol !== 'hysteria') return inbound

    const transport = asRecord((inbound as { transport?: unknown }).transport)
    const nextTransport = transport ? { ...transport } : undefined
    const hadTransportAuth = Boolean(nextTransport && Object.prototype.hasOwnProperty.call(nextTransport, 'auth'))
    if (nextTransport) delete nextTransport.auth

    const clients = Array.isArray((inbound as { clients?: unknown }).clients) ? ((inbound as { clients?: unknown[] }).clients ?? []) : []
    const hasClients = clients.length > 0
    if (!hadTransportAuth && !hasClients) return inbound

    changed = true
    return {
      ...inbound,
      clients: [],
      ...(nextTransport ? { transport: nextTransport } : {}),
    } as typeof inbound
  })

  return changed ? { ...profile, inbounds } : profile
}

function applyVlessInboundEncryptionToCompiledConfig(profile: Profile, config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.inbounds)) return config
  const inbounds = config.inbounds.map((compiledInbound, index) => {
    if (!isRecord(compiledInbound) || compiledInbound.protocol !== 'vless') return compiledInbound
    const profileInbound = profile.inbounds?.[index]
    if (profileInbound?.protocol !== 'vless') return compiledInbound
    const encryption = typeof profileInbound.encryption === 'string' ? profileInbound.encryption : undefined
    if (encryption === undefined) return compiledInbound
    const normalizedEncryption = encryption.trim()
    if (normalizedEncryption === '' || normalizedEncryption === 'none') return compiledInbound
    const settings = isRecord(compiledInbound.settings) ? { ...compiledInbound.settings } : {}
    settings.encryption = encryption
    return { ...compiledInbound, settings }
  })
  return { ...config, inbounds }
}

/**
 * `xray-config-kit`'s `compileRealityServer` drops `xver`, `fingerprint`, `publicKey`, and `mldsa65Verify`.
 * The importer reads these fields, so without re-applying them after compile, edits made in the panel
 * (e.g. picking a uTLS fingerprint) are silently lost on the next round-trip.
 */
function applyRealityInboundExtrasToCompiledConfig(profile: Profile, config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.inbounds)) return config

  let changed = false
  const inbounds = config.inbounds.map((compiledInbound, index) => {
    if (!isRecord(compiledInbound)) return compiledInbound
    const profileInbound = profile.inbounds?.[index]
    const security = asRecord((profileInbound as { security?: unknown } | undefined)?.security)
    if (security?.type !== 'reality') return compiledInbound

    const xver = realityXverValue(security.xver)
    const fingerprint = typeof security.fingerprint === 'string' && security.fingerprint.trim() !== '' ? security.fingerprint : undefined
    const publicKey = typeof security.publicKey === 'string' && security.publicKey.trim() !== '' ? security.publicKey : undefined
    const mldsa65Verify = typeof security.mldsa65Verify === 'string' && security.mldsa65Verify.trim() !== '' ? security.mldsa65Verify : undefined

    if (xver === undefined && fingerprint === undefined && publicKey === undefined && mldsa65Verify === undefined) {
      return compiledInbound
    }

    const streamSettings = isRecord(compiledInbound.streamSettings) ? { ...compiledInbound.streamSettings } : {}
    const realitySettings = isRecord(streamSettings.realitySettings) ? { ...streamSettings.realitySettings } : {}
    if (xver !== undefined) realitySettings.xver = xver
    if (fingerprint !== undefined) realitySettings.fingerprint = fingerprint
    if (publicKey !== undefined) realitySettings.publicKey = publicKey
    if (mldsa65Verify !== undefined) realitySettings.mldsa65Verify = mldsa65Verify
    streamSettings.realitySettings = realitySettings
    changed = true
    return { ...compiledInbound, streamSettings }
  })

  return changed ? { ...config, inbounds } : config
}

const UNMODELED_TOP_LEVEL_KEYS_TO_PRESERVE = ['policy', 'api', 'stats', 'metrics', 'fakeDns', 'observatory', 'burstObservatory', 'reverse', 'transport', 'geodata', 'version'] as const

function preserveUnmodeledTopLevelSections(profile: Profile, raw: unknown): Profile {
  if (!isRecord(raw)) return profile

  const topLevel: Record<string, JsonValue> = { ...(profile.raw?.topLevel ?? {}) }
  let changed = false
  for (const key of UNMODELED_TOP_LEVEL_KEYS_TO_PRESERVE) {
    if (!(key in raw)) continue
    const value = raw[key]
    if (value === undefined || !isJsonValue(value)) continue
    topLevel[key] = value
    changed = true
  }

  if (!changed) return profile
  return {
    ...profile,
    raw: {
      ...(profile.raw ?? {}),
      topLevel,
    },
  } as Profile
}

function applyUnmodeledTopLevelSectionsToCompiledConfig(profile: Profile, config: Record<string, unknown>): Record<string, unknown> {
  const topLevel = profile.raw?.topLevel
  if (!isRecord(topLevel)) return config

  let next: Record<string, unknown> | undefined
  for (const key of UNMODELED_TOP_LEVEL_KEYS_TO_PRESERVE) {
    if (!Object.prototype.hasOwnProperty.call(topLevel, key)) continue
    const value = topLevel[key]
    if (!isJsonValue(value)) continue
    next ??= { ...config }
    next[key] = JSON.parse(JSON.stringify(value)) as JsonValue
  }

  return next ?? config
}

function applyInboundSockoptToCompiledConfig(profile: Profile, config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.inbounds)) return config
  const inbounds = config.inbounds.map((compiledInbound, index) => {
    if (!isRecord(compiledInbound)) return compiledInbound
    const profileInbound = profile.inbounds?.[index] as { streamAdvanced?: { sockopt?: unknown } } | undefined
    const sockopt = profileInbound?.streamAdvanced?.sockopt
    if (!isRecord(sockopt) || Object.keys(sockopt).length === 0) return compiledInbound
    const streamSettings = isRecord(compiledInbound.streamSettings) ? { ...compiledInbound.streamSettings } : {}
    streamSettings.sockopt = sockopt
    return { ...compiledInbound, streamSettings }
  })
  return { ...config, inbounds }
}

function addFinalmaskFragmentCompatibility(finalmask: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(finalmask.tcp)) return finalmask

  let changed = false
  const tcp = finalmask.tcp.map(layerValue => {
    if (!isRecord(layerValue) || layerValue.type !== 'fragment') return layerValue
    const settings = asRecord(layerValue.settings)
    if (!settings) return layerValue

    let nextSettings: Record<string, unknown> | undefined
    const lengths = settings.lengths
    if ((settings.length == null || settings.length === '') && Array.isArray(lengths) && lengths.length > 0) {
      nextSettings = { ...settings, length: lengths[0] }
    }
    const delays = settings.delays
    if ((settings.delay == null || settings.delay === '') && Array.isArray(delays) && delays.length > 0) {
      nextSettings = { ...(nextSettings ?? settings), delay: delays[0] }
    }
    if (!nextSettings) return layerValue

    changed = true
    return { ...layerValue, settings: nextSettings }
  })

  return changed ? { ...finalmask, tcp } : finalmask
}

function omitFinalmaskEmptyStrings(value: unknown): unknown {
  if (Array.isArray(value)) return value.filter(item => item !== '').map(omitFinalmaskEmptyStrings)
  if (!isRecord(value)) return value
  return Object.fromEntries(
    Object.entries(value)
      .filter(([, item]) => item !== '')
      .map(([key, item]) => [key, omitFinalmaskEmptyStrings(item)]),
  )
}

function applyFinalmaskPersistenceRules(config: Record<string, unknown>): Record<string, unknown> {
  let changed = false
  const result = { ...config }

  for (const section of ['inbounds', 'outbounds'] as const) {
    const entries = config[section]
    if (!Array.isArray(entries)) continue

    const nextEntries = entries.map(entry => {
      if (!isRecord(entry)) return entry
      const streamSettings = asRecord(entry.streamSettings)
      const finalmask = asRecord(streamSettings?.finalmask)
      if (!streamSettings || !finalmask) return entry

      // Imported source JSON and raw patches can supply FinalMask values after compilation.
      const cleanFinalmask = section === 'inbounds' ? (omitFinalmaskEmptyStrings(finalmask) as Record<string, unknown>) : finalmask
      const compatibleFinalmask = addFinalmaskFragmentCompatibility(cleanFinalmask)
      if (compatibleFinalmask === finalmask) return entry
      changed = true
      return {
        ...entry,
        streamSettings: { ...streamSettings, finalmask: compatibleFinalmask },
      }
    })
    result[section] = nextEntries
  }

  return changed ? result : config
}

function normalizeHysteriaSettingsForCore(config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.inbounds)) return config

  let changed = false
  const inbounds = config.inbounds.map(compiledInbound => {
    if (!isRecord(compiledInbound)) return compiledInbound
    const streamSettings = isRecord(compiledInbound.streamSettings) ? { ...compiledInbound.streamSettings } : null
    if (!streamSettings || streamSettings.network !== 'hysteria') return compiledInbound

    let inboundChanged = false
    const hysteriaSettings = isRecord(streamSettings.hysteriaSettings) ? { ...streamSettings.hysteriaSettings } : {}
    if (Object.prototype.hasOwnProperty.call(hysteriaSettings, 'auth')) {
      delete hysteriaSettings.auth
      inboundChanged = true
    }
    if (Object.prototype.hasOwnProperty.call(hysteriaSettings, 'ignoreClientBandwidth')) {
      delete hysteriaSettings.ignoreClientBandwidth
      inboundChanged = true
    }
    let udpmasks = Array.isArray(hysteriaSettings.udpmasks) ? hysteriaSettings.udpmasks : undefined
    if (udpmasks) {
      delete hysteriaSettings.udpmasks
      inboundChanged = true
    }
    if (Array.isArray(streamSettings.udpmasks)) {
      udpmasks = streamSettings.udpmasks
      delete streamSettings.udpmasks
      inboundChanged = true
    }
    if (udpmasks && udpmasks.length > 0) {
      const finalmask = isRecord(streamSettings.finalmask) ? { ...streamSettings.finalmask } : {}
      // Prefer an existing finalmask.udp (password + packetSize, etc.); only migrate legacy udpmasks when absent.
      if (!Array.isArray(finalmask.udp) || finalmask.udp.length === 0) {
        finalmask.udp = udpmasks
        streamSettings.finalmask = finalmask
        inboundChanged = true
      }
    }

    const settings = isRecord(compiledInbound.settings) ? { ...compiledInbound.settings } : {}
    if (Array.isArray(settings.clients) && settings.clients.length > 0) {
      settings.clients = []
      inboundChanged = true
    }
    if (Object.prototype.hasOwnProperty.call(settings, 'auth')) {
      delete settings.auth
      inboundChanged = true
    }

    if (!inboundChanged) return compiledInbound
    streamSettings.hysteriaSettings = hysteriaSettings
    changed = true
    return { ...compiledInbound, settings, streamSettings }
  })

  return changed ? { ...config, inbounds } : config
}

function applyHysteriaTransportUdpmasksToCompiledConfig(profile: Profile, config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.inbounds)) return config

  let changed = false
  const inbounds = config.inbounds.map((compiledInbound, index) => {
    if (!isRecord(compiledInbound)) return compiledInbound
    const profileInbound = profile.inbounds?.[index]
    const transport = asRecord((profileInbound as { transport?: unknown } | undefined)?.transport)
    const udpmasks = transport?.type === 'hysteria' && Array.isArray(transport.udpmasks) ? transport.udpmasks : undefined
    if (!udpmasks || udpmasks.length === 0) return compiledInbound

    const streamSettings = isRecord(compiledInbound.streamSettings) ? { ...compiledInbound.streamSettings } : {}
    const finalmask = isRecord(streamSettings.finalmask) ? { ...streamSettings.finalmask } : {}
    // Do not clobber finalmask.udp already compiled from streamAdvanced (includes packetSize / other layers).
    if (Array.isArray(finalmask.udp) && finalmask.udp.length > 0) return compiledInbound
    finalmask.udp = udpmasks
    streamSettings.finalmask = finalmask
    changed = true
    return { ...compiledInbound, streamSettings }
  })

  return changed ? { ...config, inbounds } : config
}

const WIREGUARD_INBOUND_STREAM_KEYS = new Set(['sockopt', 'finalmask'])

/**
 * Xray WireGuard inbounds read only sockopt and finalmask from `streamSettings`; the kit also compiles network,
 * security and their settings (and verbatim source may carry stale ws/tls), so keep just those two keys.
 */
function keepWireguardInboundStreamOptions(config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.inbounds)) return config

  let changed = false
  const inbounds = config.inbounds.map(compiledInbound => {
    if (!isRecord(compiledInbound) || compiledInbound.protocol !== 'wireguard' || !isRecord(compiledInbound.streamSettings)) return compiledInbound
    const streamSettings = compiledInbound.streamSettings
    const kept = Object.fromEntries(Object.entries(streamSettings).filter(([key]) => WIREGUARD_INBOUND_STREAM_KEYS.has(key.toLowerCase())))
    if (Object.keys(kept).length === Object.keys(streamSettings).length) return compiledInbound
    changed = true
    const next = { ...compiledInbound }
    if (Object.keys(kept).length > 0) next.streamSettings = kept
    else delete next.streamSettings
    return next
  })

  return changed ? { ...config, inbounds } : config
}

/**
 * The kit clones outbound `settings` from the model, but its source merge (`mergeJsonPreservingSource`) then restores
 * source keys it does not know (`kernelMode`, `remoteDNS`, `DNS`) and merges the untagged `peers` by index, so keys,
 * peer fields and peers deleted in the WireGuard outbound editor would come back on save. A WireGuard outbound that
 * matches the model at its index (same protocol and tag) therefore takes the model settings as they are; for an
 * unedited import they equal the source settings. For raw settings patches, compile without the source merge so
 * patches retain precedence and removed settings/peers cannot be restored from the source.
 */
function applyWireguardOutboundSettingsFromProfile(profile: Profile, config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.outbounds)) return config

  let changed = false
  let patchedConfig: Record<string, unknown> | undefined
  const outbounds = config.outbounds.map((compiledOutbound, index) => {
    if (!isRecord(compiledOutbound) || compiledOutbound.protocol !== 'wireguard' || !isRecord(compiledOutbound.settings)) return compiledOutbound
    const profileOutbound = profile.outbounds?.[index]
    if (profileOutbound?.protocol !== 'wireguard' || profileOutbound.tag !== compiledOutbound.tag) return compiledOutbound
    changed = true
    const settingsPath = `/outbounds/${index}/settings`
    const hasSettingsPatch = profileOutbound.raw?.some(p => p.path === '/settings' || p.path.startsWith('/settings/'))
      || profile.raw?.patches?.some(p => p.path === '/outbounds' || p.path === `/outbounds/${index}` || p.path === settingsPath || p.path.startsWith(`${settingsPath}/`))
    if (hasSettingsPatch) {
      patchedConfig ??= buildXrayConfig({ ...profile, raw: { ...profile.raw, source: undefined, sourceProfileFingerprint: undefined } }, { mode: 'permissive' }).config as Record<string, unknown>
      const patchedOutbound = Array.isArray(patchedConfig.outbounds) ? asRecord(patchedConfig.outbounds[index]) : null
      if (patchedOutbound) {
        const next = { ...compiledOutbound }
        if ('settings' in patchedOutbound) next.settings = JSON.parse(JSON.stringify(patchedOutbound.settings))
        else delete next.settings
        return next
      }
    }
    const settings = JSON.parse(JSON.stringify(asRecord(profileOutbound.settings) ?? {})) as Record<string, unknown>
    return { ...compiledOutbound, settings }
  })

  return changed ? { ...config, outbounds } : config
}

function flattenLegacyProxyOutbounds(config: Record<string, unknown>): Record<string, unknown> {
  if (!Array.isArray(config.outbounds)) return config
  const outbounds = config.outbounds.map(outbound => {
    if (!isRecord(outbound) || typeof outbound.protocol !== 'string' || !isRecord(outbound.settings)) return outbound
    const settings = outbound.settings
    if (!('vnext' in settings) && !('servers' in settings)) return outbound
    return { ...outbound, settings: flattenProxyOutboundSettings(outbound.protocol, settings) }
  })
  return { ...config, outbounds }
}

// The kit's source merge preserves missing reverse settings. Let the edited outbound own this object.
function prepareVlessReverseSettings(profile: Profile): Profile {
  const raw = profile.raw
  const source = raw?.source
  if (!isRecord(source) || !Array.isArray(source.outbounds)) return profile

  const vlessOutbounds = new Map(profile.outbounds?.filter(outbound => outbound.protocol === 'vless').map(outbound => [outbound.tag, outbound]))
  let changed = false
  const outbounds = source.outbounds.map(outbound => {
    if (!isRecord(outbound) || outbound.protocol !== 'vless' || typeof outbound.tag !== 'string' || !isRecord(outbound.settings)) return outbound
    const model = vlessOutbounds.get(outbound.tag)
    if (!model) return outbound
    const settings = flattenProxyOutboundSettings('vless', outbound.settings)
    if (!('reverse' in settings) || JSON.stringify(settings.reverse) === JSON.stringify(flattenOutboundSettings(model).reverse)) return outbound
    delete settings.reverse
    changed = true
    return { ...outbound, settings }
  })

  return changed ? { ...profile, raw: { ...raw, source: { ...source, outbounds }, sourceProfileFingerprint: undefined } } : profile
}

/**
 * Issues from {@link buildXrayConfig} in strict mode when the profile does not compile (schema / semantic / unsafe patches, …).
 */
export function getXrayStrictCompileBlockers(profile: Profile): Issue[] {
  const { config, issues } = buildXrayConfig(prepareProfileForKit(profile), { mode: 'strict' })
  if (!isEmptyCompiledConfig(config)) return []
  const errors = issues.filter(i => i.severity === 'error')
  return errors.length > 0 ? errors : issues
}

export type XrayPersistValidationResult = { ok: true; config: Record<string, unknown> } | { ok: false; strictBlockers: Issue[]; coreKitIssues: CoreKitValidationIssue[] }

export function importRawToProfile(raw: unknown): { profile: Profile; issues: Issue[] } {
  const upgrade = isRecord(raw) ? upgradeXrayConfig(raw as Record<string, JsonValue>) : undefined
  if (upgrade) raw = upgrade.config
  const kitInput = upgrade ? normalizeDirectProtocolForKit(upgrade.config) : raw
  const imported = importXrayConfig(kitInput)
  const importedProfile = upgrade && kitInput !== raw && imported.profile.raw?.source
    ? { ...imported.profile, raw: { ...imported.profile.raw, source: upgrade.config } }
    : imported.profile
  const normalized = sanitizeProfileInbounds(normalizeProfile(importedProfile))
  const withVlessEncryption = patchVlessInboundEncryptionFromRaw(normalized, raw)
  const withRealityXver = patchRealityInboundXverFromRaw(withVlessEncryption, raw)
  const withInboundSockopt = preserveInboundSockoptFromRaw(withRealityXver, raw)
  const withInboundStreamSettings = preserveInboundStreamSettingsFromRaw(withInboundSockopt, raw)
  const profile = stripHysteriaInboundAuth(
    preserveUnmodeledTopLevelSections(
      withInboundStreamSettings,
      raw,
    ),
  )

  return { profile, issues: [...(upgrade?.issues ?? []), ...imported.issues] }
}

export function profileToPersistedConfig(profile: Profile): Record<string, unknown> {
  const prepared = prepareVlessReverseSettings(prepareProfileForKit(profile))
  const { config } = buildXrayConfig(prepared, { mode: 'permissive' })
  const result = normalizeHysteriaSettingsForCore(
    applyHysteriaTransportUdpmasksToCompiledConfig(
      prepared,
      applyRealityInboundExtrasToCompiledConfig(profile, applyVlessInboundEncryptionToCompiledConfig(prepared, applyInboundSockoptToCompiledConfig(prepared, config as Record<string, unknown>))),
    ),
  )

  const withTopLevel = applyFinalmaskPersistenceRules(applyUnmodeledTopLevelSectionsToCompiledConfig(prepared, result))
  const withWireguardSettings = keepWireguardInboundStreamOptions(applyWireguardOutboundSettingsFromProfile(prepared, withTopLevel))
  return restoreDirectProtocol(profile, flattenLegacyProxyOutbounds(withWireguardSettings))
}

function validateXrayCoreConfig(config: Record<string, unknown>) {
  const result = validateCoreConfig('xray', config)
  const log = asRecord(config.log)
  if (!log || result.ok || !result.issues.some(issue => issue.code === 'XCK_XRAY_STRICT_UNKNOWN_FIELD' && issue.path === '/log/logLevel')) return result

  // The bundled parity manifest uses the legacy spelling, which Xray also accepts.
  const { logLevel, ...rest } = log
  const compatible = validateCoreConfig('xray', { ...config, log: { ...rest, loglevel: logLevel } })
  return compatible.ok ? { ...compatible, config } : compatible
}

/**
 * Persist validation: strict-mode Xray compile blockers from xray-config-kit plus core-kit checks on permissive JSON
 * (inbound clients noise filtered out). Warnings and info-level issues do not block save.
 */
export function validateProfileForPersist(profile: Profile): XrayPersistValidationResult {
  const config = profileToPersistedConfig(profile)
  const strictBlockers = [...getXrayStrictCompileBlockers(profile), ...validateXrayGeodata(config.geodata)]
  const r = validateXrayCoreConfig(config)
  const coreKitIssues = r.ok ? [] : filterCoreKitIssuesHidingInboundClients([...r.issues])

  const blockingStrict = strictBlockers.filter(i => i.severity !== 'warning' && i.severity !== 'info')
  const blockingCoreKit = coreKitIssues.filter(i => i.severity !== 'warning' && i.severity !== 'info')

  if (blockingStrict.length > 0 || blockingCoreKit.length > 0) {
    return { ok: false, strictBlockers: blockingStrict, coreKitIssues: blockingCoreKit }
  }
  return { ok: true, config }
}

export function createNewXrayProfile(): Profile {
  const { profile } = importRawToProfile(DEFAULT_XRAY_CORE_CONFIG)
  return profile
}
