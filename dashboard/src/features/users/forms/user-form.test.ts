import { expect, test } from 'bun:test'
import { shadowsocksSettingsSchema, trojanSettingsSchema } from './user-form'

test('passwords have the limits of the API', () => {
  expect(shadowsocksSettingsSchema.safeParse({ password: 'a'.repeat(21) }).success).toBe(false)
  expect(shadowsocksSettingsSchema.safeParse({ password: 'a'.repeat(44) }).success).toBe(true)
  expect(trojanSettingsSchema.safeParse({ password: 'a'.repeat(64) }).success).toBe(true)
})
