import type { DataLimitResetStrategy } from '@/service/api'

/**
 * The reset strategy to send with a user or template form. An admin who may not change it sends nothing on an edit, so
 * the saved strategy stays; `no_reset` would overwrite it. Without a data limit it is always `no_reset`: the reset job
 * does not check the limit, and a reset deletes the next plan.
 */
export function resetStrategyForSubmit(
  value: DataLimitResetStrategy | null | undefined,
  { allowed, editing, hasDataLimit }: { allowed: boolean; editing: boolean; hasDataLimit: boolean },
): DataLimitResetStrategy | undefined {
  if (!allowed && editing && hasDataLimit) return undefined
  return (allowed && hasDataLimit && value) || 'no_reset'
}
