import { Dialog, DialogContent, DialogFooter, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { LoaderButton } from '@/components/ui/loader-button'
import { useTranslation } from 'react-i18next'
import { UseFormReturn } from 'react-hook-form'
import { getGetHostsQueryKey, getHosts, useCreateGroup, useModifyGroup, useGetInbounds } from '@/service/api'
import { toast } from 'sonner'
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem } from '@/components/ui/command'
import { Badge } from '@/components/ui/badge'
import { Skeleton } from '@/components/ui/skeleton'
import { Pencil, Plus, X, Group } from 'lucide-react'
import { cn } from '@/lib/utils'
import { queryClient } from '@/utils/query-client'
import useDynamicErrorHandler from '@/hooks/use-dynamic-errors.ts'
import type { GroupFormValues } from '@/features/groups/forms/group-form'
import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import GroupHostsField from '@/features/groups/components/group-hosts-field'
import { useAdmin } from '@/hooks/use-admin'
import { hasPermission } from '@/utils/rbac'

interface GroupModalProps {
  isDialogOpen: boolean
  onOpenChange: (open: boolean) => void
  form: UseFormReturn<GroupFormValues>
  editingGroup: boolean
  editingGroupId?: number
}

export default function GroupModal({ isDialogOpen, onOpenChange, form, editingGroup, editingGroupId }: GroupModalProps) {
  const { t } = useTranslation()
  const handleError = useDynamicErrorHandler()
  const addGroupMutation = useCreateGroup()
  const modifyGroupMutation = useModifyGroup()
  const { admin } = useAdmin()
  const canReadHosts = hasPermission(admin, 'hosts', 'read')
  const { data: inbounds, isLoading: isLoadingInbounds } = useGetInbounds({
    query: {
      enabled: isDialogOpen,
    },
  })
  const { data: hosts, isLoading: isLoadingHosts } = useQuery({
    queryKey: getGetHostsQueryKey(),
    queryFn: () => getHosts(),
    enabled: isDialogOpen && canReadHosts,
  })
  const wholeInbounds = form.watch('inbound_tags') || []
  // Groups are built from hosts. Whole inbounds stay available (and visible for groups that already use them).
  const [showInbounds, setShowInbounds] = useState(false)

  useEffect(() => {
    if (isDialogOpen) setShowInbounds((form.getValues('inbound_tags') || []).length > 0)
  }, [form, isDialogOpen])

  useEffect(() => {
    if (!isDialogOpen || isLoadingHosts || !hosts) return

    const currentIds = form.getValues('host_ids') || []
    const availableIds = new Set(hosts.map(host => host.id))
    const validIds = currentIds.filter(id => availableIds.has(id))

    if (validIds.length === currentIds.length) return

    form.setValue('host_ids', validIds, {
      shouldDirty: false,
      shouldValidate: true,
    })
  }, [form, hosts, isDialogOpen, isLoadingHosts])

  useEffect(() => {
    if (!isDialogOpen || isLoadingInbounds || !inbounds) return

    const currentTags = form.getValues('inbound_tags') || []
    const availableInbounds = new Set(inbounds)
    const validTags = currentTags.filter(tag => availableInbounds.has(tag))

    if (validTags.length === currentTags.length) return

    form.setValue('inbound_tags', validTags, {
      shouldDirty: false,
      shouldValidate: true,
    })
  }, [form, inbounds, isDialogOpen, isLoadingInbounds])

  const onSubmit = async (values: GroupFormValues) => {
    try {
      if (editingGroup && editingGroupId) {
        await modifyGroupMutation.mutateAsync({
          groupId: editingGroupId,
          data: values,
        })
        toast.success(
          t('group.editSuccess', {
            name: values.name,
          }),
        )
      } else {
        await addGroupMutation.mutateAsync({
          data: values,
        })
        toast.success(
          t('group.createSuccess', {
            name: values.name,
          }),
        )
      }
      // Invalidate groups queries after successful action
      queryClient.invalidateQueries({ queryKey: ['/api/groups'] })
      onOpenChange(false)
      form.reset()
    } catch (error: any) {
      const fields = ['name', 'host_ids', 'inbound_tags']
      handleError({ error, fields, form, contextKey: 'groups' })
    }
  }

  return (
    <Dialog open={isDialogOpen} onOpenChange={onOpenChange}>
      <DialogContent onOpenAutoFocus={e => e.preventDefault()}>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {editingGroup ? <Pencil className="h-5 w-5" /> : <Group className="h-5 w-5" />}
            <span>{editingGroup ? t('editGroup', { defaultValue: 'Edit Group' }) : t('createGroup')}</span>
          </DialogTitle>
          <DialogDescription className="sr-only">Modify the group settings below</DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-4">
            <div className="-mr-4 max-h-[75dvh] space-y-4 overflow-y-auto px-2 pr-4 sm:max-h-[70dvh]">
              <FormField
                control={form.control}
                name="name"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('name')}</FormLabel>
                    <FormControl>
                      <Input isError={!!form.formState.errors.name} {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="host_ids"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('hosts')}</FormLabel>
                    <FormDescription>
                      {canReadHosts
                        ? t('group.hostsHint', { defaultValue: 'Users of this group get the connection links of the selected hosts.' })
                        : t('group.noHostsPermission', { defaultValue: 'You do not have permission to view hosts.' })}
                    </FormDescription>
                    {canReadHosts && <GroupHostsField value={field.value || []} onChange={field.onChange} hosts={hosts} isLoading={isLoadingHosts} wholeInbounds={wholeInbounds} />}
                    <FormMessage />
                  </FormItem>
                )}
              />
              {showInbounds || !canReadHosts ? (
                <FormField
                  control={form.control}
                  name="inbound_tags"
                  render={({ field }) => {
                    const currentTags = field.value || []
                    const allSelected = inbounds && inbounds.length > 0 && inbounds.every(inbound => currentTags.includes(inbound))
                    const handleSelectAll = () => {
                      if (allSelected) {
                        field.onChange([])
                      } else {
                        field.onChange(inbounds || [])
                      }
                    }
                    return (
                      <FormItem>
                        <FormLabel>{t('inboundTags')}</FormLabel>
                        <FormDescription>{t('group.wholeInboundsHint', { defaultValue: 'Every host of these inbounds, including hosts you add later.' })}</FormDescription>
                        <div className="space-y-2">
                          {inbounds && inbounds.length > 0 && (
                            <div className="mb-2 flex justify-end">
                              <Button type="button" variant="ghost" size="sm" onClick={handleSelectAll} className="h-7 text-xs" disabled={isLoadingInbounds}>
                                {allSelected ? t('deselectAll') : t('selectAll')}
                              </Button>
                            </div>
                          )}
                          <Command className="mb-3 rounded-md border">
                            <CommandInput placeholder={t('searchInbounds')} disabled={isLoadingInbounds} />
                            {!isLoadingInbounds && <CommandEmpty>{t('noInboundsFound')}</CommandEmpty>}
                            <CommandGroup dir="ltr" className="max-h-40 overflow-auto">
                              {isLoadingInbounds ? (
                                <div className="space-y-2 px-2 py-3">
                                  {Array.from({ length: 4 }).map((_, index) => (
                                    <div key={index} className="flex items-center gap-2">
                                      <Skeleton className="h-4 w-4 rounded-sm" />
                                      <Skeleton className="h-4 w-full max-w-[220px]" />
                                    </div>
                                  ))}
                                </div>
                              ) : (
                                inbounds?.map(inbound => (
                                  <CommandItem
                                    key={inbound}
                                    onSelect={() => {
                                      const newTags = currentTags.includes(inbound) ? currentTags.filter(tag => tag !== inbound) : [...currentTags, inbound]
                                      field.onChange(newTags)
                                    }}
                                  >
                                    <div className={cn('mr-2 h-4 w-4 rounded-sm border', currentTags.includes(inbound) ? 'border-primary bg-primary' : 'border-muted')} />
                                    {inbound}
                                  </CommandItem>
                                ))
                              )}
                            </CommandGroup>
                          </Command>
                          <div className="flex flex-wrap gap-2">
                            {currentTags.map(tag => (
                              <Badge key={tag} variant="secondary" className="flex items-center gap-1">
                                {tag}
                                <X
                                  className="h-3 w-3 cursor-pointer"
                                  onClick={() => {
                                    field.onChange(currentTags.filter(t => t !== tag))
                                  }}
                                />
                              </Badge>
                            ))}
                          </div>
                        </div>
                        <FormMessage />
                      </FormItem>
                    )
                  }}
                />
              ) : (
                <Button type="button" variant="ghost" size="sm" className="text-muted-foreground" onClick={() => setShowInbounds(true)}>
                  <Plus className="h-4 w-4" />
                  {t('group.addWholeInbounds', { defaultValue: 'Add whole inbounds' })}
                </Button>
              )}
            </div>
            <DialogFooter>
              <Button variant="outline" onClick={() => onOpenChange(false)}>
                {t('cancel')}
              </Button>
              <LoaderButton
                type="submit"
                isLoading={addGroupMutation.isPending || modifyGroupMutation.isPending}
                loadingText={editingGroup ? t('modifying') : t('creating')}
                className="bg-primary hover:bg-primary/90"
              >
                {editingGroup ? t('edit') : t('create')}
              </LoaderButton>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}
