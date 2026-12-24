import { useFieldArray, type UseFormReturn, useForm, FormProvider } from 'react-hook-form'
import { useTranslation } from 'react-i18next'
import type { FinalMaskTcpType, FinalMaskUdpType, FinalMaskNoiseMaskItem } from '@/service/api'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { FormField, FormItem, FormLabel, FormControl } from '@/components/ui/form'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs'
import { Plus, Trash2, Copy, SlidersHorizontal, Info } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { CodeEditorPanel } from '@/components/common/code-editor-panel'
import { StringArrayPopoverInput } from '@/components/common/string-array-popover-input'
import useDirDetection from '@/hooks/use-dir-detection'
import { useIsMobile } from '@/hooks/use-mobile'
import { Accordion, AccordionContent, AccordionItem, AccordionTrigger } from '@/components/ui/accordion'

export interface XrayStreamFinalmaskFieldsProps {
  value: Record<string, any> | undefined
  onChange: (next: Record<string, any> | undefined) => void
  t: (key: string, opts?: Record<string, unknown>) => string
  allowClientOnlyMasks?: boolean
  allowServerOnlyMasks?: boolean
}

function pruneQuicParams(q: any): any | undefined {
  if (!q || typeof q !== 'object') return undefined
  const out: any = {}
  for (const [k, v] of Object.entries(q)) {
    if (v === undefined || v === null || v === '') continue
    if (k === 'udpHop' && typeof v === 'object' && v !== null) {
      const ports = (v as any).ports
      const interval = (v as any).interval
      if (ports || interval) {
        out[k] = { ports, interval }
      }
      continue
    }
    out[k] = v
  }
  return Object.keys(out).length > 0 ? out : undefined
}

function normalizeFragmentSettings(settings: any): any {
  if (!settings || typeof settings !== 'object' || Array.isArray(settings)) return settings
  const out: any = { ...settings }

  if (out.length != null && (!Array.isArray(out.lengths) || out.lengths.length === 0)) {
    out.lengths = [out.length]
  }
  delete out.length

  const legacyDelay = out.delay ?? out.interval
  if (legacyDelay != null && legacyDelay !== '' && (!Array.isArray(out.delays) || out.delays.length === 0)) {
    out.delays = [legacyDelay]
  }
  delete out.delay
  delete out.interval

  return out
}

function normalizeFinalmaskLayers(raw: any): any {
  if (!raw || typeof raw !== 'object') return raw
  const out: any = { ...raw }

  if (Array.isArray(raw.tcp)) {
    out.tcp = raw.tcp.map((layer: any) => {
      if (!layer || typeof layer !== 'object' || layer.type !== 'fragment') return layer
      return { ...layer, settings: normalizeFragmentSettings(layer.settings) }
    })
  }

  return out
}

function pruneFinalmask(raw: any): any | undefined {
  if (!raw || typeof raw !== 'object') return undefined
  const normalized = normalizeFinalmaskLayers(raw)
  const out: any = {}

  if (Array.isArray(normalized.tcp) && normalized.tcp.length > 0) {
    out.tcp = normalized.tcp
  }

  if (Array.isArray(normalized.udp) && normalized.udp.length > 0) {
    out.udp = normalized.udp
  }

  if (normalized.quicParams && typeof normalized.quicParams === 'object') {
    const q = pruneQuicParams(normalized.quicParams)
    if (q) out.quicParams = q
  }

  return Object.keys(out).length > 0 ? out : undefined
}

function hasFinalmaskContent(value: Record<string, any> | undefined): boolean {
  return Boolean(
    value &&
    ((Array.isArray(value.tcp) && value.tcp.length > 0) ||
      (Array.isArray(value.udp) && value.udp.length > 0) ||
      (value.quicParams && typeof value.quicParams === 'object' && Object.keys(value.quicParams).length > 0)),
  )
}

export function XrayStreamFinalmaskFields({ value, onChange, allowClientOnlyMasks = true, allowServerOnlyMasks = false }: XrayStreamFinalmaskFieldsProps) {
  const dir = useDirDetection()

  const form = useForm<any>({
    defaultValues: value || {
      tcp: [],
      udp: [],
      quicParams: {},
    },
  })

  // Sync external value changes into form state without disrupting active typing focus
  useEffect(() => {
    const currentFormValues = form.getValues()
    const nextPruned = pruneFinalmask(currentFormValues)
    const currentPruned = pruneFinalmask(value)
    if (JSON.stringify(currentPruned) !== JSON.stringify(nextPruned)) {
      form.reset(
        value || {
          tcp: [],
          udp: [],
          quicParams: {},
        },
      )
    }
  }, [value, form])

  const watched = form.watch()
  useEffect(() => {
    const nextPruned = pruneFinalmask(watched)
    const currentPruned = pruneFinalmask(value)
    if (JSON.stringify(nextPruned) !== JSON.stringify(currentPruned)) {
      onChange(nextPruned)
    }
  }, [watched, onChange, value])

  return (
    <FormProvider {...form}>
      <Tabs dir={dir} defaultValue="tcp" className="w-full">
        <TabsList className="mb-4 grid w-full grid-cols-3">
          <TabsTrigger value="tcp">TCP</TabsTrigger>
          <TabsTrigger value="udp">UDP</TabsTrigger>
          <TabsTrigger value="quic">QUIC</TabsTrigger>
        </TabsList>

        <TabsContent dir={dir} value="tcp">
          <TcpLayersForm form={form} allowServerOnlyMasks={allowServerOnlyMasks} />
        </TabsContent>

        <TabsContent dir={dir} value="udp">
          <UdpLayersForm form={form} allowClientOnlyMasks={allowClientOnlyMasks} />
        </TabsContent>

        <TabsContent dir={dir} value="quic">
          <QuicParamsForm form={form} />
        </TabsContent>
      </Tabs>
    </FormProvider>
  )
}

// ==========================================
// TCP Layers component
// ==========================================
function TcpLayersForm({ form, allowServerOnlyMasks }: { form: UseFormReturn<any>; allowServerOnlyMasks: boolean }) {
  const { t } = useTranslation()
  const { fields, append, remove } = useFieldArray({
    control: form.control,
    name: 'tcp',
  })

  const handleAddLayer = () => {
    append({
      type: 'fragment',
      settings: {
        packets: 'tlshello',
        lengths: [],
        delays: [],
        maxSplit: '',
      },
    })
  }

  const handleTypeChange = (index: number, newType: FinalMaskTcpType | 'filter') => {
    form.setValue(`tcp.${index}.type`, newType)
    if (newType === 'fragment') {
      form.setValue(`tcp.${index}.settings`, {
        packets: 'tlshello',
        lengths: [],
        delays: [],
        maxSplit: '',
      })
    } else if (newType === 'sudoku') {
      form.setValue(`tcp.${index}.settings`, {
        password: '',
        ascii: '',
        customTable: '',
        customTables: [],
        paddingMin: undefined,
        paddingMax: undefined,
      })
    } else if (newType === 'header-custom') {
      form.setValue(`tcp.${index}.settings`, {
        clients: [],
        servers: [],
        errors: [],
      })
    } else if (newType === 'proxy-protocol') {
      form.setValue(`tcp.${index}.settings`, { version: 2 })
    } else if (newType === 'xmc') {
      form.setValue(`tcp.${index}.settings`, {
        hostname: '',
        profiles: [],
        password: '',
      })
    } else if (newType === 'filter') {
      form.setValue(`tcp.${index}.settings`, {
        allowedSourceIPs: [],
        blockedSourceIPs: [],
      })
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h4 className="text-muted-foreground text-xs font-semibold">{t('hostsDialog.finalmask.tcpLayers', { defaultValue: 'TCP Layers' })}</h4>
        <Button type="button" variant="outline" size="sm" onClick={handleAddLayer}>
          <Plus className="mr-1 h-3.5 w-3.5" />
          {t('hostsDialog.finalmask.addTcpLayer', { defaultValue: 'Add TCP Layer' })}
        </Button>
      </div>

      <div className="space-y-4">
        {fields.map((field, index) => {
          const type = form.watch(`tcp.${index}.type`)
          return (
            <div key={field.id} className="bg-muted/5 relative space-y-4 rounded-lg border p-4">
              <div className="flex items-center justify-between gap-4">
                <div className="flex flex-1 items-center gap-2">
                  <span className="text-muted-foreground w-6 text-xs font-semibold">#{index + 1}</span>
                  <FormField
                    control={form.control}
                    name={`tcp.${index}.type`}
                    render={({ field: selectField }) => (
                      <FormItem className="w-48">
                        <Select onValueChange={val => handleTypeChange(index, val as FinalMaskTcpType | 'filter')} value={selectField.value || ''}>
                          <FormControl>
                            <SelectTrigger className="h-8">
                              <SelectValue placeholder={t('hostsDialog.finalmask.selectType')} />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            <SelectItem value="fragment">fragment</SelectItem>
                            <SelectItem value="sudoku">sudoku</SelectItem>
                            <SelectItem value="header-custom">header-custom</SelectItem>
                            <SelectItem value="proxy-protocol">PROXY protocol</SelectItem>
                            <SelectItem value="xmc">xmc</SelectItem>
                            {(allowServerOnlyMasks || selectField.value === 'filter') && <SelectItem value="filter">filter</SelectItem>}
                          </SelectContent>
                        </Select>
                      </FormItem>
                    )}
                  />
                </div>
                <Button type="button" variant="ghost" size="icon" className="text-destructive hover:bg-destructive/10 h-8 w-8" onClick={() => remove(index)}>
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>

              {type === 'fragment' && <FragmentSettingsForm prefix={`tcp.${index}.settings`} form={form} />}

              {type === 'sudoku' && <SudokuSettingsForm prefix={`tcp.${index}.settings`} form={form} />}

              {type === 'header-custom' && (
                <div className="bg-background space-y-4 rounded-md border p-3">
                  <JsonArrayField form={form} name={`tcp.${index}.settings.clients`} label={t('hostsDialog.finalmask.clientsJson')} />
                  <JsonArrayField form={form} name={`tcp.${index}.settings.servers`} label={t('hostsDialog.finalmask.serversJson')} />
                  <JsonArrayField form={form} name={`tcp.${index}.settings.errors`} label={t('hostsDialog.finalmask.errorsJson')} />
                </div>
              )}

              {type === 'proxy-protocol' && (
                <FormField
                  control={form.control}
                  name={`tcp.${index}.settings.version`}
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>PROXY protocol</FormLabel>
                      <Select value={String(field.value ?? 2)} onValueChange={v => field.onChange(Number(v))}>
                        <SelectTrigger>
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="1">v1</SelectItem>
                          <SelectItem value="2">v2</SelectItem>
                        </SelectContent>
                      </Select>
                    </FormItem>
                  )}
                />
              )}
              {type === 'xmc' && <XmcSettingsForm prefix={`tcp.${index}.settings`} form={form} />}

              {type === 'filter' && <TcpFilterSettingsForm prefix={`tcp.${index}.settings`} form={form} />}
            </div>
          )
        })}

        {fields.length === 0 && (
          <div className="text-muted-foreground bg-muted/10 rounded-lg border border-dashed py-8 text-center text-xs">
            {t('hostsDialog.finalmask.noTcpLayers', { defaultValue: 'No TCP layers configured' })}
          </div>
        )}
      </div>
    </div>
  )
}

function TcpFilterSettingsForm({ prefix, form }: { prefix: string; form: UseFormReturn<any> }) {
  const { t } = useTranslation()

  return (
    <div className="bg-background space-y-3 rounded-md border p-3">
      <p className="text-muted-foreground text-xs">
        {t('hostsDialog.finalmask.filterHint', { defaultValue: 'Inbound only. Place filter last so it is the outermost TCP layer. Blocked IPs take precedence over allowed IPs.' })}
      </p>
      {(['allowedSourceIPs', 'blockedSourceIPs'] as const).map(key => (
        <FormField
          key={key}
          control={form.control}
          name={`${prefix}.${key}`}
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">
                {key === 'allowedSourceIPs'
                  ? t('hostsDialog.finalmask.allowedSourceIPs', { defaultValue: 'Allowed source IPs' })
                  : t('hostsDialog.finalmask.blockedSourceIPs', { defaultValue: 'Blocked source IPs' })}
              </FormLabel>
              <FormControl>
                <StringArrayPopoverInput
                  value={Array.isArray(field.value) ? field.value : []}
                  onChange={field.onChange}
                  placeholder={t('hostsDialog.finalmask.sourceIPsPlaceholder', { defaultValue: 'Add CIDR or geoip:cn' })}
                  addPlaceholder={t('arrayInput.addPlaceholder')}
                  addButtonLabel={t('arrayInput.addButton')}
                  itemsLabel={t('arrayInput.items')}
                  emptyMessage={t('arrayInput.noItems')}
                  duplicateErrorMessage={t('arrayInput.duplicateError')}
                  clickToEditTitle={t('arrayInput.clickToEdit')}
                  editItemTitle={t('arrayInput.editItem')}
                  removeItemTitle={t('arrayInput.removeItem')}
                  saveEditTitle={t('arrayInput.saveEdit')}
                  cancelEditTitle={t('arrayInput.cancelEdit')}
                />
              </FormControl>
            </FormItem>
          )}
        />
      ))}
    </div>
  )
}

const UDPHOP_MODES = ['intervalRemote', 'intervalLocal', 'intervalLocal,intervalRemote', 'perConnRemote', 'perConnRemote,intervalLocal']

// ==========================================
// UDP Layers component
// ==========================================
function UdpLayersForm({ form, allowClientOnlyMasks }: { form: UseFormReturn<any>; allowClientOnlyMasks: boolean }) {
  const { t } = useTranslation()
  const { fields, append, remove } = useFieldArray({
    control: form.control,
    name: 'udp',
  })

  const handleAddLayer = () => {
    append({
      type: 'mkcp-legacy',
      settings: {
        header: 'wechat',
        value: '',
      },
    })
  }

  const handleTypeChange = (index: number, newType: FinalMaskUdpType) => {
    form.setValue(`udp.${index}.type`, newType)
    if (newType === 'mkcp-legacy') {
      form.setValue(`udp.${index}.settings`, { header: 'wechat', value: '' })
    } else if (newType === 'realm') {
      form.setValue(`udp.${index}.settings`, { url: '', stunServers: [], tlsConfig: undefined })
    } else if (newType === 'udphop') {
      form.setValue(`udp.${index}.settings`, { mode: 'intervalRemote', interval: '30', remoteIPs: [], remotePorts: '' })
    } else if (newType === 'turn') {
      form.setValue(`udp.${index}.settings`, { servers: [] })
    } else if (newType === 'xdns') {
      form.setValue(`udp.${index}.settings`, { domains: [], resolvers: [] })
    } else if (newType === 'xicmp') {
      form.setValue(`udp.${index}.settings`, { dgram: false, ips: [] })
    } else if (newType === 'header-dns') {
      form.setValue(`udp.${index}.settings`, { domain: '' })
    } else if (['header-dtls', 'header-srtp', 'header-utp', 'header-wechat', 'header-wireguard', 'mkcp-original', 'mkcp-aes128gcm'].includes(newType)) {
      form.setValue(`udp.${index}.settings`, { password: '' })
    } else if (newType === 'salamander') {
      form.setValue(`udp.${index}.settings`, { password: '', packetSize: '' })
    } else if (newType === 'noise') {
      form.setValue(`udp.${index}.settings`, { reset: undefined, noise: [] })
    } else if (newType === 'sudoku') {
      form.setValue(`udp.${index}.settings`, {
        password: '',
        ascii: '',
        customTable: '',
        customTables: [],
        paddingMin: undefined,
        paddingMax: undefined,
      })
    } else if (newType === 'header-custom') {
      form.setValue(`udp.${index}.settings`, { client: [], server: [] })
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h4 className="text-muted-foreground text-xs font-semibold">{t('hostsDialog.finalmask.udpLayers', { defaultValue: 'UDP Layers' })}</h4>
        <Button type="button" variant="outline" size="sm" onClick={handleAddLayer}>
          <Plus className="mr-1 h-3.5 w-3.5" />
          {t('hostsDialog.finalmask.addUdpLayer', { defaultValue: 'Add UDP Layer' })}
        </Button>
      </div>

      <div className="space-y-4">
        {fields.map((field, index) => {
          const type = form.watch(`udp.${index}.type`)
          return (
            <div key={field.id} className="bg-muted/5 relative space-y-4 rounded-lg border p-4">
              <div className="flex items-center justify-between gap-4">
                <div className="flex flex-1 items-center gap-2">
                  <span className="text-muted-foreground w-6 text-xs font-semibold">#{index + 1}</span>
                  <FormField
                    control={form.control}
                    name={`udp.${index}.type`}
                    render={({ field: selectField }) => (
                      <FormItem className="w-56">
                        <Select onValueChange={val => handleTypeChange(index, val as FinalMaskUdpType)} value={selectField.value || ''}>
                          <FormControl>
                            <SelectTrigger className="h-8">
                              <SelectValue placeholder={t('hostsDialog.finalmask.selectType')} />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            <SelectItem value="mkcp-legacy">mkcp-legacy</SelectItem>
                            <SelectItem value="realm">realm</SelectItem>
                            {(allowClientOnlyMasks || selectField.value === 'udphop') && <SelectItem value="udphop">udphop</SelectItem>}
                            {allowClientOnlyMasks && <SelectItem value="turn">TURN</SelectItem>}
                            <SelectItem value="xdns">xdns</SelectItem>
                            <SelectItem value="xicmp">xicmp</SelectItem>
                            <SelectItem value="salamander">salamander</SelectItem>
                            <SelectItem value="noise">noise</SelectItem>
                            <SelectItem value="sudoku">sudoku</SelectItem>
                            <SelectItem value="header-custom">header-custom</SelectItem>
                            <SelectItem value="header-dns">{t('hostsDialog.finalmask.legacyType', { type: 'header-dns' })}</SelectItem>
                            <SelectItem value="header-dtls">{t('hostsDialog.finalmask.legacyType', { type: 'header-dtls' })}</SelectItem>
                            <SelectItem value="header-srtp">{t('hostsDialog.finalmask.legacyType', { type: 'header-srtp' })}</SelectItem>
                            <SelectItem value="header-utp">{t('hostsDialog.finalmask.legacyType', { type: 'header-utp' })}</SelectItem>
                            <SelectItem value="header-wechat">{t('hostsDialog.finalmask.legacyType', { type: 'header-wechat' })}</SelectItem>
                            <SelectItem value="header-wireguard">{t('hostsDialog.finalmask.legacyType', { type: 'header-wireguard' })}</SelectItem>
                            <SelectItem value="mkcp-original">{t('hostsDialog.finalmask.legacyType', { type: 'mkcp-original' })}</SelectItem>
                            <SelectItem value="mkcp-aes128gcm">{t('hostsDialog.finalmask.legacyType', { type: 'mkcp-aes128gcm' })}</SelectItem>
                          </SelectContent>
                        </Select>
                      </FormItem>
                    )}
                  />
                </div>
                <Button type="button" variant="ghost" size="icon" className="text-destructive hover:bg-destructive/10 h-8 w-8" onClick={() => remove(index)}>
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>

              {type === 'mkcp-legacy' && (
                <div className="bg-background grid grid-cols-2 gap-3 rounded-md border p-3">
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.header`}
                    render={({ field: selectField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.header')}</FormLabel>
                        <Select onValueChange={selectField.onChange} value={selectField.value || 'wechat'}>
                          <FormControl>
                            <SelectTrigger className="h-8 text-xs">
                              <SelectValue placeholder={t('hostsDialog.finalmask.header')} />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent side="top">
                            <SelectItem value="dns">dns</SelectItem>
                            <SelectItem value="dtls">dtls</SelectItem>
                            <SelectItem value="srtp">srtp</SelectItem>
                            <SelectItem value="utp">utp</SelectItem>
                            <SelectItem value="wechat">wechat</SelectItem>
                            <SelectItem value="wireguard">wireguard</SelectItem>
                            <SelectItem value="">{t('hostsDialog.finalmask.headerNone')}</SelectItem>
                          </SelectContent>
                        </Select>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.value`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.valueDomainPassword')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.valueDomainPasswordPlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>
              )}

              {type === 'realm' && (
                <div className="bg-background space-y-3 rounded-md border p-3">
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.url`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.realmUrl')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.realmUrlPlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.stunServers`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.stunServers')}</FormLabel>
                        <FormControl>
                          <StringArrayPopoverInput
                            value={Array.isArray(inputField.value) ? inputField.value : []}
                            onChange={(next: string[]) => inputField.onChange(next)}
                            placeholder={t('hostsDialog.finalmask.stunServersPlaceholder')}
                            addPlaceholder={t('arrayInput.addPlaceholder')}
                            addButtonLabel={t('arrayInput.addButton')}
                            itemsLabel={t('arrayInput.items')}
                            emptyMessage={t('arrayInput.noItems')}
                            duplicateErrorMessage={t('arrayInput.duplicateError')}
                            clickToEditTitle={t('arrayInput.clickToEdit')}
                            editItemTitle={t('arrayInput.editItem')}
                            removeItemTitle={t('arrayInput.removeItem')}
                            saveEditTitle={t('arrayInput.saveEdit')}
                            cancelEditTitle={t('arrayInput.cancelEdit')}
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <JsonObjectField form={form} name={`udp.${index}.settings.tlsConfig`} label={t('hostsDialog.finalmask.tlsConfig')} />
                </div>
              )}

              {type === 'udphop' && (
                <div className="bg-background grid grid-cols-2 gap-3 rounded-md border p-3">
                  <p className="text-muted-foreground col-span-2 text-[11px] leading-relaxed">{t('hostsDialog.finalmask.udphopLastLayerHint')}</p>
                  <p className="text-muted-foreground col-span-2 text-[11px] leading-relaxed">{t('hostsDialog.finalmask.udphopVersionHint')}</p>
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.mode`}
                    render={({ field: selectField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.udphopMode')}</FormLabel>
                        <Select onValueChange={selectField.onChange} value={selectField.value || 'intervalRemote'}>
                          <FormControl>
                            <SelectTrigger className="h-8 text-xs">
                              <SelectValue placeholder={t('hostsDialog.finalmask.udphopMode')} />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent side="top">
                            {UDPHOP_MODES.map(mode => (
                              <SelectItem key={mode} value={mode}>
                                {mode}
                              </SelectItem>
                            ))}
                            {typeof selectField.value === 'string' && selectField.value && !UDPHOP_MODES.includes(selectField.value) && (
                              <SelectItem value={selectField.value}>{selectField.value}</SelectItem>
                            )}
                          </SelectContent>
                        </Select>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.interval`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.interval')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.intervalPlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.remotePorts`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.udphopRemotePorts')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.portsPlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.remoteIPs`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.udphopRemoteIps')}</FormLabel>
                        <FormControl>
                          <StringArrayPopoverInput
                            value={Array.isArray(inputField.value) ? inputField.value : []}
                            onChange={(next: string[]) => inputField.onChange(next)}
                            placeholder={t('hostsDialog.finalmask.udphopRemoteIpsPlaceholder')}
                            addPlaceholder={t('arrayInput.addPlaceholder')}
                            addButtonLabel={t('arrayInput.addButton')}
                            itemsLabel={t('arrayInput.items')}
                            emptyMessage={t('arrayInput.noItems')}
                            duplicateErrorMessage={t('arrayInput.duplicateError')}
                            clickToEditTitle={t('arrayInput.clickToEdit')}
                            editItemTitle={t('arrayInput.editItem')}
                            removeItemTitle={t('arrayInput.removeItem')}
                            saveEditTitle={t('arrayInput.saveEdit')}
                            cancelEditTitle={t('arrayInput.cancelEdit')}
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>
              )}

              {type === 'turn' && (
                <div className="space-y-3">
                  <XdnsObjectArrayField
                    form={form}
                    name={`udp.${index}.settings.servers`}
                    label={t('hostsDialog.finalmask.turnServers')}
                    hint={'[{"server":"relay.example:3478","username":"user","password":"…"}]'}
                  />
                  <MaskOptions form={form} prefix={`udp.${index}.settings`} numbers={['timeout', 'lifetime', 'idle']} toggle="noChannelBind" />
                </div>
              )}
              {type === 'xdns' && (
                <div className="bg-background space-y-3 rounded-md border p-3">
                  <XdnsObjectArrayField form={form} name={`udp.${index}.settings.domains`} label={t('hostsDialog.finalmask.serverDomains')} hint={t('hostsDialog.finalmask.xdnsDomainsHint')} />
                  <XdnsObjectArrayField form={form} name={`udp.${index}.settings.resolvers`} label={t('hostsDialog.finalmask.clientResolvers')} hint={t('hostsDialog.finalmask.xdnsResolversHint')} />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.extraPoll`}
                    render={({ field }) => (
                      <FormItem className="w-full sm:w-40">
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.xdnsExtraPoll')}</FormLabel>
                        <FormControl>
                          <Input type="number" min={0} max={3} step={1} className="h-8 text-xs" {...field} value={field.value ?? ''} onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))} />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>
              )}

              {type === 'header-dns' && (
                <div className="bg-background rounded-md border p-3">
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.domain`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.domain')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.domainPlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>
              )}

              {['header-dtls', 'header-srtp', 'header-utp', 'header-wechat', 'header-wireguard', 'mkcp-original', 'mkcp-aes128gcm'].includes(type) && (
                <div className="bg-background rounded-md border p-3">
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.password`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.password')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.password')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>
              )}

              {type === 'salamander' && (
                <div className="bg-background grid grid-cols-2 gap-3 rounded-md border p-3">
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.password`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.password')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.password')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.packetSize`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.packetSize')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.packetSizePlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>
              )}

              {type === 'sudoku' && <SudokuSettingsForm prefix={`udp.${index}.settings`} form={form} />}

              {type === 'xicmp' && (
                <div className="bg-background space-y-3 rounded-md border p-3">
                  <p className="text-muted-foreground text-[11px]">{t('hostsDialog.finalmask.xicmpIpsHint')}</p>
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.dgram`}
                    render={({ field: inputField }) => (
                      <FormItem dir="ltr" className="flex min-h-8 items-center justify-between gap-3 rounded-md border px-3 py-1">
                        <FormLabel className="min-w-0 cursor-pointer truncate text-left text-xs font-normal">{t('hostsDialog.finalmask.dgramMode')}</FormLabel>
                        <FormControl>
                          <Switch checked={!!inputField.value} onCheckedChange={inputField.onChange} className="scale-75" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.ips`}
                    render={({ field: inputField }) => (
                      <FormItem>
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.ips')}</FormLabel>
                        <FormControl>
                          <StringArrayPopoverInput
                            value={Array.isArray(inputField.value) ? inputField.value : []}
                            onChange={(next: string[]) => inputField.onChange(next)}
                            placeholder={t('hostsDialog.finalmask.ipsPlaceholder')}
                            addPlaceholder={t('arrayInput.addPlaceholder')}
                            addButtonLabel={t('arrayInput.addButton')}
                            itemsLabel={t('arrayInput.items')}
                            emptyMessage={t('arrayInput.noItems')}
                            duplicateErrorMessage={t('arrayInput.duplicateError')}
                            clickToEditTitle={t('arrayInput.clickToEdit')}
                            editItemTitle={t('arrayInput.editItem')}
                            removeItemTitle={t('arrayInput.removeItem')}
                            saveEditTitle={t('arrayInput.saveEdit')}
                            cancelEditTitle={t('arrayInput.cancelEdit')}
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </div>
              )}

              {type === 'noise' && (
                <div className="bg-background space-y-4 rounded-md border p-3">
                  <FormField
                    control={form.control}
                    name={`udp.${index}.settings.reset`}
                    render={({ field: inputField }) => (
                      <FormItem className="w-full sm:w-56">
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.reset')}</FormLabel>
                        <FormControl>
                          <Input
                            placeholder={t('hostsDialog.finalmask.resetPlaceholder')}
                            {...inputField}
                            value={inputField.value ?? ''}
                            onChange={e => inputField.onChange(e.target.value === '' ? undefined : e.target.value)}
                            className="h-10 text-sm"
                          />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <XrayNoiseSettingsList form={form} name={`udp.${index}.settings.noise`} label={t('hostsDialog.finalmask.noiseSettings')} allowExp />
                </div>
              )}

              {type === 'header-custom' && (
                <div className="bg-background space-y-4 rounded-md border p-3">
                  <XrayNoiseSettingsList form={form} name={`udp.${index}.settings.client`} label={t('hostsDialog.finalmask.clientSettings')} />
                  <XrayNoiseSettingsList form={form} name={`udp.${index}.settings.server`} label={t('hostsDialog.finalmask.serverSettings')} />
                </div>
              )}
            </div>
          )
        })}

        {fields.length === 0 && (
          <div className="text-muted-foreground bg-muted/10 rounded-lg border border-dashed py-8 text-center text-xs">
            {t('hostsDialog.finalmask.noUdpLayers', { defaultValue: 'No UDP layers configured' })}
          </div>
        )}
      </div>
    </div>
  )
}

// ==========================================
// QUIC Params component
// ==========================================
function QuicParamsForm({ form }: { form: UseFormReturn<any> }) {
  const { t } = useTranslation()
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3">
        <FormField
          control={form.control}
          name="quicParams.congestion"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.congestion')}</FormLabel>
              <Select onValueChange={field.onChange} value={field.value || ''}>
                <FormControl>
                  <SelectTrigger className="h-8 text-xs">
                    <SelectValue placeholder={t('hostsDialog.finalmask.selectCongestion')} />
                  </SelectTrigger>
                </FormControl>
                <SelectContent side="top">
                  <SelectItem value="reno">reno</SelectItem>
                  <SelectItem value="bbr">bbr</SelectItem>
                  <SelectItem value="brutal">brutal</SelectItem>
                  <SelectItem value="force-brutal">force-brutal</SelectItem>
                </SelectContent>
              </Select>
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name="quicParams.bbrProfile"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.bbrProfile')}</FormLabel>
              <Select onValueChange={val => field.onChange(val === '__none__' ? undefined : val)} value={field.value || '__none__'}>
                <FormControl>
                  <SelectTrigger className="h-8 text-xs">
                    <SelectValue placeholder={t('hostsDialog.finalmask.selectBbrProfile')} />
                  </SelectTrigger>
                </FormControl>
                <SelectContent side="top">
                  <SelectItem value="__none__">{t('hostsDialog.finalmask.bbrDefault')}</SelectItem>
                  <SelectItem value="conservative">conservative</SelectItem>
                  <SelectItem value="standard">standard</SelectItem>
                  <SelectItem value="aggressive">aggressive</SelectItem>
                </SelectContent>
              </Select>
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name="quicParams.debug"
          render={({ field }) => (
            <FormItem dir="ltr" className="mt-6 flex min-h-9 items-center justify-between gap-3 rounded-md border px-3 py-2">
              <FormLabel className="min-w-0 cursor-pointer truncate text-left text-xs font-normal">{t('hostsDialog.finalmask.debug')}</FormLabel>
              <FormControl>
                <Switch checked={!!field.value} onCheckedChange={field.onChange} className="scale-75" />
              </FormControl>
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name="quicParams.brutalUp"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.brutalUp')}</FormLabel>
              <FormControl>
                <Input placeholder={t('hostsDialog.finalmask.mbpsPlaceholder')} {...field} value={field.value || ''} className="h-8 text-xs" />
              </FormControl>
            </FormItem>
          )}
        />

        <FormField
          control={form.control}
          name="quicParams.brutalDown"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.brutalDown')}</FormLabel>
              <FormControl>
                <Input placeholder={t('hostsDialog.finalmask.mbpsPlaceholder')} {...field} value={field.value || ''} className="h-8 text-xs" />
              </FormControl>
            </FormItem>
          )}
        />
      </div>

      <div className="border-t pt-3">
        <h5 className="mb-2 text-xs font-semibold">{t('hostsDialog.finalmask.udpHop')}</h5>
        <p className="text-muted-foreground mb-2 text-[11px] leading-relaxed">{t('hostsDialog.finalmask.udpHopLegacyHint')}</p>
        <div className="bg-muted/5 grid grid-cols-2 gap-3 rounded-md border p-3">
          <FormField
            control={form.control}
            name="quicParams.udpHop.ports"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.ports')}</FormLabel>
                <FormControl>
                  <Input placeholder={t('hostsDialog.finalmask.portsPlaceholder')} {...field} value={field.value || ''} className="h-8 text-xs" />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.udpHop.interval"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.interval')}</FormLabel>
                <FormControl>
                  <Input placeholder={t('hostsDialog.finalmask.intervalPlaceholder')} {...field} value={field.value || ''} className="h-8 text-xs" />
                </FormControl>
              </FormItem>
            )}
          />
        </div>
      </div>

      <div className="border-t pt-3">
        <h5 className="mb-2 text-xs font-semibold">{t('hostsDialog.finalmask.windowsAndStream')}</h5>
        <p className="text-muted-foreground mb-2 text-[11px] leading-relaxed">{t('hostsDialog.finalmask.windowsAndStreamHint')}</p>
        <div className="grid grid-cols-2 gap-3">
          <FormField
            control={form.control}
            name="quicParams.initStreamReceiveWindow"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.initStreamRxWindow')}</FormLabel>
                <FormControl>
                  <Input
                    type="number"
                    placeholder={t('hostsDialog.finalmask.streamWindowPlaceholder')}
                    {...field}
                    value={field.value ?? ''}
                    onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                    className="h-8 text-xs"
                  />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.maxStreamReceiveWindow"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.maxStreamRxWindow')}</FormLabel>
                <FormControl>
                  <Input
                    type="number"
                    placeholder={t('hostsDialog.finalmask.streamWindowPlaceholder')}
                    {...field}
                    value={field.value ?? ''}
                    onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                    className="h-8 text-xs"
                  />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.initConnectionReceiveWindow"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.initConnectionRxWindow')}</FormLabel>
                <FormControl>
                  <Input
                    type="number"
                    placeholder={t('hostsDialog.finalmask.connectionWindowPlaceholder')}
                    {...field}
                    value={field.value ?? ''}
                    onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                    className="h-8 text-xs"
                  />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.maxConnectionReceiveWindow"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.maxConnectionRxWindow')}</FormLabel>
                <FormControl>
                  <Input
                    type="number"
                    placeholder={t('hostsDialog.finalmask.connectionWindowPlaceholder')}
                    {...field}
                    value={field.value ?? ''}
                    onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                    className="h-8 text-xs"
                  />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.maxIncomingStreams"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.maxIncomingStreams')}</FormLabel>
                <FormControl>
                  <Input
                    type="number"
                    min={8}
                    placeholder={t('hostsDialog.finalmask.streamsCountPlaceholder')}
                    {...field}
                    value={field.value ?? ''}
                    onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                    className="h-8 text-xs"
                  />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.maxIdleTimeout"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.maxIdleTimeout')}</FormLabel>
                <FormControl>
                  <Input
                    type="number"
                    min={4}
                    max={120}
                    placeholder={t('hostsDialog.finalmask.maxIdleTimeoutPlaceholder')}
                    {...field}
                    value={field.value ?? ''}
                    onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                    className="h-8 text-xs"
                  />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.keepAlivePeriod"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('hostsDialog.finalmask.keepAlivePeriod')}</FormLabel>
                <FormControl>
                  <Input
                    type="number"
                    min={2}
                    max={60}
                    placeholder={t('hostsDialog.finalmask.keepAlivePeriodPlaceholder')}
                    {...field}
                    value={field.value ?? ''}
                    onChange={e => field.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                    className="h-8 text-xs"
                  />
                </FormControl>
              </FormItem>
            )}
          />

          <FormField
            control={form.control}
            name="quicParams.disablePathMTUDiscovery"
            render={({ field }) => (
              <FormItem dir="ltr" className="mt-6 flex min-h-9 items-center justify-between gap-3 rounded-md border px-3 py-2">
                <FormLabel className="min-w-0 cursor-pointer truncate text-left text-xs font-normal">{t('hostsDialog.finalmask.disablePmtuDiscovery')}</FormLabel>
                <FormControl>
                  <Switch checked={!!field.value} onCheckedChange={field.onChange} className="scale-75" />
                </FormControl>
              </FormItem>
            )}
          />
        </div>
      </div>
    </div>
  )
}

// ==========================================
// Fragment Settings Form (FinalMask TCP)
// ==========================================
function FragmentSettingsForm({ prefix, form }: { prefix: string; form: UseFormReturn<any> }) {
  const { t } = useTranslation()
  return (
    <div className="bg-background space-y-3 rounded-md border p-3">
      <div className="grid grid-cols-2 gap-3">
        <FormField
          control={form.control}
          name={`${prefix}.packets`}
          render={({ field: inputField }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.packets')}</FormLabel>
              <FormControl>
                <Input placeholder={t('hostsDialog.finalmask.packetsPlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
              </FormControl>
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name={`${prefix}.maxSplit`}
          render={({ field: inputField }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.maxSplit')}</FormLabel>
              <FormControl>
                <Input placeholder={t('hostsDialog.finalmask.maxSplitPlaceholder')} {...inputField} value={inputField.value ?? ''} className="h-8 text-xs" />
              </FormControl>
            </FormItem>
          )}
        />
      </div>
      <FormField
        control={form.control}
        name={`${prefix}.lengths`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.lengths')}</FormLabel>
            <FormControl>
              <StringArrayPopoverInput
                value={Array.isArray(inputField.value) ? inputField.value.map(String) : []}
                onChange={(next: string[]) => inputField.onChange(next)}
                placeholder={t('hostsDialog.finalmask.lengthsPlaceholder')}
                addPlaceholder={t('arrayInput.addPlaceholder')}
                addButtonLabel={t('arrayInput.addButton')}
                itemsLabel={t('arrayInput.items')}
                emptyMessage={t('arrayInput.noItems')}
                duplicateErrorMessage={t('arrayInput.duplicateError')}
                clickToEditTitle={t('arrayInput.clickToEdit')}
                editItemTitle={t('arrayInput.editItem')}
                removeItemTitle={t('arrayInput.removeItem')}
                saveEditTitle={t('arrayInput.saveEdit')}
                cancelEditTitle={t('arrayInput.cancelEdit')}
              />
            </FormControl>
          </FormItem>
        )}
      />
      <FormField
        control={form.control}
        name={`${prefix}.delays`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.delays')}</FormLabel>
            <FormControl>
              <StringArrayPopoverInput
                value={Array.isArray(inputField.value) ? inputField.value.map(String) : []}
                onChange={(next: string[]) => inputField.onChange(next)}
                placeholder={t('hostsDialog.finalmask.delaysPlaceholder')}
                addPlaceholder={t('arrayInput.addPlaceholder')}
                addButtonLabel={t('arrayInput.addButton')}
                itemsLabel={t('arrayInput.items')}
                emptyMessage={t('arrayInput.noItems')}
                duplicateErrorMessage={t('arrayInput.duplicateError')}
                clickToEditTitle={t('arrayInput.clickToEdit')}
                editItemTitle={t('arrayInput.editItem')}
                removeItemTitle={t('arrayInput.removeItem')}
                saveEditTitle={t('arrayInput.saveEdit')}
                cancelEditTitle={t('arrayInput.cancelEdit')}
              />
            </FormControl>
          </FormItem>
        )}
      />
    </div>
  )
}

// Sudoku Settings Form
// ==========================================
function SudokuSettingsForm({ prefix, form }: { prefix: string; form: UseFormReturn<any> }) {
  const { t } = useTranslation()
  return (
    <div className="bg-background grid grid-cols-2 gap-3 rounded-md border p-3">
      <FormField
        control={form.control}
        name={`${prefix}.password`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.password')}</FormLabel>
            <FormControl>
              <Input placeholder={t('hostsDialog.finalmask.password')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
            </FormControl>
          </FormItem>
        )}
      />
      <FormField
        control={form.control}
        name={`${prefix}.ascii`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.ascii')}</FormLabel>
            <FormControl>
              <Input placeholder={t('hostsDialog.finalmask.asciiPlaceholder')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
            </FormControl>
          </FormItem>
        )}
      />
      <FormField
        control={form.control}
        name={`${prefix}.customTable`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.customTable')}</FormLabel>
            <FormControl>
              <Input placeholder={t('hostsDialog.finalmask.customTable')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
            </FormControl>
          </FormItem>
        )}
      />
      <FormField
        control={form.control}
        name={`${prefix}.customTables`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.customTables')}</FormLabel>
            <FormControl>
              <StringArrayPopoverInput
                value={Array.isArray(inputField.value) ? inputField.value : []}
                onChange={(next: string[]) => inputField.onChange(next)}
                placeholder={t('hostsDialog.finalmask.customTablesPlaceholder')}
                addPlaceholder={t('arrayInput.addPlaceholder')}
                addButtonLabel={t('arrayInput.addButton')}
                itemsLabel={t('arrayInput.items')}
                emptyMessage={t('arrayInput.noItems')}
                duplicateErrorMessage={t('arrayInput.duplicateError')}
                clickToEditTitle={t('arrayInput.clickToEdit')}
                editItemTitle={t('arrayInput.editItem')}
                removeItemTitle={t('arrayInput.removeItem')}
                saveEditTitle={t('arrayInput.saveEdit')}
                cancelEditTitle={t('arrayInput.cancelEdit')}
              />
            </FormControl>
          </FormItem>
        )}
      />
      <FormField
        control={form.control}
        name={`${prefix}.paddingMin`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.paddingMin')}</FormLabel>
            <FormControl>
              <Input
                type="number"
                placeholder="0"
                {...inputField}
                value={inputField.value ?? ''}
                onChange={e => inputField.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                className="h-8 text-xs"
              />
            </FormControl>
          </FormItem>
        )}
      />
      <FormField
        control={form.control}
        name={`${prefix}.paddingMax`}
        render={({ field: inputField }) => (
          <FormItem>
            <FormLabel className="text-xs">{t('hostsDialog.finalmask.paddingMax')}</FormLabel>
            <FormControl>
              <Input
                type="number"
                placeholder="0"
                {...inputField}
                value={inputField.value ?? ''}
                onChange={e => inputField.onChange(e.target.value === '' ? undefined : Number(e.target.value))}
                className="h-8 text-xs"
              />
            </FormControl>
          </FormItem>
        )}
      />
    </div>
  )
}

function XmcSettingsForm({ prefix, form }: { prefix: string; form: UseFormReturn<any> }) {
  const { t } = useTranslation()
  return (
    <div className="bg-background space-y-3 rounded-md border p-3">
      <div className="grid grid-cols-2 gap-3">
        <FormField
          control={form.control}
          name={`${prefix}.hostname`}
          render={({ field: inputField }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.hostname')}</FormLabel>
              <FormControl>
                <Input placeholder={t('hostsDialog.finalmask.hostname')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
              </FormControl>
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name={`${prefix}.password`}
          render={({ field: inputField }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('hostsDialog.finalmask.password')}</FormLabel>
              <FormControl>
                <Input placeholder={t('hostsDialog.finalmask.password')} {...inputField} value={inputField.value || ''} className="h-8 text-xs" />
              </FormControl>
            </FormItem>
          )}
        />
      </div>
      <JsonArrayField form={form} name={`${prefix}.profiles`} label={t('hostsDialog.finalmask.profilesJson')} />
      <MaskOptions form={form} prefix={prefix} numbers={['protocolVersion']} strings={['dataChannel', 'paddingChannel']} toggle="noPadding" />
      <XdnsObjectArrayField form={form} name={`${prefix}.paddings`} label={t('hostsDialog.finalmask.xmcPaddings')} hint={'[{"direction":"c2s","length":"32-64","delay":"5-15"}]'} />
      <JsonObjectField form={form} name={`${prefix}.yggdrasil`} label="Yggdrasil (JSON)" />
    </div>
  )
}

function MaskOptions({ form, prefix, numbers, strings = [], toggle }: { form: UseFormReturn<any>; prefix: string; numbers: string[]; strings?: string[]; toggle: string }) {
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      {[...numbers, ...strings].map(key => (
        <FormField
          key={key}
          control={form.control}
          name={`${prefix}.${key}`}
          render={({ field }) => (
            <FormItem>
              <FormLabel>{key}</FormLabel>
              <FormControl>
                <Input
                  dir="ltr"
                  type={numbers.includes(key) ? 'number' : 'text'}
                  value={field.value ?? ''}
                  onChange={event => {
                    const value = event.target.value
                    field.onChange(value === '' ? undefined : numbers.includes(key) ? Number(value) : value)
                  }}
                />
              </FormControl>
            </FormItem>
          )}
        />
      ))}
      <FormField
        control={form.control}
        name={`${prefix}.${toggle}`}
        render={({ field }) => (
          <FormItem className="flex items-center justify-between">
            <FormLabel>{toggle}</FormLabel>
            <Switch checked={!!field.value} onCheckedChange={field.onChange} />
          </FormItem>
        )}
      />
    </div>
  )
}

interface JsonArrayFieldProps {
  form: UseFormReturn<any>
  name: string
  label: string
}

function JsonArrayField({ form, name, label }: JsonArrayFieldProps) {
  return <FormField control={form.control} name={name} render={({ field }) => <JsonArrayEditor label={label} value={field.value} onChange={field.onChange} />} />
}

function JsonObjectField({ form, name, label }: JsonArrayFieldProps) {
  return <FormField control={form.control} name={name} render={({ field }) => <JsonObjectEditor label={label} value={field.value} onChange={field.onChange} />} />
}

function XdnsObjectArrayField({ form, name, label, hint }: JsonArrayFieldProps & { hint: string }) {
  const { t } = useTranslation()
  return <FormField control={form.control} name={name} render={({ field }) => <XdnsObjectArrayEditor label={label} hint={hint} value={field.value} onChange={field.onChange} invalidMessage={t('hostsDialog.finalmask.xdnsInvalidArray')} />} />
}

function XdnsObjectArrayEditor({ label, hint, value, onChange, invalidMessage }: { label: string; hint: string; value: unknown; onChange: (value: Record<string, unknown>[]) => void; invalidMessage: string }) {
  const serializedValue = JSON.stringify(Array.isArray(value) ? value : [], null, 2)
  const [editorText, setEditorText] = useState(serializedValue)
  const [error, setError] = useState(false)
  const lastEditedValue = useRef(serializedValue)

  useEffect(() => {
    if (serializedValue !== lastEditedValue.current) {
      lastEditedValue.current = serializedValue
      setEditorText(serializedValue)
      setError(false)
    }
  }, [serializedValue])

  return (
    <FormItem>
      <FormLabel className="text-xs">{label}</FormLabel>
      <p className="text-muted-foreground text-[11px]">{hint}</p>
      <FormControl>
        <CodeEditorPanel
          language="json"
          value={editorText}
          onChange={next => {
            setEditorText(next)
            try {
              const parsed: unknown = JSON.parse(next)
              if (Array.isArray(parsed) && parsed.every(item => item !== null && typeof item === 'object' && !Array.isArray(item))) {
                setError(false)
                lastEditedValue.current = JSON.stringify(parsed, null, 2)
                onChange(parsed as Record<string, unknown>[])
                return
              }
            } catch {
              // Keep the draft visible until it is valid JSON.
            }
            setError(true)
          }}
          embeddedContainerClassName="h-32"
        />
      </FormControl>
      {error && <p className="text-destructive text-[11px]">{invalidMessage}</p>}
    </FormItem>
  )
}

function JsonObjectEditor({ label, value, onChange }: { label: string; value: unknown; onChange: (value: Record<string, unknown> | undefined) => void }) {
  const { t } = useTranslation()
  const serializedValue = value && typeof value === 'object' && !Array.isArray(value) ? JSON.stringify(value, null, 2) : ''
  const [text, setText] = useState(serializedValue)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const next = value && typeof value === 'object' && !Array.isArray(value) ? JSON.stringify(value, null, 2) : ''
    setText(next)
    setError(null)
  }, [value])

  return (
    <div className="space-y-2">
      <FormLabel className="text-xs">{label}</FormLabel>
      <CodeEditorPanel
        language="json"
        value={text}
        onChange={next => {
          setText(next)
          const trimmed = next.trim()
          if (!trimmed) {
            setError(null)
            onChange(undefined)
            return
          }
          try {
            const parsed = JSON.parse(trimmed)
            if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
              setError(t('hostsDialog.finalmask.mustBeJsonObject'))
              return
            }
            setError(null)
            onChange(parsed as Record<string, unknown>)
          } catch {
            setError(t('hostsDialog.finalmask.invalidJsonObject'))
          }
        }}
        embeddedContainerClassName="h-32"
      />
      {error && <p className="text-destructive text-[11px]">{error}</p>}
    </div>
  )
}

function JsonArrayEditor({ label, value, onChange }: { label: string; value: unknown; onChange: (value: FinalMaskNoiseMaskItem[][]) => void }) {
  const serializedValue = JSON.stringify(Array.isArray(value) ? value : [], null, 2)
  const [text, setText] = useState(serializedValue)

  useEffect(() => {
    setText(serializedValue)
  }, [serializedValue])

  return (
    <FormItem>
      <FormLabel className="text-xs">{label}</FormLabel>
      <FormControl>
        <CodeEditorPanel
          value={text}
          language="json"
          onChange={val => {
            setText(val)
            try {
              const parsed = JSON.parse(val)
              if (Array.isArray(parsed)) {
                onChange(parsed as FinalMaskNoiseMaskItem[][])
              }
            } catch {
              return
            }
          }}
          embeddedContainerClassName="h-32"
        />
      </FormControl>
    </FormItem>
  )
}

interface XrayNoiseSettingsListProps {
  form: UseFormReturn<any>
  name: string
  label: string
  allowExp?: boolean
}

function NoiseExpPacketInfo() {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const isMobile = useIsMobile()

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="h-4 w-4 p-0 hover:bg-transparent"
          aria-label={t('hostsDialog.finalmask.noiseExpSyntaxTitle', { defaultValue: 'Expression packet syntax' })}
        >
          <Info className="text-muted-foreground h-4 w-4" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-[min(90vw,20rem)] p-3 sm:w-80" side={isMobile ? 'bottom' : 'top'} align={dir === 'rtl' ? 'end' : 'start'} sideOffset={5}>
        <div className="space-y-1.5">
          <h4 className="mb-2 text-[11px] font-medium">{t('hostsDialog.finalmask.noiseExpSyntaxTitle', { defaultValue: 'Expression packet syntax' })}</h4>
          <div className="text-muted-foreground max-h-[60vh] space-y-1 overflow-y-auto pr-1 text-[11px] leading-relaxed">
            <p>{t('hostsDialog.finalmask.noiseExpSyntaxIntro', { defaultValue: 'Join these parts in order to build one packet. The expression is evaluated again for every send.' })}</p>
            <ul className="list-inside list-disc space-y-1">
              {([
                ['<b hex>', 'noiseExpBytes'],
                ['<r N> / <r A-B>', 'noiseExpRandom'],
                ['<rc N> / <rc A-B>', 'noiseExpLetters'],
                ['<rd N> / <rd A-B>', 'noiseExpDigits'],
                ['<t>', 'noiseExpTime'],
                ['<c>', 'noiseExpCounter'],
                ['<n>', 'noiseExpNonce'],
              ] as const).map(([syntax, key]) => (
                <li key={key}><code dir="ltr">{syntax}</code> — {t(`hostsDialog.finalmask.${key}`)}</li>
              ))}
            </ul>
            <p>
              {t('hostsDialog.finalmask.noiseExpExample', { defaultValue: 'Example:' })}{' '}
              <code dir="ltr">{'<b 0d0a0d0a><t><r 24>'}</code>
            </p>
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}

function XrayNoiseSettingsList({ form, name, label, allowExp }: XrayNoiseSettingsListProps) {
  const { t } = useTranslation()
  const { fields, append, remove, insert } = useFieldArray({
    control: form.control,
    name,
  })

  const handleDuplicate = (index: number) => {
    const item = form.getValues(`${name}.${index}`)
    if (item) {
      insert(index + 1, { ...item })
    }
  }

  return (
    <div className="bg-muted/10 space-y-3 rounded-md border p-3">
      <div className="flex items-center justify-between">
        <span className="text-muted-foreground text-xs font-semibold">{label}</span>
        <Button type="button" variant="outline" size="sm" className="h-7 px-2 text-xs" onClick={() => append({ type: 'array', packet: [], delay: '', rand: '', randRange: '0-255' })}>
          <Plus className="mr-1 h-3.5 w-3.5" />
          {t('hostsDialog.noise.addNoise', { defaultValue: 'Add' })}
        </Button>
      </div>

      <div className="space-y-2">
        {fields.map((field, index) => {
          const noiseType = form.watch(`${name}.${index}.type`)
          const isArrayType = noiseType === 'array'
          const isExpType = allowExp && noiseType === 'exp'
          const packetPlaceholderKey = isExpType ? 'hostsDialog.finalmask.noiseExpPlaceholder' : 'hostsDialog.noise.packet'
          return (
          <div key={field.id} className="bg-background space-y-2 rounded-md border p-2">
            <div className="flex items-center justify-between gap-2">
              <span className="text-muted-foreground text-xs">{index + 1}</span>
              <div className="flex items-center gap-1">
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="hover:bg-muted h-9 w-9 transition-colors"
                  onClick={() => handleDuplicate(index)}
                  title={t('hostsDialog.noise.duplicateNoise')}
                  aria-label={t('hostsDialog.noise.duplicateNoise')}
                >
                  <Copy className="h-3.5 w-3.5" />
                </Button>
                <Button type="button" variant="ghost" size="icon" className="text-destructive hover:bg-destructive/10 h-9 w-9" onClick={() => remove(index)} aria-label={t('hostsDialog.noise.removeNoise')}>
                  <Trash2 className="h-3.5 w-3.5" />
                </Button>
              </div>
            </div>
            <FormField
                control={form.control}
                name={`${name}.${index}.type`}
                render={({ field: inputField }) => (
                  <FormItem className="min-w-0">
                    <FormLabel className="text-xs">{t('hostsDialog.noise.type')}</FormLabel>
                    <Select
                      onValueChange={val => {
                        inputField.onChange(val)
                        if (val === 'array') {
                          form.setValue(`${name}.${index}.packet`, [])
                        } else {
                          const currentPacket = form.getValues(`${name}.${index}.packet`)
                          if (Array.isArray(currentPacket)) {
                            form.setValue(`${name}.${index}.packet`, '')
                          }
                          if (val === 'exp') {
                            // Xray rejects exp with a non-zero rand; undefined drops both keys from the saved config
                            form.setValue(`${name}.${index}.rand`, undefined)
                            form.setValue(`${name}.${index}.randRange`, undefined)
                          }
                        }
                      }}
                      value={inputField.value || 'array'}
                    >
                      <FormControl>
                        <SelectTrigger className="h-10 text-sm">
                          <SelectValue placeholder={t('hostsDialog.noise.type')} />
                        </SelectTrigger>
                      </FormControl>
                      <SelectContent side="top">
                        <SelectItem value="array">array</SelectItem>
                        <SelectItem value="str">str</SelectItem>
                        <SelectItem value="hex">hex</SelectItem>
                        <SelectItem value="base64">base64</SelectItem>
                        {allowExp && <SelectItem value="exp">exp</SelectItem>}
                      </SelectContent>
                    </Select>
                  </FormItem>
                )}
              />
            <div className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">
              <FormField
                control={form.control}
                name={`${name}.${index}.packet`}
                render={({ field: inputField }) => (
                  <FormItem className="min-w-0 sm:col-span-2">
                    <div className="flex items-center gap-1">
                      <FormLabel className="text-xs">{t('hostsDialog.noise.packet')}</FormLabel>
                      {isExpType && <NoiseExpPacketInfo />}
                    </div>
                    <FormControl>
                      {isArrayType ? (
                        <StringArrayPopoverInput
                          value={Array.isArray(inputField.value) ? inputField.value.map(String) : []}
                          onChange={(next: string[]) => inputField.onChange(next.map(v => { const n = Number(v); return isNaN(n) ? v : n }))}
                          placeholder={t('hostsDialog.noise.packet')}
                          addPlaceholder={t('arrayInput.addPlaceholder')}
                          addButtonLabel={t('arrayInput.addButton')}
                          itemsLabel={t('arrayInput.items')}
                          emptyMessage={t('arrayInput.noItems')}
                          duplicateErrorMessage={t('arrayInput.duplicateError')}
                          clickToEditTitle={t('arrayInput.clickToEdit')}
                          editItemTitle={t('arrayInput.editItem')}
                          removeItemTitle={t('arrayInput.removeItem')}
                          saveEditTitle={t('arrayInput.saveEdit')}
                          cancelEditTitle={t('arrayInput.cancelEdit')}
                          className="min-h-10"
                        />
                      ) : (
                        <Input placeholder={t(packetPlaceholderKey)} {...inputField} value={typeof inputField.value === 'string' ? inputField.value : ''} className="h-10 text-sm" />
                      )}
                    </FormControl>
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name={`${name}.${index}.delay`}
                render={({ field: inputField }) => (
                  <FormItem className="min-w-0">
                    <FormLabel className="text-xs">{t('hostsDialog.noise.delay')}</FormLabel>
                    <FormControl>
                      <Input placeholder={t('hostsDialog.noise.delayPlaceholder')} {...inputField} value={inputField.value || ''} className="h-10 text-sm" />
                    </FormControl>
                  </FormItem>
                )}
              />
              {!isExpType && (
                <>
                  <FormField
                    control={form.control}
                    name={`${name}.${index}.rand`}
                    render={({ field: inputField }) => (
                      <FormItem className="min-w-0">
                        <FormLabel className="text-xs">{t('hostsDialog.noise.rand')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.noiseRandPlaceholder')} {...inputField} value={inputField.value || ''} className="h-10 text-sm" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                  <FormField
                    control={form.control}
                    name={`${name}.${index}.randRange`}
                    render={({ field: inputField }) => (
                      <FormItem className="min-w-0">
                        <FormLabel className="text-xs">{t('hostsDialog.finalmask.noiseRandRange')}</FormLabel>
                        <FormControl>
                          <Input placeholder={t('hostsDialog.finalmask.noiseRandRangePlaceholder')} {...inputField} value={inputField.value || ''} className="h-10 text-sm" />
                        </FormControl>
                      </FormItem>
                    )}
                  />
                </>
              )}
            </div>
            {isExpType && <p className="text-muted-foreground text-xs leading-relaxed">{t('hostsDialog.finalmask.noiseExpVersionHint')}</p>}
          </div>
          )
        })}

        {fields.length === 0 && <div className="text-muted-foreground py-4 text-center text-xs">{t('hostsDialog.noise.noNoiseSettings', { defaultValue: 'No noise items' })}</div>}
      </div>
    </div>
  )
}

export interface XrayStreamFinalmaskAccordionProps {
  accordionItemClassName: string
  value: Record<string, any> | undefined
  onChange: (next: Record<string, any> | undefined) => void
  t: (key: string, opts?: Record<string, unknown>) => string
}

export function XrayStreamFinalmaskInboundAccordion({ accordionItemClassName, value, onChange, t }: XrayStreamFinalmaskAccordionProps) {
  const enabled = value !== undefined && value !== null
  const configured = hasFinalmaskContent(value)

  return (
    <Accordion type="single" collapsible className="mt-0! sm:col-span-2">
      <AccordionItem value="finalmask" className={accordionItemClassName}>
        <AccordionTrigger>
          <div className="flex items-center gap-2">
            <SlidersHorizontal className="text-muted-foreground h-3.5 w-3.5 shrink-0" aria-hidden />
            <span>{t('hostsDialog.finalmask.title', { defaultValue: 'FinalMask Settings' })}</span>
            {configured && <span className="bg-muted text-muted-foreground rounded px-1.5 py-0.5 text-[10px] font-medium">{t('enabled', { defaultValue: 'on' })}</span>}
          </div>
        </AccordionTrigger>
        <AccordionContent className="space-y-4 pt-0 pb-3">
          <div className="flex items-center justify-between gap-3 rounded-md border p-3">
            <div className="min-w-0 space-y-1">
              <p className="text-xs font-medium">{t('enabled', { defaultValue: 'Enabled' })}</p>
            </div>
            <Switch
              checked={enabled}
              onCheckedChange={checked => {
                onChange(checked ? { tcp: [], udp: [], quicParams: {} } : undefined)
              }}
            />
          </div>
          {enabled && <XrayStreamFinalmaskFields value={value} onChange={onChange} t={t} allowServerOnlyMasks allowClientOnlyMasks={false} />}
        </AccordionContent>
      </AccordionItem>
    </Accordion>
  )
}
