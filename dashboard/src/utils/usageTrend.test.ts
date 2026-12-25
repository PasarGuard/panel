import { describe, expect, test } from 'bun:test'
import { Period } from '@/service/api'
import { getUsageTrend } from './usageTrend'

const at = (value: string) => new Date(value).getTime()
const points = (...rows: [string, number][]) => rows.map(([periodStart, usage]) => ({ periodStart, usage }))

describe('getUsageTrend', () => {
  const days = points(['2026-12-22T00:00:00+03:30', 100], ['2026-12-23T00:00:00+03:30', 150], ['2026-12-24T00:00:00+03:30', 15])

  test('leaves out the day that is still running', () => {
    expect(getUsageTrend(days, Period.day, '2026-12-22T00:00:00+03:30', at('2026-12-24T02:00:00+03:30'))).toBe(50)
  })

  test('counts a day as soon as it is over', () => {
    expect(getUsageTrend(days, Period.day, '2026-12-22T00:00:00+03:30', at('2026-12-25T00:00:00+03:30'))).toBe(-90)
  })

  test('leaves out a first hour that the range cuts off', () => {
    const hours = points(['2026-12-24T10:00:00Z', 5], ['2026-12-24T11:00:00Z', 60], ['2026-12-24T12:00:00Z', 20])
    expect(getUsageTrend(hours, Period.hour, '2026-12-24T10:50:00Z', at('2026-12-24T12:50:00Z'))).toBeNull()
  })

  test('treats minute periods as the 10 minutes they hold', () => {
    const minutes = points(['2026-12-24T10:00:00Z', 10], ['2026-12-24T10:10:00Z', 20], ['2026-12-24T10:20:00Z', 1])
    expect(getUsageTrend(minutes, Period.minute, '2026-12-24T10:00:00Z', at('2026-12-24T10:25:00Z'))).toBe(100)
  })

  test('compares finished months of different length', () => {
    const months = points(['2026-02-01T00:00:00Z', 10], ['2026-03-01T00:00:00Z', 20], ['2026-04-01T00:00:00Z', 1])
    expect(getUsageTrend(months, Period.month, '2026-02-01T00:00:00Z', at('2026-04-10T00:00:00Z'))).toBe(100)
  })

  test('has no trend across a period without usage, or from zero', () => {
    const now = at('2026-12-28T00:00:00Z')
    expect(getUsageTrend(points(['2026-12-22T00:00:00Z', 10], ['2026-12-24T00:00:00Z', 20]), Period.day, '2026-12-22T00:00:00Z', now)).toBeNull()
    expect(getUsageTrend(points(['2026-12-23T00:00:00Z', 0], ['2026-12-24T00:00:00Z', 20]), Period.day, '2026-12-22T00:00:00Z', now)).toBeNull()
  })
})
