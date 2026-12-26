import { describe, expect, test } from 'bun:test'
import type { AdminDetails } from '@/service/api'
import { canAccessRoute, canReadUserNodeUsage } from './rbac'

const admin = (permissions: Record<string, Record<string, unknown>>, extra: Record<string, unknown> = {}) =>
  ({
    username: 'reseller',
    role: { is_owner: false, permissions },
    ...extra,
  }) as unknown as AdminDetails

describe('canReadUserNodeUsage', () => {
  test('own-scope grant covers only the reseller users', () => {
    const reseller = admin({ users: { read: { scope: 1 }, read_node_usage: { scope: 1 } } })
    expect(canReadUserNodeUsage(reseller, 'reseller')).toBe(true)
    expect(canReadUserNodeUsage(reseller, 'other-admin')).toBe(false)
    expect(canReadUserNodeUsage(reseller, null)).toBe(false)
  })

  test('all-scope grant and existing nodes.stats keep the breakdown', () => {
    expect(canReadUserNodeUsage(admin({ users: { read_node_usage: { scope: 2 } } }), 'other-admin')).toBe(true)
    expect(canReadUserNodeUsage(admin({ nodes: { stats: true } }), 'other-admin')).toBe(true)
    expect(canReadUserNodeUsage(admin({}, { role: { is_owner: true, permissions: {} } }), 'other-admin')).toBe(true)
  })

  test('no grant means aggregate only and no Statistics page', () => {
    const reseller = admin({ users: { read: { scope: 1 }, read_node_usage: { scope: 1 } } })
    expect(canReadUserNodeUsage(admin({ users: { read: { scope: 1 } } }), 'reseller')).toBe(false)
    expect(canAccessRoute(reseller, '/statistics')).toBe(false)
    expect(canAccessRoute(reseller, '/users')).toBe(true)
  })
})
