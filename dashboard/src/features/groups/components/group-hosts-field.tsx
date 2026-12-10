import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from '@/components/ui/command'
import { Skeleton } from '@/components/ui/skeleton'
import { cn } from '@/lib/utils'
import type { BaseHost } from '@/service/api'
import { AlertTriangle, Plus, X } from 'lucide-react'
import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'

type HostOption = BaseHost & { id: number }

interface GroupHostsFieldProps {
  value: number[]
  onChange: (ids: number[]) => void
  hosts: BaseHost[] | undefined
  isLoading: boolean
  /** Inbounds the group grants as a whole: all their hosts are reached without being picked one by one. */
  wholeInbounds?: string[]
}

const downloadHostId = (host: BaseHost): number | null => host.transport_settings?.xhttp_settings?.download_settings ?? null

/**
 * Picks the hosts of a group. Hosts are listed under the inbound they belong to, and a whole inbound's hosts can be
 * selected at once. A host without an inbound is never served, so it is not offered.
 *
 * Members are provisioned on the inbound of every host they reach, so the picker also points out xHTTP download hosts
 * whose inbound the group does not reach: without it, clients would get the host without its download settings.
 */
export default function GroupHostsField({ value, onChange, hosts, isLoading, wholeInbounds = [] }: GroupHostsFieldProps) {
  const { t } = useTranslation()

  const hostById = useMemo(() => {
    const byId = new Map<number, HostOption>()
    for (const host of hosts ?? []) {
      if (host.id != null) byId.set(host.id, host as HostOption)
    }
    return byId
  }, [hosts])

  const hostsByInbound = useMemo(() => {
    const byInbound = new Map<string, HostOption[]>()
    for (const host of hostById.values()) {
      if (!host.inbound_tag) continue
      const list = byInbound.get(host.inbound_tag) ?? []
      list.push(host)
      byInbound.set(host.inbound_tag, list)
    }
    return [...byInbound.entries()].sort(([a], [b]) => a.localeCompare(b))
  }, [hostById])

  const selected = useMemo(() => new Set(value), [value])
  const whole = useMemo(() => new Set(wholeInbounds), [wholeInbounds])

  // Every inbound the group reaches: whole inbounds plus the inbounds of the picked hosts.
  const reachedInbounds = useMemo(() => {
    const reached = new Set(wholeInbounds)
    for (const id of value) {
      const tag = hostById.get(id)?.inbound_tag
      if (tag) reached.add(tag)
    }
    return reached
  }, [hostById, value, wholeInbounds])

  // Picked hosts whose xHTTP download host sits on an inbound the group does not reach.
  const unreachedDownloadHosts = useMemo(() => {
    const warnings: { host: HostOption; download: HostOption }[] = []
    for (const id of value) {
      const host = hostById.get(id)
      if (!host) continue
      const downloadId = downloadHostId(host)
      const download = downloadId != null ? hostById.get(downloadId) : undefined
      if (download?.inbound_tag && !reachedInbounds.has(download.inbound_tag)) warnings.push({ host, download })
    }
    return warnings
  }, [hostById, reachedInbounds, value])

  const toggleHost = (id: number) => onChange(selected.has(id) ? value.filter(current => current !== id) : [...value, id])

  const toggleInbound = (inboundHosts: HostOption[]) => {
    const ids = inboundHosts.map(host => host.id)
    const allSelected = ids.every(id => selected.has(id))
    onChange(allSelected ? value.filter(id => !ids.includes(id)) : [...value, ...ids.filter(id => !selected.has(id))])
  }

  const addHost = (id: number) => {
    if (!selected.has(id)) onChange([...value, id])
  }

  return (
    <div className="space-y-2">
      <Command className="rounded-md border">
        <CommandInput placeholder={t('group.searchHosts', { defaultValue: 'Search hosts...' })} disabled={isLoading} />
        <CommandList dir="ltr" className="max-h-56">
          {isLoading ? (
            <div className="space-y-2 px-2 py-3">
              {Array.from({ length: 4 }).map((_, index) => (
                <div key={index} className="flex items-center gap-2">
                  <Skeleton className="h-4 w-4 rounded-sm" />
                  <Skeleton className="h-4 w-full max-w-[220px]" />
                </div>
              ))}
            </div>
          ) : (
            <>
              <CommandEmpty>{t('group.noHostsFound', { defaultValue: 'No hosts found' })}</CommandEmpty>
              {hostsByInbound.map(([inbound, inboundHosts]) => {
                const selectedCount = inboundHosts.filter(host => selected.has(host.id)).length
                const allSelected = selectedCount === inboundHosts.length
                const isWhole = whole.has(inbound)
                return (
                  <CommandGroup
                    key={inbound}
                    heading={
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-2">
                          <span className="truncate font-mono">{inbound}</span>
                          {isWhole ? (
                            <Badge variant="outline" className="h-5 shrink-0 px-1.5 text-[10px] font-normal">
                              {t('group.wholeInbound', { defaultValue: 'Whole inbound' })}
                            </Badge>
                          ) : (
                            <span className="text-muted-foreground shrink-0 text-[10px] font-normal tabular-nums">
                              {selectedCount}/{inboundHosts.length}
                            </span>
                          )}
                        </div>
                        <Button type="button" variant="ghost" size="sm" className="h-6 px-2 text-xs" onMouseDown={event => event.preventDefault()} onClick={() => toggleInbound(inboundHosts)}>
                          {allSelected ? t('deselectAll') : t('selectAll')}
                        </Button>
                      </div>
                    }
                  >
                    {inboundHosts.map(host => {
                      const isSelected = selected.has(host.id)
                      const viaInbound = !isSelected && isWhole
                      return (
                        <CommandItem key={host.id} value={`${host.remark} ${(host.address ?? []).join(' ')} ${inbound} #${host.id}`} onSelect={() => toggleHost(host.id)}>
                          <div className={cn('mr-2 h-4 w-4 shrink-0 rounded-sm border', isSelected ? 'border-primary bg-primary' : viaInbound ? 'border-primary/40 bg-primary/30' : 'border-muted')} />
                          <span className="min-w-0 flex-1 truncate">{host.remark}</span>
                          <span className="text-muted-foreground ml-2 max-w-[40%] truncate text-xs">{(host.address ?? []).join(', ')}</span>
                          {viaInbound && (
                            <Badge variant="outline" className="text-muted-foreground ml-2 shrink-0 font-normal">
                              {t('group.viaInbound', { defaultValue: 'Via inbound' })}
                            </Badge>
                          )}
                          {host.is_disabled && (
                            <Badge variant="outline" className="ml-2 shrink-0">
                              {t('disabled', { defaultValue: 'Disabled' })}
                            </Badge>
                          )}
                        </CommandItem>
                      )
                    })}
                  </CommandGroup>
                )
              })}
            </>
          )}
        </CommandList>
      </Command>

      {unreachedDownloadHosts.length > 0 && (
        <div className="space-y-1.5 rounded-md border border-amber-500/40 bg-amber-500/10 p-2">
          {unreachedDownloadHosts.map(({ host, download }) => (
            <div key={`${host.id}-${download.id}`} className="flex items-start gap-2 text-xs">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
              <span className="min-w-0 flex-1">
                {t('group.downloadHostNotReached', {
                  defaultValue: '"{{host}}" uses "{{download}}" as its xHTTP download host, but its inbound {{inbound}} is not in this group.',
                  host: host.remark,
                  download: download.remark,
                  inbound: download.inbound_tag,
                })}
              </span>
              <Button type="button" variant="outline" size="sm" className="h-6 shrink-0 px-2 text-xs" onClick={() => addHost(download.id)}>
                <Plus className="h-3 w-3" />
                {t('group.addHost', { defaultValue: 'Add' })}
              </Button>
            </div>
          ))}
        </div>
      )}

      {value.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {value.map(id => {
            const host = hostById.get(id)
            const notServed = !!host && !host.inbound_tag
            return (
              <Badge
                key={id}
                variant={notServed ? 'outline' : 'secondary'}
                className={cn('flex items-center gap-1', notServed && 'text-muted-foreground border-dashed')}
                title={notServed ? t('group.hostWithoutInbound', { defaultValue: 'This host has no inbound, so it is not served.' }) : host?.inbound_tag || undefined}
              >
                {host?.remark ?? `#${id}`}
                <X className="h-3 w-3 cursor-pointer" onClick={() => onChange(value.filter(current => current !== id))} />
              </Badge>
            )
          })}
        </div>
      )}

      {(value.length > 0 || wholeInbounds.length > 0) && (
        <p className="text-muted-foreground text-xs">
          {t('group.reachSummary', {
            defaultValue: '{{hosts}} hosts picked · reaches {{inbounds}} inbounds',
            hosts: value.length,
            inbounds: reachedInbounds.size,
          })}
        </p>
      )}
    </div>
  )
}
