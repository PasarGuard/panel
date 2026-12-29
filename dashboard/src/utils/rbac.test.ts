import { test } from 'node:test'
import assert from 'node:assert/strict'
import type { AdminDetails } from '@/service/api'
import { canManageAdmin, getAssignableRoleIds } from './rbac.ts'

const admin = (admins: Record<string, unknown>, extra: Record<string, unknown> = {}) =>
  ({ id: 5, username: 'reseller', role: { name: 'reseller', is_owner: false, permissions: { admins } }, ...extra }) as unknown as AdminDetails

const owner = { id: 1, username: 'owner', role: { name: 'owner', is_owner: true } } as unknown as AdminDetails
const child = { id: 6, parent_id: 5 }
const stranger = { id: 7, parent_id: null }

test('scope own reaches the admin itself and its own admins only', () => {
  const reseller = admin({ update: { scope: 1 } })
  assert.equal(canManageAdmin(reseller, 'update', child), true)
  assert.equal(canManageAdmin(reseller, 'update', { id: 5, parent_id: 1 }), true)
  assert.equal(canManageAdmin(reseller, 'update', stranger), false)
  assert.equal(canManageAdmin(reseller, 'delete', child), false)
})

test('scope all, a plain grant and the owner reach every admin', () => {
  assert.equal(canManageAdmin(admin({ update: { scope: 2 } }), 'update', stranger), true)
  assert.equal(canManageAdmin(admin({ update: true }), 'update', stranger), true)
  assert.equal(canManageAdmin(owner, 'update', stranger), true)
})

test('scope none and a limited admin reach nobody', () => {
  assert.equal(canManageAdmin(admin({ update: { scope: 0 } }), 'update', child), false)
  assert.equal(canManageAdmin(admin({ update: { scope: 1 } }, { status: 'limited' }), 'update', child), false)
})

test('an admin without an id owns no admins', () => {
  assert.equal(canManageAdmin(admin({ update: { scope: 1 } }, { id: null }), 'update', stranger), false)
})

test('assignable roles come from the role and never restrict the owner', () => {
  const restricted = admin({}, { role: { name: 'reseller', is_owner: false, access: { allowed_role_ids: [3] } } })
  assert.deepEqual(getAssignableRoleIds(restricted), [3])
  assert.equal(getAssignableRoleIds(admin({})), null)
  assert.equal(getAssignableRoleIds(owner), null)
})
