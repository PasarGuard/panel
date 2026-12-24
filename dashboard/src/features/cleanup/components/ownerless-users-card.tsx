import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { MoveOrDeleteUsers, useUsersDecision } from '@/features/admins/components/move-or-delete-users'
import { useOwnerlessUsersCount } from '@/features/cleanup/hooks/use-ownerless-users-count'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { useDeleteExpiredUsers, useMoveOwnerlessUsers } from '@/service/api'
import { hasScopeAll } from '@/utils/rbac'
import { useQueryClient } from '@tanstack/react-query'
import { Loader2, UserRoundX } from 'lucide-react'
import { useEffect, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import { useSearchParams } from 'react-router'
import { toast } from 'sonner'

/** Users without an admin, e.g. left behind by a deleted admin: move them to an admin or delete them. */
export function OwnerlessUsersCard() {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { admin } = useAdmin()
  const queryClient = useQueryClient()
  const count = useOwnerlessUsersCount()
  const usersDecision = useUsersDecision(hasScopeAll(admin, 'users', 'delete'))
  const { decision, isComplete, reset, availableActions } = usersDecision
  const moveMutation = useMoveOwnerlessUsers()
  const deleteMutation = useDeleteExpiredUsers()
  const isPending = moveMutation.isPending || deleteMutation.isPending
  const isMove = decision.action === 'move'

  // The warning on the users page links here, below the other cleanup cards
  const cardRef = useRef<HTMLDivElement>(null)
  const [searchParams] = useSearchParams()
  const isLinkedTo = searchParams.get('section') === 'ownerless-users'
  const isShown = count !== undefined && availableActions.length > 0
  useEffect(() => {
    if (isLinkedTo && isShown) cardRef.current?.scrollIntoView({ block: 'center' })
  }, [isLinkedTo, isShown])

  if (count === undefined || !isShown) return null

  const handleConfirm = async () => {
    try {
      if (isMove && decision.target) {
        const response = await moveMutation.mutateAsync({ data: { admin_id: decision.target.id, disable_users: decision.disableUsers } })
        toast.success(t('settings.cleanup.ownerless.moveSuccess', { count: response.count, admin: decision.target.username }))
      } else {
        const response = await deleteMutation.mutateAsync({ params: { target: 'ownerless' } })
        toast.success(t('settings.cleanup.ownerless.deleteSuccess', { count: response.count }))
      }
      reset()
      queryClient.invalidateQueries({ queryKey: ['/api/users'] })
      queryClient.invalidateQueries({ queryKey: ['/api/admins'] })
    } catch (error: any) {
      const detail = error?.data?.detail
      toast.error(t('settings.cleanup.ownerless.failed'), { description: typeof detail === 'string' ? detail : error?.message })
    }
  }

  return (
    <Card ref={cardRef}>
      <CardHeader className="p-4 sm:p-6">
        <CardTitle className="flex items-center gap-2 text-base font-semibold sm:text-lg">
          <UserRoundX className="h-5 w-5" />
          {t('settings.cleanup.ownerless.title')}
        </CardTitle>
        <CardDescription className="text-xs sm:text-sm">{t('settings.cleanup.ownerless.description')}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 p-4 pt-0 sm:space-y-4 sm:px-6">
        {count === 0 ? (
          <p className="text-muted-foreground text-xs sm:text-sm">{t('settings.cleanup.ownerless.none')}</p>
        ) : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-2 text-sm font-medium">
              <span>{t('settings.cleanup.ownerless.count', { count })}</span>
              <Button variant="outline" size="sm" asChild>
                <a href="#/users?no_admin=true">{t('settings.cleanup.ownerless.show')}</a>
              </Button>
            </div>
            <MoveOrDeleteUsers state={usersDecision} usersCount={count} moveDescription={t('settings.cleanup.ownerless.moveDescription')} />
            <AlertDialog>
              <AlertDialogTrigger asChild>
                <Button variant={isMove ? 'default' : 'destructive'} disabled={!isComplete || isPending} className="w-full sm:w-auto">
                  {isPending && <Loader2 className="h-4 w-4 animate-spin" />}
                  {t(isMove ? 'settings.cleanup.ownerless.moveButton' : 'settings.cleanup.ownerless.deleteButton')}
                </Button>
              </AlertDialogTrigger>
              <AlertDialogContent dir={dir}>
                <AlertDialogHeader>
                  <AlertDialogTitle>{t(isMove ? 'settings.cleanup.ownerless.moveButton' : 'settings.cleanup.ownerless.deleteButton')}</AlertDialogTitle>
                  <AlertDialogDescription>
                    {isMove
                      ? t(decision.disableUsers ? 'settings.cleanup.ownerless.confirmMoveDisable' : 'settings.cleanup.ownerless.confirmMove', { count, admin: decision.target?.username })
                      : t('settings.cleanup.ownerless.confirmDelete', { count })}
                  </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>{t('cancel')}</AlertDialogCancel>
                  <AlertDialogAction variant={isMove ? 'default' : 'destructive'} onClick={handleConfirm}>
                    {t(isMove ? 'settings.cleanup.ownerless.moveButton' : 'settings.cleanup.ownerless.deleteButton')}
                  </AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
          </>
        )}
      </CardContent>
    </Card>
  )
}
