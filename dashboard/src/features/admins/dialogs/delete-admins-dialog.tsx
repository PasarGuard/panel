import { AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Label } from '@/components/ui/label'
import AdminFilterCombobox from '@/components/common/admin-filter-combobox'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { AdminUsersAction, type AdminDetails, type AdminSimple } from '@/service/api'
import { translateHtml } from '@/utils/html-translation'
import { hasPermission, hasScopeAll } from '@/utils/rbac'
import { Loader2 } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'

export interface AdminRemovalChoice {
  users_action: AdminUsersAction
  transfer_to?: number
  disable_users?: boolean
}

type UsersChoice = typeof AdminUsersAction.transfer | typeof AdminUsersAction.delete

interface DeleteAdminsDialogProps {
  /** The admins to delete: one for a single deletion, several for a bulk deletion. */
  admins: AdminDetails[]
  open: boolean
  onOpenChange: (open: boolean) => void
  onConfirm: (choice: AdminRemovalChoice) => void | Promise<void>
  isPending?: boolean
}

/**
 * Confirms deleting admins and, when they own users, asks what happens to those users:
 * move them to another admin (and optionally disable them), or delete them.
 */
export function DeleteAdminsDialog({ admins, open, onOpenChange, onConfirm, isPending = false }: DeleteAdminsDialogProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { admin: currentAdmin } = useAdmin()

  const isBulk = admins.length > 1
  const usersCount = admins.reduce((sum, admin) => sum + (admin.total_users ?? 0), 0)
  const deletedIds = useMemo(() => admins.map(admin => admin.id).filter((id): id is number => typeof id === 'number'), [admins])

  // The server enforces the same rules; options the current admin cannot use are not offered.
  const availableChoices = useMemo(() => {
    const choices: UsersChoice[] = []
    // The picker lists the admins, which needs its own permission.
    if (hasScopeAll(currentAdmin, 'users', 'set_owner') && hasPermission(currentAdmin, 'admins', 'read_simple')) choices.push(AdminUsersAction.transfer)
    choices.push(AdminUsersAction.delete)
    return choices
  }, [currentAdmin])
  const canDisable = hasScopeAll(currentAdmin, 'users', 'update')

  const [choice, setChoice] = useState<UsersChoice>(availableChoices[0])
  const [target, setTarget] = useState<AdminSimple | null>(null)
  const [disableUsers, setDisableUsers] = useState(false)
  const [deleteConfirmed, setDeleteConfirmed] = useState(false)

  useEffect(() => {
    if (open) {
      setChoice(availableChoices[0])
      setTarget(null)
      setDisableUsers(false)
      setDeleteConfirmed(false)
    }
  }, [open, availableChoices])

  const hasUsers = usersCount > 0
  const canConfirm = !isPending && (!hasUsers || (choice === AdminUsersAction.transfer ? target !== null : deleteConfirmed))
  const isDestructive = !hasUsers || choice === AdminUsersAction.delete

  const handleConfirm = () => {
    if (!canConfirm) return
    if (!hasUsers) {
      void onConfirm({ users_action: AdminUsersAction.keep })
    } else if (choice === AdminUsersAction.delete) {
      void onConfirm({ users_action: AdminUsersAction.delete })
    } else if (target) {
      void onConfirm({ users_action: AdminUsersAction.transfer, transfer_to: target.id, disable_users: disableUsers })
    }
  }

  const choiceLabels: Record<UsersChoice, { title: string; description: string }> = {
    transfer: {
      title: t('admins.deleteUsers.transfer', { defaultValue: 'Move to another admin' }),
      description: t('admins.deleteUsers.transferDescription', {
        defaultValue: "Users stay with the selected admin, and their used traffic is added to that admin's usage.",
      }),
    },
    delete: {
      title: t('admins.deleteUsers.delete', { defaultValue: 'Delete users' }),
      description: t('admins.deleteUsers.deleteDescription', { defaultValue: 'Users and their data are deleted permanently.' }),
    },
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

        {hasUsers && (
          <div className="space-y-3">
            <p className="text-sm font-medium">
              {t(isBulk ? 'admins.deleteUsers.bulkQuestion' : 'admins.deleteUsers.question', {
                count: usersCount,
                defaultValue: isBulk ? 'The selected admins own {{count}} users. What should happen to them?' : 'This admin owns {{count}} users. What should happen to them?',
              })}
            </p>
            <div role="radiogroup" className="grid gap-2" dir={dir}>
              {availableChoices.map(option => (
                <div
                  key={option}
                  className={cn(
                    'rounded-md border p-3 transition-colors',
                    choice === option && (option === AdminUsersAction.delete ? 'border-destructive/60 bg-destructive/5' : 'border-primary/60 bg-primary/5'),
                  )}
                >
                  <Label htmlFor={`delete-admin-users-${option}`} className="flex cursor-pointer items-start gap-3">
                    <input
                      type="radio"
                      id={`delete-admin-users-${option}`}
                      name="delete-admin-users-action"
                      value={option}
                      checked={choice === option}
                      onChange={() => setChoice(option)}
                      className="accent-primary mt-0.5 h-4 w-4 shrink-0 cursor-pointer"
                    />
                    <span className="space-y-1">
                      <span className={cn('block text-sm font-medium', option === AdminUsersAction.delete && 'text-destructive')}>{choiceLabels[option].title}</span>
                      <span className="text-muted-foreground block text-xs leading-relaxed font-normal">{choiceLabels[option].description}</span>
                    </span>
                  </Label>
                  {option === AdminUsersAction.transfer && choice === AdminUsersAction.transfer && (
                    <div className="mt-3 space-y-3">
                      <AdminFilterCombobox
                        value={target?.username ?? ''}
                        onValueChange={() => undefined}
                        onAdminSelect={setTarget}
                        includeAllOption={false}
                        excludeIds={deletedIds}
                        placeholder={t('admins.deleteUsers.selectTarget', { defaultValue: 'Select an admin' })}
                      />
                      {canDisable && (
                        <Label htmlFor="delete-admin-users-disable" className="flex cursor-pointer items-center gap-2 text-xs font-normal">
                          <Checkbox id="delete-admin-users-disable" checked={disableUsers} onCheckedChange={checked => setDisableUsers(checked === true)} />
                          {t('admins.deleteUsers.alsoDisable', { defaultValue: 'Also disable these users' })}
                        </Label>
                      )}
                    </div>
                  )}
                  {option === AdminUsersAction.delete && choice === AdminUsersAction.delete && (
                    <Label htmlFor="delete-admin-users-confirm" className="mt-3 flex cursor-pointer items-center gap-2 text-xs font-normal">
                      <Checkbox id="delete-admin-users-confirm" checked={deleteConfirmed} onCheckedChange={checked => setDeleteConfirmed(checked === true)} />
                      {t('admins.deleteUsers.deleteConfirm', { count: usersCount, defaultValue: 'I understand that {{count}} users will be deleted permanently.' })}
                    </Label>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}

        <AlertDialogFooter>
          <AlertDialogCancel disabled={isPending}>{t('cancel')}</AlertDialogCancel>
          <Button variant={isDestructive ? 'destructive' : 'default'} onClick={handleConfirm} disabled={!canConfirm}>
            {isPending && <Loader2 className="h-4 w-4 animate-spin" />}
            {t('delete')}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
