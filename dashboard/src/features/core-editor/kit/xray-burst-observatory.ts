import type { Profile } from '@pasarguard/xray-config-kit'

export function uniqueNonEmptyTags(tags: (string | undefined)[] | undefined): string[] {
  return [...new Set((tags ?? []).filter((tag): tag is string => typeof tag === 'string' && tag.trim() !== ''))]
}

const OBSERVATION_EXCLUDED_PROTOCOLS = new Set(['blackhole', 'dns', 'loopback'])

export function collectOutboundSelectors(profile: Profile): string[] {
  return uniqueNonEmptyTags(profile.outbounds?.filter(outbound => !OBSERVATION_EXCLUDED_PROTOCOLS.has(outbound.protocol)).map(outbound => outbound.tag))
}
