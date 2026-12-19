import { describe, expect, it } from 'bun:test'

import { parseUserAgent } from './userAgentParser'

describe('parseUserAgent: DoDo', () => {
  it('names DoDo as a known client on every platform it sends', () => {
    for (const userAgent of ['DoDoApp/2.5.6 (iOS 26.1; iPhone17,2)', 'DoDoApp/2.5.6 (Android 15; SM-A145F)', 'DoDoApp/1.0.2 (Windows 11)']) {
      const info = parseUserAgent(userAgent)
      expect(info.name).toBe('DoDo')
      expect(info.isKnownClient).toBe(true)
      expect(info.iconType).toBe('mobile')
    }
  })

  it('still names Happ', () => {
    expect(parseUserAgent('Happ/3.2.1').name).toBe('Happ')
  })
})
