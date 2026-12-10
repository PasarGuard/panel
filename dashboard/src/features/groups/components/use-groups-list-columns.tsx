import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { ListColumn } from '@/components/common/list-generator'
import { GroupResponse } from '@/service/api'
import { cn } from '@/lib/utils'
import GroupActionsMenu from '@/features/groups/components/group-actions-menu'

interface UseGroupsListColumnsProps {
  onEdit: (group: GroupResponse) => void
  onToggleStatus: (group: GroupResponse) => Promise<void>
  canUpdate?: boolean
  canDelete?: boolean
}

export const useGroupsListColumns = ({ onEdit, onToggleStatus, canUpdate = true, canDelete = true }: UseGroupsListColumnsProps) => {
  const { t } = useTranslation()

  return useMemo<ListColumn<GroupResponse>[]>(
    () => [
      {
        id: 'name',
        header: t('name'),
        width: '3fr',
        cell: group => (
          <div className="flex min-w-0 items-center gap-2">
            <span className={cn('h-2 w-2 shrink-0 rounded-full', group.is_disabled ? 'bg-red-500' : 'bg-green-500')} />
            <span className="truncate font-medium">{group.name}</span>
          </div>
        ),
      },
      {
        id: 'hosts',
        header: t('hosts'),
        width: '1fr',
        cell: group => <span className="text-muted-foreground truncate text-xs">{group.host_ids?.length || 0}</span>,
        hideOnMobile: true,
      },
      {
        id: 'inbounds',
        header: t('inbounds', { defaultValue: t('inbound') }),
        width: '1fr',
        cell: group => <span className="text-muted-foreground truncate text-xs">{group.inbound_tags?.length || 0}</span>,
        hideOnMobile: true,
      },
      {
        id: 'users',
        header: t('admins.total.users'),
        width: '1fr',
        cell: group => <span className="text-muted-foreground truncate text-xs">{group.total_users || 0}</span>,
        hideOnMobile: true,
      },
      ...(canUpdate || canDelete
        ? [
            {
              id: 'actions',
              header: '',
              width: '64px',
              align: 'end' as const,
              hideOnMobile: true,
              cell: (group: GroupResponse) => <GroupActionsMenu group={group} onEdit={onEdit} onToggleStatus={onToggleStatus} canUpdate={canUpdate} canDelete={canDelete} />,
            },
          ]
        : []),
    ],
    [t, onEdit, onToggleStatus, canUpdate, canDelete],
  )
}
