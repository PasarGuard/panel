import type { JsonObject, JsonValue, Profile } from '@pasarguard/xray-config-kit'

export function readJsonObject(value: JsonValue | undefined): JsonObject | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as JsonObject) : undefined
}

export function patchJsonObject(value: JsonObject | undefined, patch: Record<string, JsonValue | undefined>): Record<string, JsonValue> {
  const fields = Object.entries({ ...value, ...patch })
  return Object.fromEntries(fields.filter((entry): entry is [string, JsonValue] => entry[1] !== undefined))
}

function updateSource(profile: Profile, key: string, value: JsonObject | undefined): Profile['raw'] {
  if (!profile.raw?.source) return profile.raw
  // The compiler merges from the imported source, so remove cleared fields there as well.
  return { ...profile.raw, source: patchJsonObject(profile.raw.source, { [key]: value }) }
}

export function readTopLevelObject(profile: Profile, key: string): JsonObject | undefined {
  return readJsonObject(profile.raw?.topLevel?.[key])
}

export function setTopLevelObject(profile: Profile, key: string, value: JsonObject | undefined): Profile {
  const topLevel = patchJsonObject(profile.raw?.topLevel, { [key]: value })
  return {
    ...profile,
    raw: { ...updateSource(profile, key, value), topLevel: Object.keys(topLevel).length ? topLevel : undefined },
  }
}

export function setProfileLog(profile: Profile, value: JsonObject | undefined): Profile {
  return { ...profile, log: value, raw: updateSource(profile, 'log', value) }
}

export function patchProfileLog(profile: Profile, patch: Record<string, JsonValue | undefined>): Profile {
  return setProfileLog(profile, patchJsonObject(profile.log, patch))
}
