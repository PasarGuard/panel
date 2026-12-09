import { describe, expect, it } from 'bun:test'

import { buildDefaultApplications } from './default-applications-catalog'
import { subscriptionApplicationSchema } from './subscription-settings-schema'

describe('default applications: DoDo', () => {
  const apps = buildDefaultApplications()
  const dodo = apps.filter(app => app.name === 'DoDo')

  it('lists DoDo on iOS, Android and Windows with its import link', () => {
    expect(dodo.map(app => app.platform)).toEqual(['ios', 'android', 'windows'])
    for (const app of dodo) {
      expect(app.import_url).toBe('dodoapp://add/{url}')
      expect(app.recommended).toBe(false)
    }
  })

  it('builds DoDo entries the settings form accepts', () => {
    for (const app of dodo) {
      expect(subscriptionApplicationSchema.safeParse(app).success).toBe(true)
    }
  })
})
