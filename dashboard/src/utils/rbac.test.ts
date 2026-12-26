import { test } from 'node:test'
import assert from 'node:assert/strict'
import { canAccessRoute } from './rbac.ts'

const admin = (isOwner: boolean) =>
  ({
    username: 'admin',
    role: { is_owner: isOwner, permissions: { settings: { read: true, read_general: true, update: true } } },
  }) as unknown as Parameters<typeof canAccessRoute>[0]

test('only the owner opens the Telegram settings', () => {
  assert.equal(canAccessRoute(admin(true), '/settings/telegram'), true)
  assert.equal(canAccessRoute(admin(false), '/settings/telegram'), false)
})

test('an admin with the settings permissions still opens the other settings', () => {
  for (const page of ['general', 'notifications', 'subscriptions', 'hwid', 'webhook', 'cleanup']) {
    assert.equal(canAccessRoute(admin(false), `/settings/${page}`), true, page)
  }
})
