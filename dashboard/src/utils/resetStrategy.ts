import type { DataLimitResetStrategy } from '@/service/api'

/**
 * The reset strategy to send with a user or template form. An admin who may not change it sends nothing on an edit, so
 * the saved strategy stays; `no_reset` would overwrite it.
 */
export function resetStrategyForSubmit(
  value: DataLimitResetStrategy | null | undefined,
  { allowed, editing, hasDataLimit }: { allowed: boolean; editing: boolean; hasDataLimit: boolean },
): DataLimitResetStrategy | undefined {
  if (!allowed && editing) return undefined
  return (allowed && hasDataLimit && value) || 'no_reset'
}
