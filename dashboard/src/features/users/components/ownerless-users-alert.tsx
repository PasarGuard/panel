import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { useOwnerlessUsersCount } from '@/features/cleanup/hooks/use-ownerless-users-count'
import { useAdmin } from '@/hooks/use-admin'
import useDirDetection from '@/hooks/use-dir-detection'
import { hasPermission } from '@/utils/rbac'
import { TriangleAlert } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router'

/** Points out users that have no admin, so that no admin's limits apply to them. */
export function OwnerlessUsersAlert() {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const { admin } = useAdmin()
  const count = useOwnerlessUsersCount()
  // The cleanup page is part of the settings
  const canOpenCleanup = hasPermission(admin, 'settings', 'read') && hasPermission(admin, 'settings', 'update')

  if (!count) return null

  return (
    <Alert dir={dir} className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-2 border-amber-500/50 bg-amber-500/10 p-3 [&>svg]:static [&>svg]:translate-y-0 [&>svg~*]:pl-0">
      <TriangleAlert className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
      <AlertDescription className="min-w-0 flex-1 basis-60 text-xs sm:text-sm">{t('usersTable.ownerless.message', { count })}</AlertDescription>
      <div className="flex flex-wrap gap-2">
        {/* A plain hash link: the users table follows hash changes */}
        <Button variant="outline" size="sm" asChild>
          <a href="#/users?no_admin=true">{t('usersTable.ownerless.show')}</a>
        </Button>
        {canOpenCleanup && (
          <Button size="sm" asChild>
            <Link to="/settings/cleanup?section=ownerless-users">{t('usersTable.ownerless.manage')}</Link>
          </Button>
        )}
      </div>
    </Alert>
  )
}
