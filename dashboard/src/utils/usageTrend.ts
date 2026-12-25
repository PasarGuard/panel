import { Period } from '@/service/api'
import { toChartPeriodStart, USAGE_RECORD_BUCKET_MINUTES } from './chart-period-utils'

const MINUTE_MS = 60 * 1000
const DAY_MS = 24 * 60 * MINUTE_MS

export type UsageTrendPoint = {
  periodStart: string
  usage: number
}

const getBucketEnd = (periodStart: string, period: Period): number => {
  const start = toChartPeriodStart(periodStart)
  if (period === Period.month) return start.add(1, 'month').valueOf()
  const minutes = period === Period.day ? 24 * 60 : period === Period.hour ? 60 : USAGE_RECORD_BUCKET_MINUTES
  return start.valueOf() + minutes * MINUTE_MS
}

/**
 * Change in percent between the last two finished periods, or null when there are no two to compare.
 *
 * The running period is left out: today until now is nearly always less than the whole of yesterday. So is a first
 * period that began before the queried range, because the range holds only its end, and a last one that the range cuts
 * off: a page that stays open keeps its range while it loads newer data.
 */
export const getUsageTrend = (points: UsageTrendPoint[], period: Period, range: { startDate: string; endDate: string }, now: number): number | null => {
  const start = toChartPeriodStart(range.startDate).valueOf()
  // A range of whole days ends at 23:59:59, one second before its last day does
  const end = Math.min(now, toChartPeriodStart(range.endDate).valueOf() + 1000)
  const finished = points.filter(point => toChartPeriodStart(point.periodStart).valueOf() >= start && getBucketEnd(point.periodStart, period) <= end)
  if (finished.length < 2) return null

  const [previous, last] = finished.slice(-2)
  // Periods without usage are missing from the data. Months may be off by a clock change.
  const gap = Math.abs(toChartPeriodStart(last.periodStart).valueOf() - getBucketEnd(previous.periodStart, period))
  if (gap > (period === Period.month ? DAY_MS : 0) || previous.usage <= 0) return null

  return ((last.usage - previous.usage) / previous.usage) * 100
}
