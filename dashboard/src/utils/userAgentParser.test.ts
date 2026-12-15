import { describe, expect, it } from 'bun:test'

import { parseUserAgent } from './userAgentParser'

describe('parseUserAgent', () => {
  it('names Ghostlane as a known client with its version', () => {
    expect(parseUserAgent('Ghostlane/1.0.511 (olcbox)')).toEqual({
      name: 'Ghostlane',
      version: '1.0.511',
      isKnownClient: true,
      iconType: 'mobile',
    })
  })

  it('still names Happ and leaves an unknown client to the fallback', () => {
    expect(parseUserAgent('Happ/3.2.1').name).toBe('Happ')
    expect(parseUserAgent('SomeClient/1.0')).toEqual({ name: 'SomeClient', isKnownClient: false, iconType: 'unknown' })
  })
})
