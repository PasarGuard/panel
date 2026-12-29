import { useCallback, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Plus } from 'lucide-react'
import { useForm } from 'react-hook-form'
import PageHeader from '@/components/layout/page-header'
import { Separator } from '@/components/ui/separator'
import { toast } from 'sonner'
import AdminsTable from '@/features/admins/components/admins-table'
import AdminModal from '@/features/admins/dialogs/admin-modal'
import type { AdminRemovalChoice } from '@/features/admins/dialogs/delete-admins-dialog'
import { adminFormDefaultValues, adminFormSchema, adminPermissionOverridesDefaultValues, type AdminFormValuesInput } from '@/features/admins/forms/admin-form'
import { useBulkDisableAdmins, useBulkEnableAdmins, useRemoveAdminById, useResetAdminUsageById } from '@/service/api'
import type { AdminDetails } from '@/service/api'
import AdminsStatistics from '@/features/admins/components/admin-statistics'
import { zodResolver } from '@hookform/resolvers/zod'
import useDynamicErrorHandler from '@/hooks/use-dynamic-errors'
import { patchAdminInAdminsCache, removeAdminFromAdminsCache, upsertAdminInAdminsCache } from '@/utils/adminsCache'
import { useQueryClient } from '@tanstack/react-query'
import { useGetRolesSimple } from '@/service/api'
import { useAdmin } from '@/hooks/use-admin'
import { getAssignableRoleIds, hasPermission } from '@/utils/rbac'
import { useCommandCreate } from '@/hooks/use-command-create'

export default function AdminsPage() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { admin: currentAdmin } = useAdmin()
  const canCreateAdmins = hasPermission(currentAdmin, 'admins', 'create')
  const canUpdateAdmins = hasPermission(currentAdmin, 'admins', 'update')
  const [editingAdmin, setEditingAdmin] = useState<Partial<AdminDetails> | null>(null)
  const [isDialogOpen, setIsDialogOpen] = useState(false)
  const [adminCounts, setAdminCounts] = useState<{ total: number; active: number; disabled: number; limited: number } | null>(null)
  const form = useForm<AdminFormValuesInput>({
    resolver: zodResolver(adminFormSchema),
    defaultValues: adminFormDefaultValues,
  })

  const removeAdminMutation = useRemoveAdminById()
  const enableAdminsMutation = useBulkEnableAdmins()
  const disableAdminsMutation = useBulkDisableAdmins()
  const rolesQuery = useGetRolesSimple({ query: { enabled: canUpdateAdmins } })
  const resetUsageMutation = useResetAdminUsageById()
  const handleError = useDynamicErrorHandler()

  const getAdminId = (admin: AdminDetails) => {
    if (admin.id == null) {
      toast.error(t('error', { defaultValue: 'Error' }), {
        description: t('admins.missingId', {
          name: admin.username,
          defaultValue: 'Admin "{name}" is missing an id in the current response.',
        }),
      })
      return null
    }

    return admin.id
  }

  const isAdminDisabled = (admin: AdminDetails) => (admin.status || (admin.is_disabled ? 'disabled' : 'active')) === 'disabled'

  const handleDelete = async (admin: AdminDetails, choice: AdminRemovalChoice) => {
    const adminId = getAdminId(admin)
    if (adminId == null) return

    try {
      await removeAdminMutation.mutateAsync({
        adminId,
        params: choice,
      })
      toast.success(t('success', { defaultValue: 'Success' }), {
        description: t('admins.deleteSuccess', {
          name: admin.username,
          defaultValue: 'Admin «{{name}}» has been deleted successfully',
        }),
      })
      removeAdminFromAdminsCache(queryClient, adminId)
      if (choice.users_action !== 'keep') {
        // Users moved, were disabled or were deleted: other admins' counters and the users list changed.
        queryClient.invalidateQueries({ queryKey: ['/api/admins'] })
        queryClient.invalidateQueries({ queryKey: ['/api/users'] })
      }
    } catch (error) {
      handleError({
        error,
        fields: [],
        form,
        contextKey: 'admins',
      })
    }
  }

  const handleToggleStatus = async (admin: AdminDetails) => {
    const adminId = getAdminId(admin)
    if (adminId == null) return

    try {
      const disabled = isAdminDisabled(admin)
      // Needs admins.set_status only, while editing the admin would also need admins.update.
      await (disabled ? enableAdminsMutation : disableAdminsMutation).mutateAsync({ data: { ids: [adminId] } })
      patchAdminInAdminsCache(queryClient, adminId, { status: disabled ? 'active' : 'disabled', is_disabled: !disabled })

      toast.success(t('success', { defaultValue: 'Success' }), {
        description: t(disabled ? 'admins.enableSuccess' : 'admins.disableSuccess', {
          name: admin.username,
          defaultValue: `Admin "{name}" has been ${disabled ? 'enabled' : 'disabled'} successfully`,
        }),
      })
    } catch (error: any) {
      const status = error?.status ?? error?.response?.status
      const backendDetail = error?.data?.detail ?? error?.response?._data?.detail ?? error?.response?.data?.detail
      const disabled = isAdminDisabled(admin)
      const defaultDescription = t(disabled ? 'admins.enableFailed' : 'admins.disableFailed', {
        name: admin.username,
        defaultValue: `Failed to ${disabled ? 'enable' : 'disable'} admin "{name}"`,
      })

      toast.error(t('error', { defaultValue: 'Error' }), {
        description: status === 403 && typeof backendDetail === 'string' && backendDetail.trim().length > 0 ? backendDetail : defaultDescription,
      })
    }
  }

  const getRoleIdForAdmin = (admin: AdminDetails) => {
    const roleName = admin.role?.name
    if (admin.role?.is_owner || roleName === 'owner') return 1
    if (admin.role?.id != null) return admin.role.id
    const roleId = rolesQuery.data?.roles.find(role => role.name === roleName)?.id
    if (roleId != null) return roleId
    if (roleName === 'administrator') return 2
    return 3
  }

  const handleEdit = (admin: AdminDetails) => {
    if (!canUpdateAdmins) return

    const roleId = getRoleIdForAdmin(admin)
    setEditingAdmin(admin)
    form.reset({
      username: admin.username,
      role_id: roleId,
      parent_id: admin.parent_id ?? null,
      status: (admin.status || (admin.is_disabled ? 'disabled' : 'active')) === 'disabled' ? 'disabled' : 'active',
      data_limit: admin.data_limit ?? null,
      is_disabled: admin.status === 'disabled' || admin.is_disabled || undefined,
      discord_webhook: admin.discord_webhook || '',
      sub_template: admin.sub_template || '',
      telegram_id: admin.telegram_id || undefined,
      support_url: admin.support_url || '',
      profile_title: admin.profile_title || '',
      sub_domain: admin.sub_domain || '',
      custom_variables: admin.custom_variables || [],
      note: admin.note || '',
      password: undefined,
      permission_overrides: {
        ...adminPermissionOverridesDefaultValues,
        ...(admin.permission_overrides
          ? (() => {
              const { expire_min, expire_max, on_hold_timeout_min, on_hold_timeout_max, ...rest } = admin.permission_overrides
              return {
                ...rest,
                expire_days_min: expire_min == null ? null : Math.round(expire_min / 86_400),
                expire_days_max: expire_max == null ? null : Math.round(expire_max / 86_400),
                on_hold_timeout_days_min: on_hold_timeout_min == null ? null : Math.round(on_hold_timeout_min / 86_400),
                on_hold_timeout_days_max: on_hold_timeout_max == null ? null : Math.round(on_hold_timeout_max / 86_400),
              }
            })()
          : {}),
      },
      notification_enable: admin.notification_enable || {
        create: false,
        modify: false,
        delete: false,
        status_change: false,
        reset_data_usage: false,
        data_reset_by_next: false,
        subscription_revoked: false,
        percentage_reached: false,
        days_left: false,
      },
    })
    setIsDialogOpen(true)
  }

  const resetUsage = async (admin: AdminDetails) => {
    const adminId = getAdminId(admin)
    if (adminId == null) return

    try {
      const updatedAdmin = await resetUsageMutation.mutateAsync({
        adminId,
      })
      upsertAdminInAdminsCache(queryClient, updatedAdmin, { allowInsert: true })

      toast.success(t('success', { defaultValue: 'Success' }), {
        description: t('admins.resetUsageSuccess', {
          name: admin.username,
          defaultValue: `Admin "{name}" user usage has been reset successfully`,
        }),
      })
    } catch (error) {
      toast.error(t('error', { defaultValue: 'Error' }), {
        description: t('admins.resetUsageFailed', {
          name: admin.username,
          defaultValue: `Failed to reset admin "{name}" user usage`,
        }),
      })
    }
  }

  const handleCreateAdmin = useCallback(() => {
    if (!canCreateAdmins) return
    setEditingAdmin(null)
    const assignableRoleIds = getAssignableRoleIds(currentAdmin)
    const defaultRoleId = adminFormDefaultValues.role_id
    form.reset({
      ...adminFormDefaultValues,
      role_id: !assignableRoleIds || assignableRoleIds.includes(defaultRoleId!) ? defaultRoleId : (assignableRoleIds[0] ?? defaultRoleId),
    })
    setIsDialogOpen(true)
  }, [canCreateAdmins, currentAdmin, form])

  useCommandCreate('admin', handleCreateAdmin)

  return (
    <div className="flex w-full flex-col items-start gap-2">
      <div className="w-full transform-gpu">
        <PageHeader
          title="admins.title"
          description="admins.description"
          buttonIcon={Plus}
          buttonText={canCreateAdmins ? 'admins.createAdmin' : undefined}
          onButtonClick={canCreateAdmins ? handleCreateAdmin : undefined}
        />
        <Separator />
      </div>

      <div className="w-full px-4 pt-2">
        <div className="transform-gpu">
          <AdminsStatistics counts={adminCounts} />
        </div>

        <div className="transform-gpu">
          <AdminsTable onEdit={handleEdit} onDelete={handleDelete} onToggleStatus={handleToggleStatus} onResetUsage={resetUsage} onTotalAdminsChange={setAdminCounts} />
        </div>

        {(canCreateAdmins || canUpdateAdmins) && (
          <AdminModal
            isDialogOpen={isDialogOpen}
            onOpenChange={open => {
              if (open && editingAdmin && !canUpdateAdmins) return
              if (open && !editingAdmin && !canCreateAdmins) return
              if (!open) {
                setEditingAdmin(null)
                form.reset(adminFormDefaultValues)
              }
              setIsDialogOpen(open)
            }}
            form={form}
            editingAdmin={!!editingAdmin}
            editingAdminId={editingAdmin?.id}
          />
        )}
      </div>
    </div>
  )
}
