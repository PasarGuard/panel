import { AlertDialog, AlertDialogAction, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { StringTagPicker } from '@/components/common/string-tag-picker'
import { Button } from '@/components/ui/button'
import { Form, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { XrayParityFormControl, isBooleanParityField, type XrayProfileTagOptions } from '@/features/core-editor/components/shared/xray-parity-form-control'
import { CoreEditorDataTable } from '@/features/core-editor/components/shared/core-editor-data-table'
import { XrayBurstObservatoryFields } from '@/features/core-editor/components/xray/xray-burst-observatory-fields'
import { CoreEditorFormDialog } from '@/features/core-editor/components/shared/core-editor-form-dialog'
import { useSectionHeaderAddPulseEffect, type SectionHeaderAddPulse } from '@/features/core-editor/hooks/use-section-header-add-pulse'
import { useXrayPersistModifyGuard } from '@/features/core-editor/hooks/use-xray-persist-modify-guard'
import { inferParityFieldMode, parseRoutingRuleFieldValue, routingBalancerFieldToString } from '@/features/core-editor/kit/xray-parity-value'
import { useCoreEditorStore } from '@/features/core-editor/state/core-editor-store'
import { validateBalancerForCommit } from '@/features/core-editor/kit/balancer-dialog-schema'
import { profileDuplicateTagMessage, profileTagHasDuplicateUsage } from '@/features/core-editor/kit/profile-tag-uniqueness'
import { collectOutboundSelectors, uniqueNonEmptyTags } from '@/features/core-editor/kit/xray-burst-observatory'
import { patchJsonObject, readTopLevelObject, setTopLevelObject } from '@/features/core-editor/kit/xray-config-sections'
import { remapIndexAfterArrayMove } from '@/features/core-editor/kit/remap-index-after-move'
import { createDefaultRoutingBalancer, getGeneratedRoutingBalancerFields } from '@pasarguard/xray-config-kit'
import type { JsonObject, JsonValue, Profile, Routing, RoutingBalancer } from '@pasarguard/xray-config-kit'
import useDirDetection from '@/hooks/use-dir-detection'
import type { ColumnDef } from '@tanstack/react-table'
import { arrayMove } from '@dnd-kit/sortable'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useForm } from 'react-hook-form'
import { useTranslation } from 'react-i18next'
import { cn } from '@/lib/utils'
import { Eye, Pencil, Plus } from 'lucide-react'

function defaultRouting(): Routing {
  return { domainStrategy: 'AsIs', rules: [] }
}

function replaceBalancer(profile: Profile, index: number, b: RoutingBalancer): Profile {
  const routing = profile.routing ?? defaultRouting()
  const list = [...(routing.balancers ?? [])]
  list[index] = b
  return { ...profile, routing: { ...routing, balancers: list } }
}

function removeBalancer(profile: Profile, index: number): Profile {
  const routing = profile.routing ?? defaultRouting()
  const list = [...(routing.balancers ?? [])]
  list.splice(index, 1)
  return { ...profile, routing: { ...routing, balancers: list.length ? list : undefined } }
}

function balancerSelectorSummary(b: RoutingBalancer): string {
  const s = b.selector ?? []
  if (s.length === 0) return ''
  if (s.length <= 2) return s.join(', ')
  return `${s.slice(0, 2).join(', ')} (+${s.length - 2})`
}

function balancerSearchHaystack(b: RoutingBalancer): string {
  const parts: string[] = [b.tag, b.fallbackTag ?? '', b.strategy?.type ?? '', ...(b.selector ?? [])]
  const st = b.strategy
  if (st?.settings !== undefined && st.settings !== null) {
    try {
      parts.push(JSON.stringify(st.settings))
    } catch {
      parts.push(String(st.settings))
    }
  }
  try {
    parts.push(JSON.stringify(b))
  } catch {
    parts.push(String(b))
  }
  return parts.join(' ')
}

/** Xray balancer.strategy.type values (see `conf/router` balancing strategy). */
const BALANCING_STRATEGY_TYPES = ['random', 'roundRobin', 'leastPing', 'leastLoad'] as const

function mergeBalancerPatch(balancer: RoutingBalancer, patch: Partial<RoutingBalancer>): RoutingBalancer {
  const next = { ...(balancer as unknown as Record<string, unknown>) }
  for (const [key, value] of Object.entries(patch as Record<string, unknown>)) {
    if (value === undefined) delete next[key]
    else next[key] = value
  }
  return next as unknown as RoutingBalancer
}

function cloneBalancer(balancer: RoutingBalancer): RoutingBalancer {
  return JSON.parse(JSON.stringify(balancer)) as RoutingBalancer
}

function cloneJsonObject(value: JsonObject | undefined): JsonObject | undefined {
  return value === undefined ? undefined : (JSON.parse(JSON.stringify(value)) as JsonObject)
}

function readStringProperty(obj: JsonObject | undefined, key: string, fallbackKey?: string): string {
  const value = obj?.[key]
  if (typeof value === 'string') return value
  const fallback = fallbackKey ? obj?.[fallbackKey] : undefined
  return typeof fallback === 'string' ? fallback : ''
}

function readBooleanProperty(obj: JsonObject | undefined, key: string): boolean {
  return obj?.[key] === true
}

function readStringArrayProperty(obj: JsonObject | undefined, key: string): string[] {
  const value = obj?.[key]
  if (!Array.isArray(value)) return []
  return value.map(item => String(item).trim()).filter(Boolean)
}

function defaultObservatory(subjectSelector: string[] = []): JsonObject {
  return {
    subjectSelector,
    probeURL: 'https://www.google.com/generate_204',
    probeInterval: '10m',
    enableConcurrency: true,
  }
}

function defaultBurstObservatory(subjectSelector: string[] = []): JsonObject {
  return {
    subjectSelector,
    pingConfig: {
      destination: 'https://www.google.com/generate_204',
      connectivity: 'https://www.google.com/generate_204',
      interval: '1m',
      sampling: 10,
      timeout: '5s',
      httpMethod: 'HEAD',
    },
  }
}

function balancerRequiresObservation(balancer: RoutingBalancer | undefined): boolean {
  const strategy = balancer?.strategy?.type
  return strategy === 'leastPing' || strategy === 'leastLoad'
}

function profileHasLeastPingBalancer(profile: Profile): boolean {
  return (profile.routing?.balancers ?? []).some(balancer => balancer.strategy?.type === 'leastPing')
}

function profileHasObservation(profile: Profile): boolean {
  return readTopLevelObject(profile, 'observatory') !== undefined || readTopLevelObject(profile, 'burstObservatory') !== undefined
}

function ensureObservationForProfile(profile: Profile, selector: string[]): Profile {
  if (profileHasObservation(profile)) return profile
  // Observatory needs a `leastPing` balancer somewhere in the profile to be useful;
  // otherwise default to `burstObservatory`, which works for any strategy that benefits from probes.
  const key: 'observatory' | 'burstObservatory' = profileHasLeastPingBalancer(profile) ? 'observatory' : 'burstObservatory'
  const value = key === 'observatory' ? defaultObservatory(selector) : defaultBurstObservatory(selector)
  return setTopLevelObject(profile, key, value)
}

type DialogMode = 'add' | 'edit'
type ObservationTab = 'observatory' | 'burstObservatory'
type ObservationDraft = {
  observatory?: JsonObject
  burstObservatory?: JsonObject
}

interface XrayBalancersSectionProps {
  headerAddPulse?: SectionHeaderAddPulse
  headerAddEpoch?: number
}

export function XrayBalancersSection({ headerAddPulse, headerAddEpoch }: XrayBalancersSectionProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const profile = useCoreEditorStore(s => s.xrayProfile)
  const updateXrayProfile = useCoreEditorStore(s => s.updateXrayProfile)
  const { assertNoPersistBlockingErrors } = useXrayPersistModifyGuard()
  const profileTagOptions = useMemo<XrayProfileTagOptions>(
    () => ({
      outboundTags: uniqueNonEmptyTags(profile?.outbounds?.map(o => o.tag)),
      inboundTags: uniqueNonEmptyTags(profile?.inbounds?.map(i => i.tag)),
      balancerTags: uniqueNonEmptyTags(profile?.routing?.balancers?.map(b => b.tag)),
    }),
    [profile],
  )
  const [selected, setSelected] = useState(0)
  const [detailOpen, setDetailOpen] = useState(false)
  const [dialogMode, setDialogMode] = useState<DialogMode>('edit')
  const [draftBalancer, setDraftBalancer] = useState<RoutingBalancer | null>(null)
  const [editOriginalBalancer, setEditOriginalBalancer] = useState<RoutingBalancer | null>(null)
  const [blockAddWhileDraftOpen, setBlockAddWhileDraftOpen] = useState(false)
  const [selectorCommitError, setSelectorCommitError] = useState<string | null>(null)
  const [observationTab, setObservationTab] = useState<ObservationTab>('observatory')
  const [observationDialogOpen, setObservationDialogOpen] = useState(false)
  const [observationDraft, setObservationDraft] = useState<ObservationDraft | null>(null)
  const balancers = profile?.routing?.balancers ?? []

  const b = useMemo(() => {
    if (draftBalancer) return draftBalancer
    return balancers[selected]
  }, [draftBalancer, balancers, selected])

  const balancerParityFields = useMemo(() => getGeneratedRoutingBalancerFields(), [])
  const strategyTypeLabel = useMemo(() => {
    return t('coreEditor.balancer.strategy', { defaultValue: 'Strategy' })
  }, [t])
  const selectorFieldLabel = useMemo(() => {
    return t('coreEditor.balancer.selector', { defaultValue: 'Selector (outbounds)' })
  }, [t])
  const fallbackFieldLabel = useMemo(() => {
    return t('coreEditor.balancer.fallback', { defaultValue: 'Fallback' })
  }, [t])
  /** Tag + strategy object only — selector / fallback use {@link StringTagPicker}. */
  const dialogScalarBalancerFields = useMemo(() => {
    return balancerParityFields
      .filter(f => f.json !== 'strategy' && f.json !== 'selector' && f.json !== 'fallbackTag')
      .sort((a, b) => {
        const isBoolA = isBooleanParityField(a)
        const isBoolB = isBooleanParityField(b)
        if (isBoolA && !isBoolB) return 1
        if (!isBoolA && isBoolB) return -1
        return 0
      })
  }, [balancerParityFields])

  const form = useForm<Record<string, string>>({})

  const isBalancerTagDuplicate = useCallback(
    (candidateRaw: string): boolean => {
      if (!profile) return false
      return profileTagHasDuplicateUsage(profile, candidateRaw, dialogMode === 'edit' ? { owner: 'balancer', index: selected } : undefined)
    },
    [profile, dialogMode, selected],
  )

  const setDuplicateBalancerTagError = useCallback(
    (tagValue: string) => {
      form.setError('tag', {
        type: 'validate',
        message: profileDuplicateTagMessage(t, tagValue),
      })
    },
    [form, t],
  )

  const profileRef = useRef(profile)
  profileRef.current = profile
  const initialDraftRef = useRef<RoutingBalancer | null>(null)

  useEffect(() => {
    if (!detailOpen) return
    const p = profileRef.current
    if (!p) return
    const row = draftBalancer ?? p.routing?.balancers?.[selected]
    if (!row) return
    const next: Record<string, string> = {}
    for (const f of dialogScalarBalancerFields) {
      next[f.json] = routingBalancerFieldToString(row, f.json, f)
    }
    form.reset(next)
    setSelectorCommitError(null)
  }, [detailOpen, selected, dialogMode, draftBalancer, form, dialogScalarBalancerFields])

  const beginAddBalancer = useCallback(() => {
    if (!profile) return
    if (detailOpen && dialogMode === 'add' && draftBalancer !== null) {
      setBlockAddWhileDraftOpen(true)
      return
    }
    const next = createDefaultRoutingBalancer({
      tag: `balancer-${(profile.routing?.balancers ?? []).length + 1}`,
    })
    const created = { ...next, selector: [] }
    initialDraftRef.current = created
    setDraftBalancer(created)
    setDialogMode('add')
    setDetailOpen(true)
  }, [profile, detailOpen, dialogMode, draftBalancer])

  useSectionHeaderAddPulseEffect(headerAddPulse, headerAddEpoch, 'balancers', beginAddBalancer)

  const columns = useMemo<ColumnDef<RoutingBalancer, unknown>[]>(
    () => [
      {
        id: 'index',
        header: '#',
        cell: ({ row }) => row.index + 1,
      },
      {
        accessorKey: 'tag',
        header: () => t('coreEditor.col.tag', { defaultValue: 'Tag' }),
        cell: ({ row }) => <span className="text-xs">{row.original.tag}</span>,
      },
      {
        id: 'selector',
        header: () => t('coreEditor.balancer.selector', { defaultValue: 'Selector (outbounds)' }),
        cell: ({ row }) => {
          const full = (row.original.selector ?? []).join(', ')
          const summary = balancerSelectorSummary(row.original)
          return (
            <span className="line-clamp-2 max-w-72 min-w-0 text-xs" title={full || undefined}>
              {summary || '—'}
            </span>
          )
        },
      },
      {
        id: 'fallback',
        header: () => t('coreEditor.balancer.fallback', { defaultValue: 'Fallback' }),
        cell: ({ row }) => {
          const fb = row.original.fallbackTag
          return <span className="text-xs">{fb != null && String(fb) !== '' ? String(fb) : '—'}</span>
        },
      },
      {
        id: 'strategy',
        header: () => t('coreEditor.balancer.strategy', { defaultValue: 'Strategy' }),
        cell: ({ row }) => <span className="text-xs">{row.original.strategy?.type ?? '—'}</span>,
      },
    ],
    [t],
  )

  useEffect(() => {
    if (!profile || balancers.length === 0 || profileHasObservation(profile)) return
    updateXrayProfile(p => {
      if ((p.routing?.balancers ?? []).length === 0 || profileHasObservation(p)) return p
      return ensureObservationForProfile(p, collectOutboundSelectors(p))
    })
  }, [profile, balancers.length, updateXrayProfile])

  if (!profile) return null

  const finalizeDetailClose = () => {
    setDetailOpen(false)
    setDialogMode('edit')
    setDraftBalancer(null)
    setEditOriginalBalancer(null)
  }

  const handleDetailOpenChange = (open: boolean) => {
    if (open) {
      setDetailOpen(true)
      return
    }
    finalizeDetailClose()
  }

  const commitAddBalancer = () => {
    if (!draftBalancer) return
    const rowForValidate: RoutingBalancer = {
      ...draftBalancer,
      tag: String(form.getValues('tag') ?? draftBalancer.tag ?? ''),
    }
    const parsed = validateBalancerForCommit(t, rowForValidate)
    if (!parsed.success) {
      const fe = parsed.error.flatten().fieldErrors
      if (fe.tag?.[0]) form.setError('tag', { type: 'validate', message: fe.tag[0] })
      setSelectorCommitError(fe.selector?.[0] ?? null)
      return
    }
    form.clearErrors()
    setSelectorCommitError(null)
    if (profile && isBalancerTagDuplicate(parsed.data.tag)) {
      setDuplicateBalancerTagError(parsed.data.tag)
      return
    }
    if (!assertNoPersistBlockingErrors()) return
    const { tag, selector } = parsed.data
    updateXrayProfile(p => {
      const routing = p.routing ?? defaultRouting()
      const nextRow: RoutingBalancer = { ...draftBalancer, tag, selector }
      const nextProfile = { ...p, routing: { ...routing, balancers: [...(routing.balancers ?? []), nextRow] } }
      // Every balancer benefits from observation data; enable a default source if none exists yet.
      return ensureObservationForProfile(nextProfile, collectOutboundSelectors(nextProfile))
    })
    setSelected(balancers.length)
    finalizeDetailClose()
  }

  const commitEditBalancer = () => {
    if (dialogMode !== 'edit' || !b) return
    const rowForValidate: RoutingBalancer = {
      ...b,
      tag: String(form.getValues('tag') ?? b.tag ?? ''),
    }
    const parsed = validateBalancerForCommit(t, rowForValidate)
    if (!parsed.success) {
      const fe = parsed.error.flatten().fieldErrors
      if (fe.tag?.[0]) form.setError('tag', { type: 'validate', message: fe.tag[0] })
      setSelectorCommitError(fe.selector?.[0] ?? null)
      return
    }
    form.clearErrors()
    setSelectorCommitError(null)
    if (profile && isBalancerTagDuplicate(parsed.data.tag)) {
      setDuplicateBalancerTagError(parsed.data.tag)
      return
    }
    const committed: RoutingBalancer = { ...b, tag: parsed.data.tag, selector: parsed.data.selector }
    updateXrayProfile(p => {
      const next = replaceBalancer(p, selected, committed)
      if (balancerRequiresObservation(committed)) {
        return ensureObservationForProfile(next, collectOutboundSelectors(next))
      }
      return next
    })
    finalizeDetailClose()
  }

  const patchBalancer = (patch: Partial<RoutingBalancer>) => {
    if (!b) return
    if (patch.selector !== undefined) {
      const sel = (patch.selector ?? []).map(s => String(s).trim()).filter(s => s.length > 0)
      if (sel.length > 0) setSelectorCommitError(null)
    }
    if (draftBalancer !== null) {
      setDraftBalancer(mergeBalancerPatch(draftBalancer, patch))
      return
    }
    updateXrayProfile(p => replaceBalancer(p, selected, mergeBalancerPatch(b, patch)))
  }

  const observatory = readTopLevelObject(profile, 'observatory')
  const burstObservatory = readTopLevelObject(profile, 'burstObservatory')
  const defaultSubjectSelector = collectOutboundSelectors(profile)
  const draftObservatory = observationDraft?.observatory
  const draftBurstObservatory = observationDraft?.burstObservatory

  const createObservationDraft = (): ObservationDraft => ({
    observatory: cloneJsonObject(observatory),
    burstObservatory: cloneJsonObject(burstObservatory),
  })

  const setObservationObject = (key: ObservationTab, value: JsonObject | undefined) => {
    setObservationDraft(current => ({ ...(current ?? createObservationDraft()), [key]: cloneJsonObject(value) }))
  }

  const patchObservatory = (patch: Record<string, JsonValue | undefined>) => {
    setObservationDraft(current => {
      const draft = current ?? createObservationDraft()
      const observatory = patchJsonObject(draft.observatory, patch)
      return { ...draft, observatory: Object.keys(observatory).length ? observatory : undefined }
    })
  }

  const observationEnabled = observatory !== undefined || burstObservatory !== undefined
  const draftObservationEnabled = draftObservatory !== undefined || draftBurstObservatory !== undefined
  const hasLeastPingBalancer = profileHasLeastPingBalancer(profile)
  const requiresObservationSource = balancers.length > 0
  const requiredObservationSourceReason = requiresObservationSource
    ? t('coreEditor.balancer.observationRequiredWithBalancers', {
        defaultValue: 'At least one observation source must stay enabled while this profile has balancers.',
      })
    : null
  const observatoryIsRequired = requiresObservationSource && draftObservatory !== undefined && draftBurstObservatory === undefined
  const burstObservatoryIsRequired = requiresObservationSource && draftBurstObservatory !== undefined && draftObservatory === undefined
  const observatoryDisabledReason =
    !hasLeastPingBalancer && draftObservatory === undefined
      ? t('coreEditor.balancer.observatoryRequiresLeastPing', {
          defaultValue: 'Observatory needs at least one balancer with the leastPing strategy. Use Burst observatory until then.',
        })
      : null
  const observatorySwitchDisabledReason = observatoryDisabledReason ?? (observatoryIsRequired ? requiredObservationSourceReason : null)
  const burstObservatorySwitchDisabledReason = burstObservatoryIsRequired ? requiredObservationSourceReason : null
  const activeObservationTab: ObservationTab =
    observationTab === 'observatory' && draftObservatory === undefined && draftBurstObservatory !== undefined
      ? 'burstObservatory'
      : observationTab === 'burstObservatory' && draftBurstObservatory === undefined && draftObservatory !== undefined
        ? 'observatory'
        : observationTab

  const openObservationDialog = () => {
    setObservationDraft(createObservationDraft())
    setObservationDialogOpen(true)
  }

  const handleObservationDialogOpenChange = (nextOpen: boolean) => {
    if (nextOpen) {
      openObservationDialog()
      return
    }
    setObservationDialogOpen(false)
    setObservationDraft(null)
  }

  const commitObservationDraft = () => {
    if (!observationDraft) return
    updateXrayProfile(p => {
      const withObservatory = setTopLevelObject(p, 'observatory', observationDraft.observatory)
      return setTopLevelObject(withObservatory, 'burstObservatory', observationDraft.burstObservatory)
    })
    setObservationDialogOpen(false)
    setObservationDraft(null)
  }

  const observationToolbarAction = (
    <Button
      type="button"
      variant="outline"
      size="icon-md"
      className="relative h-9 w-9 rounded-lg shadow-sm"
      aria-label={t('coreEditor.balancer.observationSources', { defaultValue: 'Observation sources' })}
      title={t('coreEditor.balancer.observationSources', { defaultValue: 'Observation sources' })}
      onClick={openObservationDialog}
    >
      <Eye className="h-4 w-4" />
      <span className={cn('ring-background absolute end-1.5 top-1.5 h-2 w-2 rounded-full ring-2', observationEnabled ? 'bg-green-500' : 'bg-muted-foreground/45')} aria-hidden />
    </Button>
  )

  return (
    <div className="space-y-6">
      <CoreEditorDataTable
        columns={columns}
        data={balancers}
        toolbarActions={observationToolbarAction}
        getSearchableText={balancerSearchHaystack}
        searchPlaceholder={t('coreEditor.balancer.searchPlaceholder', {
          defaultValue: 'Search by tag, selector outbounds, strategy…',
        })}
        bulkDeleteTitle={t('coreEditor.balancer.bulkDeleteTitle', {
          defaultValue: 'Remove selected balancers',
        })}
        emptyLabel={t('coreEditor.balancer.emptyBalancers', { defaultValue: 'No balancers' })}
        getRowId={(_, i) => String(i)}
        onRowClick={(_row, rowIndex) => {
          if (detailOpen && dialogMode === 'add' && draftBalancer !== null) {
            setBlockAddWhileDraftOpen(true)
            return
          }
          const cloned = cloneBalancer(balancers[rowIndex])
          setDraftBalancer(cloned)
          setDialogMode('edit')
          setEditOriginalBalancer(cloneBalancer(cloned))
          setSelected(rowIndex)
          setDetailOpen(true)
        }}
        onRemoveRow={i => {
          updateXrayProfile(p => removeBalancer(p, i))
          setSelected(0)
        }}
        onBulkRemove={indices => {
          const rm = new Set(indices)
          updateXrayProfile(p => {
            const routing = p.routing ?? defaultRouting()
            const prev = [...(routing.balancers ?? [])]
            const next = prev.filter((_, idx) => !rm.has(idx))
            return {
              ...p,
              routing: {
                ...routing,
                balancers: next.length ? next : undefined,
              },
            }
          })
          setSelected(0)
        }}
        enableReorder
        onReorder={(from, to) => {
          updateXrayProfile(p => {
            const routing = p.routing ?? defaultRouting()
            const list = [...(routing.balancers ?? [])]
            return {
              ...p,
              routing: {
                ...routing,
                balancers: arrayMove(list, from, to),
              },
            }
          })
          setSelected(sel => remapIndexAfterArrayMove(sel, from, to))
        }}
      />

      <CoreEditorFormDialog
        isDialogOpen={detailOpen}
        onOpenChange={handleDetailOpenChange}
        initialData={dialogMode === 'add' ? initialDraftRef.current : editOriginalBalancer}
        getCurrentData={() => draftBalancer ?? b}
        discardTitle={dialogMode === 'add' ? t('coreEditor.balancer.discardDraftTitle', { defaultValue: 'Discard new balancer?' }) : t('coreEditor.balancer.discardDraftTitle', { defaultValue: 'Discard changes?' })}
        discardDescription={dialogMode === 'add' ? t('coreEditor.balancer.discardDraftDescription', { defaultValue: 'This balancer is not in the list yet. Closing without adding will discard your changes.' }) : t('coreEditor.balancer.discardDraftDescription', { defaultValue: 'Your modifications to this balancer will be lost if you close now.' })}
        discardActionLabel={t('coreEditor.balancer.discardDraftAction', { defaultValue: 'Discard' })}
        leadingIcon={dialogMode === 'add' ? <Plus className="h-5 w-5 shrink-0" /> : <Pencil className="h-5 w-5 shrink-0" />}
        title={dialogMode === 'add' ? t('coreEditor.balancer.dialogTitleAdd', { defaultValue: 'Add balancer' }) : t('coreEditor.balancer.dialogTitleEdit', { defaultValue: 'Edit balancer' })}
        size="md"
        footerExtra={
          dialogMode === 'add' && draftBalancer ? (
            <Button type="button" className="sm:min-w-[88px]" onClick={commitAddBalancer}>
              {t('coreEditor.balancer.addToList', { defaultValue: 'Add to list' })}
            </Button>
          ) : dialogMode === 'edit' && b ? (
            <Button type="button" className="sm:min-w-[88px]" onClick={commitEditBalancer}>
              {t('modify')}
            </Button>
          ) : undefined
        }
      >
        {b && (
          <Form {...form}>
            <form className="flex flex-col gap-4 pb-6" onSubmit={e => e.preventDefault()}>
              <div className="grid gap-4 sm:grid-cols-2">
                {dialogScalarBalancerFields.map(def => {
                  const jsonKey = def.json
                  const fullRow = inferParityFieldMode(def) === 'json'
                  const tagFullWidth = jsonKey === 'tag'
                  return (
                    <FormField
                      key={jsonKey}
                      control={form.control}
                      name={jsonKey}
                      render={({ field }) => (
                        <FormItem className={cn('w-full min-w-0', (fullRow || tagFullWidth) && 'sm:col-span-2')}>
                          <FormLabel className="text-xs font-medium">{jsonKey === 'tag' ? t('coreEditor.balancer.tag', { defaultValue: 'Tag' }) : def.go || def.json}</FormLabel>
                          <XrayParityFormControl
                            field={def}
                            value={field.value ?? ''}
                            profileTagOptions={profileTagOptions}
                            onChange={v => {
                              field.onChange(v)
                              try {
                                const { value } = parseRoutingRuleFieldValue(jsonKey, def, v)
                                if (jsonKey === 'tag') {
                                  const nextTag = String(value ?? '')
                                  patchBalancer({ tag: nextTag })
                                  const snap = useCoreEditorStore.getState().xrayProfile
                                  if (snap && profileTagHasDuplicateUsage(snap, nextTag, dialogMode === 'edit' ? { owner: 'balancer', index: selected } : undefined)) {
                                    setDuplicateBalancerTagError(nextTag)
                                  } else {
                                    form.clearErrors('tag')
                                  }
                                }
                              } catch {
                                /* ignore */
                              }
                            }}
                          />
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  )
                })}

                <div className="flex min-w-0 flex-col gap-2.5 sm:col-span-2">
                  <Label className="text-xs font-medium">{selectorFieldLabel}</Label>
                  <StringTagPicker
                    mode="multi"
                    options={profileTagOptions.outboundTags}
                    valueMulti={b.selector ?? []}
                    onChangeMulti={next => patchBalancer({ selector: next })}
                    emptyHint={t('coreEditor.balancer.selectorEmpty', {
                      defaultValue: 'Add outbound tags to participate in this balancer.',
                    })}
                    placeholder={t('coreEditor.balancer.selectorPlaceholder', {
                      defaultValue: 'Select outbound tags…',
                    })}
                    clearAllLabel={t('coreEditor.balancer.clearSelectors', { defaultValue: 'Clear all' })}
                    addButtonLabel={t('coreEditor.balancer.addOutboundTag', { defaultValue: 'Add tag' })}
                  />
                  {selectorCommitError ? (
                    <p className="text-destructive text-sm font-medium" role="alert">
                      {selectorCommitError}
                    </p>
                  ) : null}
                </div>

                <div className="flex min-w-0 flex-col gap-2.5 sm:col-span-2">
                  <Label className="text-xs font-medium">{fallbackFieldLabel}</Label>
                  <StringTagPicker
                    mode="single"
                    options={profileTagOptions.outboundTags}
                    valueSingle={b.fallbackTag ?? ''}
                    onChangeSingle={next => patchBalancer({ fallbackTag: next.trim() || undefined })}
                    placeholder={t('coreEditor.balancer.fallbackPlaceholder', {
                      defaultValue: 'Choose fallback outbound…',
                    })}
                  />
                </div>

                <div className="flex min-w-0 flex-col gap-2.5 sm:col-span-2">
                  <Label className="text-xs font-medium">{strategyTypeLabel}</Label>
                  <Select
                    value={(() => {
                      const raw = b.strategy?.type?.trim() ?? ''
                      if (!raw) return '__none'
                      if (BALANCING_STRATEGY_TYPES.includes(raw as (typeof BALANCING_STRATEGY_TYPES)[number])) return raw
                      return raw
                    })()}
                    onValueChange={v => {
                      if (v === '__none') {
                        patchBalancer({ strategy: undefined })
                        return
                      }
                      patchBalancer({
                        strategy: {
                          type: v,
                          settings: b.strategy?.type === v ? b.strategy?.settings : undefined,
                        },
                      })
                      if (dialogMode === 'edit' && (v === 'leastPing' || v === 'leastLoad')) {
                        updateXrayProfile(p => ensureObservationForProfile(p, collectOutboundSelectors(p)))
                      }
                    }}
                  >
                    <SelectTrigger className="h-10" dir="ltr">
                      <SelectValue placeholder={t('coreEditor.balancer.strategyPlaceholder', { defaultValue: 'Strategy' })} />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="__none">{t('coreEditor.balancer.strategyNone', { defaultValue: 'Default (none)' })}</SelectItem>
                      {BALANCING_STRATEGY_TYPES.map(st => (
                        <SelectItem key={st} value={st}>
                          {st}
                        </SelectItem>
                      ))}
                      {(() => {
                        const raw = b.strategy?.type?.trim() ?? ''
                        if (!raw || BALANCING_STRATEGY_TYPES.includes(raw as (typeof BALANCING_STRATEGY_TYPES)[number]) || raw === '__none') {
                          return null
                        }
                        return (
                          <SelectItem value={raw}>
                            {raw} <span className="text-muted-foreground">({t('coreEditor.balancer.strategyFromConfig', { defaultValue: 'from config' })})</span>
                          </SelectItem>
                        )
                      })()}
                    </SelectContent>
                  </Select>
                </div>
              </div>
            </form>
          </Form>
        )}
      </CoreEditorFormDialog>

      <CoreEditorFormDialog
        isDialogOpen={observationDialogOpen}
        onOpenChange={handleObservationDialogOpenChange}
        leadingIcon={<Eye className="h-5 w-5 shrink-0" />}
        title={t('coreEditor.balancer.observationSources', { defaultValue: 'Observation sources' })}
        size="md"
        inlinePersistValidation={false}
        footerExtra={
          <Button type="button" className="sm:min-w-[88px]" onClick={commitObservationDraft}>
            {t('modify')}
          </Button>
        }
      >
        <TooltipProvider delayDuration={200}>
          <div className="grid gap-3 text-start sm:grid-cols-2">
            <div
              className={cn(
                'border-border/70 bg-background/60 flex min-w-0 items-start justify-between gap-3 rounded-md border px-3 py-3 text-start',
                draftObservatory && 'border-primary/30 bg-primary/5',
                observatoryDisabledReason && 'opacity-70',
              )}
            >
              <div className="min-w-0">
                <Label className="text-xs font-medium">{t('coreEditor.balancer.observatory', { defaultValue: 'Observatory' })}</Label>
                <p className="text-muted-foreground mt-1 text-xs leading-relaxed">
                  {t('coreEditor.balancer.observatoryHint', {
                    defaultValue: 'Fixed-interval background HTTP probes.',
                  })}
                </p>
              </div>
              {observatorySwitchDisabledReason ? (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="mt-0.5 shrink-0">
                      <Switch checked={draftObservatory !== undefined} disabled onCheckedChange={() => {}} />
                    </span>
                  </TooltipTrigger>
                  <TooltipContent side="top" className="max-w-xs text-xs">
                    {observatorySwitchDisabledReason}
                  </TooltipContent>
                </Tooltip>
              ) : (
                <Switch
                  className="mt-0.5 shrink-0"
                  checked={draftObservatory !== undefined}
                  onCheckedChange={checked => {
                    if (!checked && draftBurstObservatory === undefined && requiresObservationSource) return
                    setObservationObject('observatory', checked ? defaultObservatory(defaultSubjectSelector) : undefined)
                    if (checked) setObservationTab('observatory')
                  }}
                />
              )}
            </div>

            <div
              className={cn(
                'border-border/70 bg-background/60 flex min-w-0 items-start justify-between gap-3 rounded-md border px-3 py-3 text-start',
                draftBurstObservatory && 'border-primary/30 bg-primary/5',
              )}
            >
              <div className="min-w-0">
                <Label className="text-xs font-medium">{t('coreEditor.balancer.burstObservatory', { defaultValue: 'Burst observatory' })}</Label>
                <p className="text-muted-foreground mt-1 text-xs leading-relaxed">
                  {t('coreEditor.balancer.burstObservatoryHint', {
                    defaultValue: 'Randomized probes configured through pingConfig.',
                  })}
                </p>
              </div>
              {burstObservatorySwitchDisabledReason ? (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="mt-0.5 shrink-0">
                      <Switch checked={draftBurstObservatory !== undefined} disabled onCheckedChange={() => {}} />
                    </span>
                  </TooltipTrigger>
                  <TooltipContent side="top" className="max-w-xs text-xs">
                    {burstObservatorySwitchDisabledReason}
                  </TooltipContent>
                </Tooltip>
              ) : (
                <Switch
                  className="mt-0.5 shrink-0"
                  checked={draftBurstObservatory !== undefined}
                  onCheckedChange={checked => {
                    if (!checked && draftObservatory === undefined && requiresObservationSource) return
                    setObservationObject('burstObservatory', checked ? defaultBurstObservatory(defaultSubjectSelector) : undefined)
                    if (checked) setObservationTab('burstObservatory')
                  }}
                />
              )}
            </div>
          </div>
        </TooltipProvider>

        {draftObservationEnabled ? (
          <Tabs dir={dir} value={activeObservationTab} onValueChange={value => setObservationTab(value as ObservationTab)} className="min-w-0 text-start">
            <TabsList dir={dir} className="mx-auto grid w-full grid-cols-2 sm:w-[420px]">
              <TabsTrigger value="observatory" disabled={draftObservatory === undefined}>
                {t('coreEditor.balancer.observatory', { defaultValue: 'Observatory' })}
              </TabsTrigger>
              <TabsTrigger value="burstObservatory" disabled={draftBurstObservatory === undefined}>
                {t('coreEditor.balancer.burstObservatory', { defaultValue: 'Burst observatory' })}
              </TabsTrigger>
            </TabsList>

            {draftObservatory ? (
              <TabsContent value="observatory" className="mt-4 space-y-3 text-start">
                <div className="flex min-w-0 flex-col gap-2.5">
                  <Label className="text-xs font-medium">{t('coreEditor.balancer.subjectSelector', { defaultValue: 'Subject selector' })}</Label>
                  <StringTagPicker
                    mode="multi"
                    options={profileTagOptions.outboundTags}
                    valueMulti={readStringArrayProperty(draftObservatory, 'subjectSelector')}
                    onChangeMulti={next => patchObservatory({ subjectSelector: next })}
                    placeholder={t('coreEditor.balancer.subjectSelectorPlaceholder', {
                      defaultValue: 'Select outbound tag prefixes...',
                    })}
                    clearAllLabel={t('coreEditor.balancer.clearSelectors', { defaultValue: 'Clear all' })}
                    addButtonLabel={t('coreEditor.balancer.addOutboundTag', { defaultValue: 'Add tag' })}
                  />
                </div>
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="flex min-w-0 flex-col gap-2.5">
                    <Label className="text-xs font-medium">{t('coreEditor.balancer.observation.probeURL', { defaultValue: 'Probe URL' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-9 font-mono text-xs"
                      value={readStringProperty(draftObservatory, 'probeURL', 'probeUrl')}
                      onChange={e => patchObservatory({ probeURL: e.target.value.trim() || undefined, probeUrl: undefined })}
                      placeholder="https://www.google.com/generate_204"
                    />
                  </div>
                  <div className="flex min-w-0 flex-col gap-2.5">
                    <Label className="text-xs font-medium">{t('coreEditor.balancer.observation.probeInterval', { defaultValue: 'Probe interval' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-9 font-mono text-xs"
                      value={readStringProperty(draftObservatory, 'probeInterval')}
                      onChange={e => patchObservatory({ probeInterval: e.target.value.trim() || undefined })}
                      placeholder="10m"
                    />
                  </div>
                  <div className="border-border/70 bg-background/60 flex min-w-0 items-center justify-between gap-3 rounded-md border px-3 py-2 sm:col-span-2">
                    <Label className="min-w-0 text-xs font-medium">{t('coreEditor.balancer.observation.enableConcurrency', { defaultValue: 'Enable concurrency' })}</Label>
                    <Switch checked={readBooleanProperty(draftObservatory, 'enableConcurrency')} onCheckedChange={checked => patchObservatory({ enableConcurrency: checked })} />
                  </div>
                </div>
              </TabsContent>
            ) : null}

            {draftBurstObservatory && (
              <TabsContent value="burstObservatory" className="mt-4 text-start">
                <XrayBurstObservatoryFields
                  value={draftBurstObservatory}
                  outboundTags={profileTagOptions.outboundTags}
                  onChange={value => setObservationObject('burstObservatory', value)}
                />
              </TabsContent>
            )}
          </Tabs>
        ) : (
          <div className="border-border text-muted-foreground rounded-md border border-dashed px-3 py-4 text-xs">
            {t('coreEditor.balancer.noObservationSources', {
              defaultValue: 'Enable an observation source here when using leastPing or leastLoad, or when random/roundRobin should filter unavailable outbounds.',
            })}
          </div>
        )}
      </CoreEditorFormDialog>

      
      <AlertDialog open={blockAddWhileDraftOpen} onOpenChange={setBlockAddWhileDraftOpen}>
        <AlertDialogContent dir={dir}>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('coreEditor.balancer.finishCurrentTitle', { defaultValue: 'Finish the current balancer first' })}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('coreEditor.balancer.finishCurrentDescription', {
                defaultValue: 'Add it to the list, or close the dialog and discard the draft, before starting another balancer.',
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogAction type="button" className="sm:min-w-[88px]" onClick={() => setBlockAddWhileDraftOpen(false)}>
              {t('close', { defaultValue: 'Close' })}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
