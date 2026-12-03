import { describe, expect, it } from 'bun:test'

import { buildDefaultApplications } from './default-applications-catalog'
import { subscriptionApplicationSchema } from './subscription-settings-schema'

describe('default applications catalog', () => {
  const apps = buildDefaultApplications()

  it('lists Ghostlane on the four platforms it has a build for, with its import link', () => {
    const ghostlane = apps.filter(app => app.name === 'Ghostlane')
    expect(ghostlane.map(app => app.platform)).toEqual(['ios', 'android', 'windows', 'linux'])
    for (const app of ghostlane) {
      expect(app.import_url).toBe('ghostlane://add/{url}')
      expect(app.recommended).toBe(false)
      expect(app.download_links.map(link => link.language)).toEqual(['en', 'fa', 'ru', 'zh'])
    }
  })

  it('keeps one recommended application per platform', () => {
    for (const platform of ['ios', 'android', 'windows', 'linux']) {
      expect(apps.filter(app => app.platform === platform && app.recommended).length).toBe(1)
    }
  })

  it('builds applications the settings form accepts', () => {
    for (const app of apps) {
      expect(subscriptionApplicationSchema.safeParse(app).success).toBe(true)
    }
  })
})
