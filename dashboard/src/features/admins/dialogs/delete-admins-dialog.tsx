import { AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { MoveOrDeleteUsers, useUsersDecision } from '@/features/admins/components/move-or-delete-users'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { AdminUsersAction, type AdminDetails } from '@/service/api'
import { translateHtml } from '@/utils/html-translation'
import { canManageAdmin, hasScopeAll } from '@/utils/rbac'
import { Loader2 } from 'lucide-react'
import { useEffect, useMemo } from 'react'
import { useTranslation } from 'react-i18next'

export interface AdminRemovalChoice {
  users_action: AdminUsersAction
  transfer_to?: number
  disable_users?: boolean
}

interface DeleteAdminsDialogProps {
  /** The admins to delete: one for a single deletion, several for a bulk deletion. */
  admins: AdminDetails[]
  open: boolean
  onOpenChange: (open: boolean) => void
  onConfirm: (choice: AdminRemovalChoice) => void | Promise<void>
  isPending?: boolean
}

/** Confirms deleting admins and, when they own users, asks whether to move those users to another admin or delete them. */
export function DeleteAdminsDialog({ admins, open, onOpenChange, onConfirm, isPending = false }: DeleteAdminsDialogProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { admin: currentAdmin } = useAdmin()
  const areOwnAdmins = admins.every(admin => currentAdmin?.id != null && admin.parent_id === currentAdmin.id)
  const usersDecision = useUsersDecision(
    admins.every(admin => canManageAdmin(currentAdmin, 'delete_users', admin)),
    areOwnAdmins,
  )
  const { availableActions, decision, isComplete, reset } = usersDecision

  const isBulk = admins.length > 1
  const usersCount = admins.reduce((sum, admin) => sum + (admin.total_users ?? 0), 0)
  const deletedIds = useMemo(() => admins.map(admin => admin.id).filter((id): id is number => typeof id === 'number'), [admins])

  useEffect(() => {
    if (open) reset()
  }, [open, reset])

  const hasUsers = usersCount > 0
  // Without the permission to move or delete the users, they can only stay without an owner.
  const keepsUsers = availableActions.length === 0
  // With scope "own" the server does not let users stay without an owner.
  const canKeepUsers = hasScopeAll(currentAdmin, 'admins', 'delete')
  const canConfirm = !isPending && (!hasUsers || (keepsUsers ? canKeepUsers : isComplete))

  const handleConfirm = () => {
    if (!canConfirm) return
    if (!hasUsers || keepsUsers) {
      void onConfirm({ users_action: AdminUsersAction.keep })
    } else if (decision.action === 'delete') {
      void onConfirm({ users_action: AdminUsersAction.delete })
    } else if (decision.target) {
      void onConfirm({ users_action: AdminUsersAction.transfer, transfer_to: decision.target.id, disable_users: decision.disableUsers })
    }
  }

  return (
    <AlertDialog open={open} onOpenChange={onOpenChange}>
      <AlertDialogContent dir={dir} className="max-w-lg">
        <AlertDialogHeader>
          <AlertDialogTitle>{isBulk ? t('admins.bulkDeleteTitle', { defaultValue: 'Delete Selected Admins' }) : t('admins.deleteAdmin')}</AlertDialogTitle>
          <AlertDialogDescription asChild>
            <div className="space-y-1">
              {isBulk ? (
                <span>
                  {t('admins.bulkDeletePrompt', {
                    count: admins.length,
                    defaultValue: 'Are you sure you want to delete {{count}} selected admins? This action cannot be undone.',
                  })}
                </span>
              ) : (
                <span dangerouslySetInnerHTML={{ __html: translateHtml(t, 'deleteAdmin.prompt', { name: admins[0]?.username ?? '' }) }} />
              )}
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>

        {hasUsers && keepsUsers && (
          <p className="text-muted-foreground text-sm">
            {canKeepUsers
              ? t('admins.deleteUsers.keepDescription', { count: usersCount, defaultValue: '{{count}} users will stay without an owner.' })
              : t('admins.deleteUsers.notAllowed', { count: usersCount, defaultValue: 'There are still {{count}} users here, and your role cannot move or delete them.' })}
          </p>
        )}
        {hasUsers && !keepsUsers && (
          <div className="space-y-3">
            <p className="text-sm font-medium">
              {t(isBulk ? 'admins.deleteUsers.bulkQuestion' : 'admins.deleteUsers.question', {
                count: usersCount,
                defaultValue: isBulk ? 'The selected admins own {{count}} users. What should happen to them?' : 'This admin owns {{count}} users. What should happen to them?',
              })}
            </p>
            <MoveOrDeleteUsers
              state={usersDecision}
              usersCount={usersCount}
              excludeIds={deletedIds}
              moveDescription={t('admins.deleteUsers.moveDescription', {
                defaultValue: "Users stay with the selected admin, and their used traffic is added to that admin's usage.",
              })}
            />
          </div>
        )}

        <AlertDialogFooter>
          <AlertDialogCancel disabled={isPending}>{t('cancel')}</AlertDialogCancel>
          <Button variant="destructive" onClick={handleConfirm} disabled={!canConfirm}>
            {isPending && <Loader2 className="h-4 w-4 animate-spin" />}
            {t('delete')}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
