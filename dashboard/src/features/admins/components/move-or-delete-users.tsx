import AdminFilterCombobox from '@/components/common/admin-filter-combobox'
import { Checkbox } from '@/components/ui/checkbox'
import { Label } from '@/components/ui/label'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import type { AdminSimple } from '@/service/api'
import { hasPermission, hasScopeAll } from '@/utils/rbac'
import { useCallback, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'

type UsersAction = 'move' | 'delete'

interface UsersDecision {
  action: UsersAction | undefined
  target: AdminSimple | null
  disableUsers: boolean
  deleteConfirmed: boolean
}

/**
 * What happens to users that lose their admin or have none. `canDelete` is up to the page: it depends on what is deleted there.
 * `areOwn` says that the users belong to the current admin or its own admins, so the "own" scope is enough to move them.
 */
export function useUsersDecision(canDelete = true, areOwn = false) {
  const { admin: currentAdmin } = useAdmin()
  // The server enforces the same rules; options the current admin cannot use are not offered.
  const canChangeUsers = areOwn ? hasPermission : hasScopeAll
  const availableActions = useMemo(() => {
    const actions: UsersAction[] = []
    // The picker lists the admins, which needs its own permission.
    if (canChangeUsers(currentAdmin, 'users', 'set_owner') && hasPermission(currentAdmin, 'admins', 'read_simple')) actions.push('move')
    if (canDelete) actions.push('delete')
    return actions
  }, [currentAdmin, canDelete, canChangeUsers])

  const initial = useMemo<UsersDecision>(() => ({ action: availableActions[0], target: null, disableUsers: false, deleteConfirmed: false }), [availableActions])
  const [changes, setChanges] = useState<Partial<UsersDecision>>({})
  const decision: UsersDecision = { ...initial, ...changes }

  const update = useCallback((next: Partial<UsersDecision>) => setChanges(prev => ({ ...prev, ...next })), [])
  const reset = useCallback(() => setChanges({}), [])
  const isComplete = decision.action === 'move' ? decision.target !== null : decision.action === 'delete' && decision.deleteConfirmed

  return { availableActions, decision, update, reset, isComplete, canDisable: canChangeUsers(currentAdmin, 'users', 'update') }
}

interface MoveOrDeleteUsersProps {
  state: ReturnType<typeof useUsersDecision>
  usersCount: number
  moveDescription: string
  /** Admins that cannot receive the users, by ID. */
  excludeIds?: number[]
}

/** Move the users to an admin (and optionally disable them), or delete them. */
export function MoveOrDeleteUsers({ state, usersCount, moveDescription, excludeIds }: MoveOrDeleteUsersProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { availableActions, decision, update, canDisable } = state

  const labels: Record<UsersAction, { title: string; description: string }> = {
    move: { title: t('admins.deleteUsers.move', { defaultValue: 'Move to an admin' }), description: moveDescription },
    delete: {
      title: t('admins.deleteUsers.delete', { defaultValue: 'Delete users' }),
      description: t('admins.deleteUsers.deleteDescription', { defaultValue: 'Users and their data are deleted permanently.' }),
    },
  }

  return (
    <div role="radiogroup" className="grid gap-2" dir={dir}>
      {availableActions.map(action => {
        const isSelected = decision.action === action
        const isDelete = action === 'delete'
        return (
          <div key={action} className={cn('rounded-md border p-3 transition-colors', isSelected && (isDelete ? 'border-destructive/60 bg-destructive/5' : 'border-primary/60 bg-primary/5'))}>
            <Label htmlFor={`users-action-${action}`} className="flex cursor-pointer items-start gap-3">
              <input
                type="radio"
                id={`users-action-${action}`}
                name="users-action"
                value={action}
                checked={isSelected}
                onChange={() => update({ action })}
                className="accent-primary mt-0.5 h-4 w-4 shrink-0 cursor-pointer"
              />
              <span className="space-y-1">
                <span className={cn('block text-sm font-medium', isDelete && 'text-destructive')}>{labels[action].title}</span>
                <span className="text-muted-foreground block text-xs leading-relaxed font-normal">{labels[action].description}</span>
              </span>
            </Label>
            {isSelected && !isDelete && (
              <div className="mt-3 space-y-3">
                <AdminFilterCombobox
                  value={decision.target?.username ?? ''}
                  onValueChange={() => undefined}
                  onAdminSelect={target => update({ target })}
                  includeAllOption={false}
                  excludeIds={excludeIds}
                  placeholder={t('admins.deleteUsers.selectTarget', { defaultValue: 'Select an admin' })}
                />
                {canDisable && (
                  <Label htmlFor="users-action-disable" className="flex cursor-pointer items-center gap-2 text-xs font-normal">
                    <Checkbox id="users-action-disable" checked={decision.disableUsers} onCheckedChange={checked => update({ disableUsers: checked === true })} />
                    {t('admins.deleteUsers.alsoDisable', { defaultValue: 'Also disable these users' })}
                  </Label>
                )}
              </div>
            )}
            {isSelected && isDelete && (
              <Label htmlFor="users-action-delete-confirm" className="mt-3 flex cursor-pointer items-center gap-2 text-xs font-normal">
                <Checkbox id="users-action-delete-confirm" checked={decision.deleteConfirmed} onCheckedChange={checked => update({ deleteConfirmed: checked === true })} />
                {t('admins.deleteUsers.deleteConfirm', { count: usersCount, defaultValue: 'I understand that {{count}} users will be deleted permanently.' })}
              </Label>
            )}
          </div>
        )
      })}
    </div>
  )
}
