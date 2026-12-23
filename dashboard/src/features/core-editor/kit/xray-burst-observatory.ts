import type { Outbound, Profile } from '@pasarguard/xray-config-kit'

export function uniqueNonEmptyTags(tags: (string | undefined)[] | undefined): string[] {
  return [...new Set((tags ?? []).filter((tag): tag is string => typeof tag === 'string' && tag.trim() !== ''))]
}

const OBSERVATION_EXCLUDED_PROTOCOLS = new Set(['blackhole', 'dns', 'loopback'])

export function isObservableOutbound(outbound: Outbound): boolean {
  if (OBSERVATION_EXCLUDED_PROTOCOLS.has(outbound.protocol)) return false
  const first = outbound.protocol === 'freedom' ? outbound.settings?.firewall?.[0] : undefined
  return !(first?.action === 'block' && !first.network && !first.port && !first.ip?.length)
}

export function collectOutboundSelectors(profile: Profile): string[] {
  return uniqueNonEmptyTags(profile.outbounds?.filter(isObservableOutbound).map(outbound => outbound.tag))
}
