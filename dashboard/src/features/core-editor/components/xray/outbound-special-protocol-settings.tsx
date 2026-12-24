import { Accordion, AccordionContent, AccordionItem, AccordionTrigger } from '@/components/ui/accordion'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { StringArrayPopoverInput } from '@/components/common/string-array-popover-input'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import { Textarea } from '@/components/ui/textarea'
import { MasqueSettingsFields } from '@/features/core-editor/components/xray/masque-settings-fields'
import { normalizeSettingsFromEditor, stripEmptyStreamSettingsFromRecord } from '@/features/core-editor/kit/outbound-editor-json'
import { isPlainObject, type StreamFieldIssue } from '@/features/core-editor/kit/stream-form-fields'
import {
  applyWireguardKernelTunChoice,
  applyWireguardOutboundReservedInput,
  WIREGUARD_OUTBOUND_LEGACY_FIELDS,
  wireguardKernelTunChoice,
  type WireguardKernelTunChoice,
  wireguardOutboundIssueMessage,
  wireguardOutboundSettingsIssues,
} from '@/features/core-editor/kit/wireguard-outbound-settings'
import { formatWireguardReserved, parseWireguardReservedInput, wireguardReservedBytes, wireguardReservedInputMatches } from '@/features/core-editor/kit/wireguard-xray-fields'
import { useCoreEditorStore } from '@/features/core-editor/state/core-editor-store'
import type { Outbound } from '@pasarguard/xray-config-kit'
import type { TFunction } from 'i18next'
import { AlertTriangle, Globe2, ListOrdered, Plus, Radio, Scissors, Trash2 } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'

type PatchOutbound = (next: Outbound) => void
type ReportInvalidInputs = (fields: readonly string[]) => void

const noop = () => {}

/** Same item chrome as `OutboundStreamSettingsAccordion` / mux in `xray-outbounds-section`. */
const OUTBOUND_SUBACCORDION_ITEM_CLASS = 'rounded-sm border px-4 [&_[data-state=closed]]:no-underline [&_[data-state=open]]:no-underline'

function readSettings(ob: Outbound): Record<string, unknown> {
  return ((ob as { settings?: Record<string, unknown> }).settings ?? {}) as Record<string, unknown>
}

function commitSettings(ob: Outbound, nextSettings: Record<string, unknown>, patchOutbound: PatchOutbound) {
  const normalized = normalizeSettingsFromEditor(ob.protocol, nextSettings)
  patchOutbound({ ...(ob as object), settings: normalized } as Outbound)
}

const FREEDOM_DOMAIN_STRATEGIES = ['AsIs', 'UseIP', 'UseIPv6v4', 'UseIPv6', 'UseIPv4v6', 'UseIPv4', 'ForceIP', 'ForceIPv6v4', 'ForceIPv6', 'ForceIPv4v6', 'ForceIPv4'] as const

type NoiseRow = { type: string; packet: string; delay: string }
type FinalRuleRow = {
  action: 'allow' | 'block'
  network: string
  port: string
  ipText: string
  blockDelay: string
  logLevel?: string
  reply?: string
  customResponseData?: string
  extra?: Record<string, unknown>
}

function parseNoiseRows(settings: Record<string, unknown>): NoiseRow[] {
  const raw = settings.noises
  if (!Array.isArray(raw) || raw.length === 0) return []
  return raw.map((item): NoiseRow => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return { type: 'rand', packet: '', delay: '' }
    const o = item as Record<string, unknown>
    return {
      type: typeof o.type === 'string' ? o.type : 'rand',
      packet: o.packet != null ? String(o.packet) : '',
      delay: o.delay != null ? String(o.delay) : '',
    }
  })
}

function parseFinalRuleRows(settings: Record<string, unknown>): FinalRuleRow[] {
  const raw = settings.firewall ?? settings.finalRules
  if (!Array.isArray(raw) || raw.length === 0) return []
  return raw.map((item): FinalRuleRow => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      return { action: 'block', network: '', port: '', ipText: '', blockDelay: '' }
    }
    const o = item as Record<string, unknown>
    const reply = (o.reply ?? {}) as Record<string, unknown>
    const extra = { ...o }
    for (const key of ['action', 'network', 'port', 'ip', 'delay', 'blockDelay', 'logLevel', 'reply']) delete extra[key]
    const ip = o.ip
    let ipText = ''
    if (typeof ip === 'string') ipText = ip
    if (Array.isArray(ip)) ipText = ip.map(x => String(x)).join('\n')
    return {
      action: o.action === 'allow' ? 'allow' : 'block',
      network: typeof o.network === 'string' ? o.network : Array.isArray(o.network) ? o.network.join(',') : '',
      port: o.port != null ? String(o.port) : '',
      ipText,
      blockDelay: String(o.delay ?? o.blockDelay ?? ''),
      extra,
      logLevel: String(o.logLevel ?? ''),
      reply: String(reply.type ?? ''),
      customResponseData: String(reply.customResponseData ?? ''),
    }
  })
}

function buildIpArray(ipText: string): string[] | undefined {
  const lines = ipText
    .split(/[\n,]+/)
    .map(s => s.trim())
    .filter(Boolean)
  return lines.length > 0 ? lines : undefined
}

function pruneFreedomSettings(s: Record<string, unknown>): Record<string, unknown> {
  const out = { ...s }

  const frag = out.fragment
  if (frag && typeof frag === 'object' && !Array.isArray(frag)) {
    const f = frag as Record<string, unknown>
    const packets = String(f.packets ?? '').trim()
    const length = String(f.length ?? '').trim()
    const interval = String(f.interval ?? '').trim()
    if (!packets && !length && !interval) delete out.fragment
    else {
      const nf: Record<string, unknown> = {}
      if (packets) nf.packets = packets
      if (length) nf.length = length
      if (interval) nf.interval = interval
      out.fragment = nf
    }
  }

  if (Array.isArray(out.noises) && out.noises.length === 0) delete out.noises

  if (Array.isArray(out.firewall)) {
    const cleaned = (out.firewall as unknown[]).filter(r => r && typeof r === 'object' && !Array.isArray(r) && Object.keys(r as object).length > 0)
    if (cleaned.length === 0) delete out.firewall
    else out.firewall = cleaned
  }

  if (out.redirect !== undefined && String(out.redirect).trim() === '') delete out.redirect

  if (out.userLevel === '' || out.userLevel === undefined || out.userLevel === null) delete out.userLevel
  else if (typeof out.userLevel === 'string' && out.userLevel.trim() === '') delete out.userLevel

  if (out.proxyProtocol === 0 || out.proxyProtocol === '0') delete out.proxyProtocol

  // Keep explicit `domainStrategy` (including `AsIs`); only drop empty / unset values.
  if (out.domainStrategy === '' || out.domainStrategy === undefined || out.domainStrategy === null) {
    delete out.domainStrategy
  }

  return out
}

function OutboundFreedomSettings({ ob, patchOutbound, t }: { ob: Outbound; patchOutbound: PatchOutbound; t: TFunction }) {
  const s = readSettings(ob)
  const domainStrategy = (typeof s.domainStrategy === 'string' && s.domainStrategy ? s.domainStrategy : 'AsIs') as (typeof FREEDOM_DOMAIN_STRATEGIES)[number]
  const redirect = typeof s.redirect === 'string' ? s.redirect : ''
  const userLevel = s.userLevel !== undefined && s.userLevel !== null ? String(s.userLevel) : ''

  const frag = (s.fragment && typeof s.fragment === 'object' && !Array.isArray(s.fragment) ? s.fragment : {}) as Record<string, unknown>
  const fragPackets = String(frag.packets ?? '')
  const fragLength = String(frag.length ?? '')
  const fragInterval = String(frag.interval ?? '')

  const [noiseRows, setNoiseRows] = useState<NoiseRow[]>(() => parseNoiseRows(s))
  const [ruleRows, setRuleRows] = useState<FinalRuleRow[]>(() => parseFinalRuleRows(s))

  useEffect(() => {
    setNoiseRows(parseNoiseRows(readSettings(ob)))
    setRuleRows(parseFinalRuleRows(readSettings(ob)))
  }, [ob])

  const commitFreedom = (next: Record<string, unknown>) => {
    commitSettings(ob, pruneFreedomSettings(next), patchOutbound)
  }

  const syncNoisesAndRules = (nr: NoiseRow[], rr: FinalRuleRow[]) => {
    const base = readSettings(ob)
    const noises = nr
      .map(row => {
        const type = row.type.trim() || 'rand'
        const packet = row.packet.trim()
        const delay = row.delay.trim()
        if (!packet && !delay) return null
        const o: Record<string, unknown> = { type }
        if (packet) o.packet = packet
        if (delay) o.delay = delay
        return o
      })
      .filter(Boolean) as Record<string, unknown>[]

    const firewall = rr.map(row => {
      const o: Record<string, unknown> = { ...row.extra, action: row.action }
      const net = row.network.trim()
      if (net)
        o.network = net.includes(',')
          ? net
              .split(',')
              .map(x => x.trim())
              .filter(Boolean)
          : net
      if (row.port.trim()) o.port = row.port.trim()
      const ips = buildIpArray(row.ipText)
      if (ips) o.ip = ips
      if (row.action === 'block') {
        if (row.blockDelay.trim()) o.delay = row.blockDelay.trim()
        if (row.logLevel) o.logLevel = row.logLevel
        if (row.reply) o.reply = { type: row.reply, ...(row.reply === 'custom' ? { customResponseData: row.customResponseData ?? '' } : {}) }
      }
      return o
    })

    const next = { ...base }
    if (noises.length > 0) next.noises = noises
    else delete next.noises
    delete next.finalRules
    if (firewall.length > 0) next.firewall = firewall
    else delete next.firewall
    commitFreedom(next)
  }

  const hasFragmentPopulated = Boolean(fragPackets.trim() || fragLength.trim() || fragInterval.trim())
  const hasNoisePopulated = noiseRows.some(row => row.packet.trim() || row.delay.trim())
  const showFragmentNoiseDeprecatedWarning = hasFragmentPopulated || hasNoisePopulated

  return (
    <div className="flex flex-col gap-4">
      <p className="text-muted-foreground text-xs">
        {t('coreEditor.outbound.freedom.blurb', {
          defaultValue: 'Freedom forwards traffic as-is. Fragment, noises, and final rules are optional; use JSON tab for edge cases.',
        })}
      </p>

      {showFragmentNoiseDeprecatedWarning && (
        <Alert className="border-amber-500/40 bg-amber-500/10 text-amber-900 dark:text-amber-100">
          <AlertTriangle className="h-4 w-4 text-amber-600 dark:text-amber-400" />
          <AlertDescription className="text-xs sm:text-sm">
            {t('coreEditor.outbound.freedom.fragmentNoiseDeprecated', {
              defaultValue: '`noise` and `fragment` are being removed in newer versions — use `finalMask` instead.',
            })}
          </AlertDescription>
        </Alert>
      )}

      <div className="grid w-full gap-4 sm:grid-cols-2">
        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.freedom.domainStrategy', { defaultValue: 'Domain strategy' })}</Label>
          <Select
            dir="ltr"
            value={domainStrategy}
            onValueChange={v => {
              const cur = readSettings(ob)
              const next = { ...cur }
              next.domainStrategy = v
              commitFreedom(next)
            }}
          >
            <SelectTrigger className="h-10 w-full min-w-0" dir="ltr">
              <SelectValue />
            </SelectTrigger>
            <SelectContent dir="ltr">
              {FREEDOM_DOMAIN_STRATEGIES.map(ds => (
                <SelectItem key={ds} value={ds}>
                  {ds}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2 sm:col-span-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.freedom.redirect', { defaultValue: 'Redirect' })}</Label>
          <Input
            dir="ltr"
            className="h-10 w-full min-w-0 text-xs"
            placeholder="127.0.0.1:3366 or :443"
            value={redirect}
            onChange={e => {
              const v = e.target.value
              const cur = readSettings(ob)
              const next = { ...cur }
              if (!v.trim()) delete next.redirect
              else next.redirect = v
              commitFreedom(next)
            }}
          />
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2 sm:col-span-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.freedom.userLevel', { defaultValue: 'User level' })}</Label>
          <Input
            type="number"
            dir="ltr"
            className="h-10 w-full min-w-0"
            placeholder="0"
            value={userLevel}
            onChange={e => {
              const v = e.target.value
              const cur = readSettings(ob)
              const next = { ...cur }
              if (v === '') delete next.userLevel
              else {
                const n = Number(v)
                next.userLevel = Number.isFinite(n) ? n : v
              }
              commitFreedom(next)
            }}
          />
        </div>
      </div>

      <Accordion type="multiple" className="!mt-0 flex w-full flex-col gap-y-3">
        <AccordionItem value="fragment" className={OUTBOUND_SUBACCORDION_ITEM_CLASS}>
          <AccordionTrigger>
            <div className="flex flex-wrap items-center gap-2">
              <Scissors className="text-muted-foreground h-4 w-4 shrink-0" aria-hidden />
              <span>{t('coreEditor.outbound.freedom.fragmentTitle', { defaultValue: 'TCP fragment' })}</span>
            </div>
          </AccordionTrigger>
          <AccordionContent className="space-y-3 px-2 pb-4">
            <div className="grid gap-3 sm:grid-cols-3">
              <div className="flex flex-col gap-1.5">
                <Label className="text-muted-foreground text-xs">{t('coreEditor.outbound.freedom.fragmentPackets', { defaultValue: 'Packets' })}</Label>
                <Input
                  dir="ltr"
                  className="h-9 text-xs"
                  placeholder="tlshello"
                  value={fragPackets}
                  onChange={e => {
                    const v = e.target.value
                    const cur = readSettings(ob)
                    const next = { ...cur }
                    const f = {
                      ...(typeof next.fragment === 'object' && next.fragment && !Array.isArray(next.fragment) ? (next.fragment as object) : {}),
                    } as Record<string, unknown>
                    if (!v.trim() && !String(f.length ?? '').trim() && !String(f.interval ?? '').trim()) delete next.fragment
                    else {
                      f.packets = v || undefined
                      next.fragment = f
                    }
                    commitFreedom(next)
                  }}
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label className="text-muted-foreground text-xs">{t('coreEditor.outbound.freedom.fragmentLength', { defaultValue: 'Length (bytes)' })}</Label>
                <Input
                  dir="ltr"
                  className="h-9 text-xs"
                  placeholder="100-200"
                  value={fragLength}
                  onChange={e => {
                    const v = e.target.value
                    const cur = readSettings(ob)
                    const next = { ...cur }
                    const prev = (typeof next.fragment === 'object' && next.fragment && !Array.isArray(next.fragment) ? next.fragment : {}) as Record<string, unknown>
                    const f = { ...prev, length: v || undefined } as Record<string, unknown>
                    if (!String(f.packets ?? '').trim() && !v.trim() && !String(f.interval ?? '').trim()) delete next.fragment
                    else next.fragment = f
                    commitFreedom(next)
                  }}
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label className="text-muted-foreground text-xs">{t('coreEditor.outbound.freedom.fragmentInterval', { defaultValue: 'Interval (ms)' })}</Label>
                <Input
                  dir="ltr"
                  className="h-9 text-xs"
                  placeholder="10-20"
                  value={fragInterval}
                  onChange={e => {
                    const v = e.target.value
                    const cur = readSettings(ob)
                    const next = { ...cur }
                    const prev = (typeof next.fragment === 'object' && next.fragment && !Array.isArray(next.fragment) ? next.fragment : {}) as Record<string, unknown>
                    const f = { ...prev, interval: v || undefined } as Record<string, unknown>
                    if (!String(f.packets ?? '').trim() && !String(f.length ?? '').trim() && !v.trim()) delete next.fragment
                    else next.fragment = f
                    commitFreedom(next)
                  }}
                />
              </div>
            </div>
          </AccordionContent>
        </AccordionItem>

        <AccordionItem value="noises" className={OUTBOUND_SUBACCORDION_ITEM_CLASS}>
          <AccordionTrigger>
            <div className="flex flex-wrap items-center gap-2">
              <Radio className="text-muted-foreground h-4 w-4 shrink-0" aria-hidden />
              <span>{t('coreEditor.outbound.freedom.noisesTitle', { defaultValue: 'UDP noises' })}</span>
            </div>
          </AccordionTrigger>
          <AccordionContent className="space-y-4 px-2 pb-4">
            {noiseRows.map((row, i) => (
              <div key={i} className="border-border bg-muted/15 rounded-lg border p-4 shadow-sm">
                <div className="mb-3 flex items-center justify-between gap-2">
                  <span className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.noiseRowLabel', { index: i + 1, defaultValue: 'Noise {{index}}' })}</span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="text-muted-foreground hover:text-destructive h-8 w-8 shrink-0"
                    aria-label={t('coreEditor.outbound.freedom.removeNoise', { defaultValue: 'Remove noise' })}
                    onClick={() => {
                      const nr = noiseRows.filter((_, j) => j !== i)
                      setNoiseRows(nr)
                      syncNoisesAndRules(nr, ruleRows)
                    }}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                </div>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-12 sm:items-end">
                  <div className="flex flex-col gap-1.5 sm:col-span-3">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.noiseType', { defaultValue: 'Type' })}</Label>
                    <Select
                      dir="ltr"
                      value={row.type || 'rand'}
                      onValueChange={v => {
                        const nr = noiseRows.map((x, j) => (j === i ? { ...x, type: v } : x))
                        setNoiseRows(nr)
                        syncNoisesAndRules(nr, ruleRows)
                      }}
                    >
                      <SelectTrigger className="h-10" dir="ltr">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent dir="ltr">
                        <SelectItem value="rand">rand</SelectItem>
                        <SelectItem value="str">str</SelectItem>
                        <SelectItem value="base64">base64</SelectItem>
                        <SelectItem value="hex">hex</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="flex min-w-0 flex-col gap-1.5 sm:col-span-6">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.noisePacket', { defaultValue: 'Packet' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-10 text-xs"
                      placeholder={t('coreEditor.outbound.freedom.noisePacketHint', {
                        defaultValue: 'Length, text, base64, or hex (see docs)',
                      })}
                      value={row.packet}
                      onChange={e => {
                        const v = e.target.value
                        const nr = noiseRows.map((x, j) => (j === i ? { ...x, packet: v } : x))
                        setNoiseRows(nr)
                        syncNoisesAndRules(nr, ruleRows)
                      }}
                    />
                  </div>
                  <div className="flex flex-col gap-1.5 sm:col-span-3">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.noiseDelay', { defaultValue: 'Delay (ms)' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-10 text-xs"
                      placeholder="10-16"
                      value={row.delay}
                      onChange={e => {
                        const v = e.target.value
                        const nr = noiseRows.map((x, j) => (j === i ? { ...x, delay: v } : x))
                        setNoiseRows(nr)
                        syncNoisesAndRules(nr, ruleRows)
                      }}
                    />
                  </div>
                </div>
              </div>
            ))}
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="w-full gap-1.5"
              onClick={() => {
                const nr = [...noiseRows, { type: 'rand', packet: '', delay: '' }]
                setNoiseRows(nr)
              }}
            >
              <Plus className="h-4 w-4" />
              {t('coreEditor.outbound.freedom.addNoise', { defaultValue: 'Add noise' })}
            </Button>
          </AccordionContent>
        </AccordionItem>

        <AccordionItem value="finalRules" className={OUTBOUND_SUBACCORDION_ITEM_CLASS}>
          <AccordionTrigger>
            <div className="flex flex-wrap items-center gap-2">
              <ListOrdered className="text-muted-foreground h-4 w-4 shrink-0" aria-hidden />
              <span>{t('coreEditor.outbound.freedom.finalRulesTitle', { defaultValue: 'Firewall' })}</span>
            </div>
          </AccordionTrigger>
          <AccordionContent className="space-y-4 px-2 pb-4">
            <p className="text-muted-foreground text-xs leading-relaxed">
              {t('coreEditor.outbound.freedom.finalRulesHint', {
                defaultValue: 'Rules are matched in order (AND across fields). IP list: one CIDR or geoip tag per line.',
              })}
            </p>
            {ruleRows.map((row, i) => (
              <div key={i} className="border-border bg-muted/15 rounded-lg border p-4 shadow-sm">
                <div className="mb-3 flex items-center justify-between gap-2">
                  <span className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.ruleRowLabel', { index: i + 1, defaultValue: 'Rule {{index}}' })}</span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="text-muted-foreground hover:text-destructive h-8 w-8 shrink-0"
                    aria-label={t('coreEditor.outbound.freedom.removeRule', { defaultValue: 'Remove rule' })}
                    onClick={() => {
                      const rr = ruleRows.filter((_, j) => j !== i)
                      setRuleRows(rr)
                      syncNoisesAndRules(noiseRows, rr)
                    }}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <div className="flex min-w-0 flex-col gap-1.5">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.ruleAction', { defaultValue: 'Action' })}</Label>
                    <Select
                      dir="ltr"
                      value={row.action}
                      onValueChange={v => {
                        const rr = ruleRows.map((x, j) => (j === i ? { ...x, action: v as 'allow' | 'block' } : x))
                        setRuleRows(rr)
                        syncNoisesAndRules(noiseRows, rr)
                      }}
                    >
                      <SelectTrigger className="h-10" dir="ltr">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent dir="ltr">
                        <SelectItem value="allow">allow</SelectItem>
                        <SelectItem value="block">block</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="flex min-w-0 flex-col gap-1.5">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.ruleNetwork', { defaultValue: 'Network' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-10 w-full min-w-0 text-xs"
                      placeholder="tcp, udp, tcp,udp"
                      value={row.network}
                      onChange={e => {
                        const v = e.target.value
                        const rr = ruleRows.map((x, j) => (j === i ? { ...x, network: v } : x))
                        setRuleRows(rr)
                        syncNoisesAndRules(noiseRows, rr)
                      }}
                    />
                  </div>
                  <div className="flex min-w-0 flex-col gap-1.5">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.rulePort', { defaultValue: 'Port' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-10 w-full min-w-0 text-xs"
                      placeholder="22, 443"
                      value={row.port}
                      onChange={e => {
                        const v = e.target.value
                        const rr = ruleRows.map((x, j) => (j === i ? { ...x, port: v } : x))
                        setRuleRows(rr)
                        syncNoisesAndRules(noiseRows, rr)
                      }}
                    />
                  </div>
                  <div className="flex min-w-0 flex-col gap-1.5">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.ruleBlockDelay', { defaultValue: 'Block delay (s)' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-10 w-full min-w-0 text-xs"
                      placeholder="30 or 30-90"
                      disabled={row.action !== 'block'}
                      value={row.blockDelay}
                      onChange={e => {
                        const v = e.target.value
                        const rr = ruleRows.map((x, j) => (j === i ? { ...x, blockDelay: v } : x))
                        setRuleRows(rr)
                        syncNoisesAndRules(noiseRows, rr)
                      }}
                    />
                  </div>
                </div>

                {row.action === 'block' && (
                  <div className="mt-3 grid gap-3 sm:grid-cols-2">
                    {(['logLevel', 'reply'] as const).map(key => (
                      <label key={key} className="grid gap-1 text-xs">
                        {key === 'reply' ? t('coreEditor.outbound.freedom.reply') : 'logLevel'}
                        <Select
                          value={row[key] || '__default'}
                          onValueChange={value => {
                            const rr = ruleRows.map((item, j) => (i === j ? { ...item, [key]: value === '__default' ? '' : value } : item))
                            setRuleRows(rr)
                            syncNoisesAndRules(noiseRows, rr)
                          }}
                        >
                          <SelectTrigger>
                            <SelectValue />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="__default">{t('default', { defaultValue: 'Default' })}</SelectItem>
                            {(key === 'reply' ? ['none', 'http', 'custom'] : ['none', 'debug', 'info', 'warning', 'error']).map(v => (
                              <SelectItem key={v} value={v}>
                                {v}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      </label>
                    ))}
                    {row.reply === 'custom' && (
                      <Input
                        dir="ltr"
                        placeholder="customResponseData (Base64)"
                        value={row.customResponseData ?? ''}
                        onChange={e => {
                          const rr = ruleRows.map((item, j) => (i === j ? { ...item, customResponseData: e.target.value } : item))
                          setRuleRows(rr)
                          syncNoisesAndRules(noiseRows, rr)
                        }}
                      />
                    )}
                  </div>
                )}
                <div className="mt-3 flex flex-col gap-1.5">
                  <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.freedom.ruleIpList', { defaultValue: 'IP / CIDR / geoip' })}</Label>
                  <Textarea
                    dir="ltr"
                    className="min-h-[72px] resize-y text-xs"
                    placeholder={'10.0.0.0/8\ngeoip:cn'}
                    value={row.ipText}
                    onChange={e => {
                      const v = e.target.value
                      const rr = ruleRows.map((x, j) => (j === i ? { ...x, ipText: v } : x))
                      setRuleRows(rr)
                      syncNoisesAndRules(noiseRows, rr)
                    }}
                  />
                </div>
              </div>
            ))}
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="w-full gap-1.5"
              onClick={() => {
                const rr = [...ruleRows, { action: 'block' as const, network: '', port: '', ipText: '', blockDelay: '' }]
                setRuleRows(rr)
                syncNoisesAndRules(noiseRows, rr)
              }}
            >
              <Plus className="h-4 w-4" />
              {t('coreEditor.outbound.freedom.addRule', { defaultValue: 'Add rule' })}
            </Button>
          </AccordionContent>
        </AccordionItem>
      </Accordion>
    </div>
  )
}

type DnsRuleRow = { action: string; qtype: string; domainText: string }
type WireGuardPeerRow = {
  publicKey: string
  preSharedKey?: string
  endpoint?: string
  keepAlive?: number | string
  allowedIPs: string[]
}

const DNS_ACTIONS = ['direct', 'hijack', 'drop', 'reject'] as const

function parseDnsRuleRows(settings: Record<string, unknown>): DnsRuleRow[] {
  const raw = settings.rules
  if (!Array.isArray(raw) || raw.length === 0) return []
  return raw.map((item): DnsRuleRow => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      return { action: 'hijack', qtype: '', domainText: '' }
    }
    const o = item as Record<string, unknown>
    const dom = o.domain
    let domainText = ''
    if (Array.isArray(dom)) domainText = dom.map(x => String(x)).join('\n')
    const q = o.qtype
    const qtype = q === undefined || q === null ? '' : String(q)
    const act = o.action
    const action = typeof act === 'string' && (DNS_ACTIONS as readonly string[]).includes(act) ? act : 'hijack'
    return { action, qtype, domainText }
  })
}

function buildDnsRuleObject(row: DnsRuleRow): Record<string, unknown> | null {
  const action = row.action.trim()
  if (!action) return null
  const o: Record<string, unknown> = { action }
  const qt = row.qtype.trim()
  if (qt) {
    if (/^\d+$/.test(qt)) o.qtype = Number(qt)
    else o.qtype = qt
  }
  const domains = row.domainText
    .split(/[\n,]+/)
    .map(s => s.trim())
    .filter(Boolean)
  if (domains.length > 0) o.domain = domains
  return o
}

function OutboundDnsSettings({ ob, patchOutbound, t }: { ob: Outbound; patchOutbound: PatchOutbound; t: TFunction }) {
  const s = readSettings(ob)
  /** Xray `DNSOutboundConfig` uses `network` / `address` / `port` (not `rewrite*`). Accept legacy keys when reading. */
  const networkRaw = s.network ?? s.rewriteNetwork
  const networkSelect =
    networkRaw === 'tcp' || networkRaw === 'udp'
      ? networkRaw
      : Array.isArray(networkRaw) && networkRaw.length > 0 && (networkRaw[0] === 'tcp' || networkRaw[0] === 'udp')
        ? String(networkRaw[0])
        : '__preserve__'
  const addrRaw = s.address ?? s.rewriteAddress
  const dnsAddress = typeof addrRaw === 'string' ? addrRaw : ''
  const dnsPort = s.port ?? s.rewritePort
  const dnsPortStr = dnsPort !== undefined && dnsPort !== null ? String(dnsPort) : ''
  const userLevel = s.userLevel !== undefined && s.userLevel !== null ? String(s.userLevel) : ''

  const [ruleRows, setRuleRows] = useState<DnsRuleRow[]>(() => parseDnsRuleRows(s))

  useEffect(() => {
    setRuleRows(parseDnsRuleRows(readSettings(ob)))
  }, [ob])

  const commitDns = (next: Record<string, unknown>) => {
    commitSettings(ob, next, patchOutbound)
  }

  const syncDnsRules = (rr: DnsRuleRow[]) => {
    const base = readSettings(ob)
    const rules = rr.map(buildDnsRuleObject).filter(Boolean) as Record<string, unknown>[]
    const next = { ...base }
    if (rules.length > 0) next.rules = rules
    else delete next.rules
    commitDns(next)
  }

  return (
    <div className="flex flex-col gap-4">
      <p className="text-muted-foreground text-xs">
        {t('coreEditor.outbound.dns.blurb', {
          defaultValue: 'DNS outbound handles plaintext DNS from routing (e.g. TUN / transparent / dokodemo). Optional rewrites and ordered rules; see Xray docs for full syntax.',
        })}
      </p>

      <div className="grid w-full gap-4 sm:grid-cols-2">
        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.dns.rewriteNetwork', { defaultValue: 'Rewrite transport' })}</Label>
          <Select
            dir="ltr"
            value={networkSelect}
            onValueChange={v => {
              const cur = readSettings(ob)
              const next = { ...cur }
              delete next.rewriteNetwork
              if (v === '__preserve__') delete next.network
              else next.network = v
              commitDns(next)
            }}
          >
            <SelectTrigger className="h-10 w-full min-w-0" dir="ltr">
              <SelectValue />
            </SelectTrigger>
            <SelectContent dir="ltr">
              <SelectItem value="__preserve__">{t('coreEditor.outbound.dns.rewriteNetworkPreserve', { defaultValue: 'Keep original' })}</SelectItem>
              <SelectItem value="tcp">tcp</SelectItem>
              <SelectItem value="udp">udp</SelectItem>
            </SelectContent>
          </Select>
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.dns.userLevel', { defaultValue: 'User level' })}</Label>
          <Input
            type="number"
            dir="ltr"
            className="h-10 w-full min-w-0"
            placeholder="0"
            value={userLevel}
            onChange={e => {
              const v = e.target.value
              const cur = readSettings(ob)
              const next = { ...cur }
              if (v === '') delete next.userLevel
              else {
                const n = Number(v)
                next.userLevel = Number.isFinite(n) ? n : v
              }
              commitDns(next)
            }}
          />
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2 sm:col-span-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.dns.rewriteAddress', { defaultValue: 'Rewrite address' })}</Label>
          <Input
            dir="ltr"
            className="h-10 w-full min-w-0 text-xs"
            placeholder="1.1.1.1"
            value={dnsAddress}
            onChange={e => {
              const v = e.target.value
              const cur = readSettings(ob)
              const next = { ...cur }
              delete next.rewriteAddress
              if (!v.trim()) delete next.address
              else next.address = v
              commitDns(next)
            }}
          />
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2 sm:col-span-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.dns.rewritePort', { defaultValue: 'Rewrite port' })}</Label>
          <Input
            dir="ltr"
            className="h-10 w-full min-w-0 text-xs"
            placeholder="53"
            value={dnsPortStr}
            onChange={e => {
              const v = e.target.value.trim()
              const cur = readSettings(ob)
              const next = { ...cur }
              delete next.rewritePort
              if (v === '') delete next.port
              else {
                const n = Number(v)
                next.port = Number.isFinite(n) ? n : v
              }
              commitDns(next)
            }}
          />
        </div>
      </div>

      <Accordion type="multiple" className="!mt-0 flex w-full flex-col gap-y-3">
        <AccordionItem value="dns-rules" className={OUTBOUND_SUBACCORDION_ITEM_CLASS}>
          <AccordionTrigger>
            <div className="flex flex-wrap items-center gap-2">
              <Globe2 className="text-muted-foreground h-4 w-4 shrink-0" aria-hidden />
              <span>{t('coreEditor.outbound.dns.rulesTitle', { defaultValue: 'DNS rules' })}</span>
            </div>
          </AccordionTrigger>
          <AccordionContent className="space-y-4 px-2 pb-4">
            <p className="text-muted-foreground text-xs leading-relaxed">
              {t('coreEditor.outbound.dns.rulesHint', {
                defaultValue: 'Conditions combine with AND. Domain: same syntax as routing (one per line). Qtype: number, range string, or comma list.',
              })}
            </p>
            {ruleRows.map((row, i) => (
              <div key={i} className="border-border bg-muted/15 rounded-lg border p-4 shadow-sm">
                <div className="mb-3 flex items-center justify-between gap-2">
                  <span className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.dns.ruleRowLabel', { index: i + 1, defaultValue: 'Rule {{index}}' })}</span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="text-muted-foreground hover:text-destructive h-8 w-8 shrink-0"
                    aria-label={t('coreEditor.outbound.dns.removeRule', { defaultValue: 'Remove rule' })}
                    onClick={() => {
                      const rr = ruleRows.filter((_, j) => j !== i)
                      setRuleRows(rr)
                      syncDnsRules(rr)
                    }}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                </div>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="flex min-w-0 flex-col gap-1.5">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.dns.ruleAction', { defaultValue: 'Action' })}</Label>
                    <Select
                      dir="ltr"
                      value={row.action}
                      onValueChange={v => {
                        const rr = ruleRows.map((x, j) => (j === i ? { ...x, action: v } : x))
                        setRuleRows(rr)
                        syncDnsRules(rr)
                      }}
                    >
                      <SelectTrigger className="h-10 w-full min-w-0" dir="ltr">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent dir="ltr">
                        {DNS_ACTIONS.map(a => (
                          <SelectItem key={a} value={a}>
                            {a}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="flex min-w-0 flex-col gap-1.5">
                    <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.dns.ruleQtype', { defaultValue: 'Qtype' })}</Label>
                    <Input
                      dir="ltr"
                      className="h-10 w-full min-w-0 text-xs"
                      placeholder={t('coreEditor.outbound.dns.qtypePlaceholder', { defaultValue: 'e.g. 1 or 5-10' })}
                      value={row.qtype}
                      onChange={e => {
                        const v = e.target.value
                        const rr = ruleRows.map((x, j) => (j === i ? { ...x, qtype: v } : x))
                        setRuleRows(rr)
                        syncDnsRules(rr)
                      }}
                    />
                  </div>
                </div>
                <div className="mt-3 flex flex-col gap-1.5">
                  <Label className="text-muted-foreground text-xs font-medium">
                    {t('coreEditor.outbound.dns.ruleDomainList', {
                      defaultValue: 'Domain matchers (one per line)',
                    })}
                  </Label>
                  <Textarea
                    dir="ltr"
                    className="min-h-[88px] resize-y text-xs"
                    placeholder={t('coreEditor.outbound.dns.domainPlaceholder', {
                      defaultValue: 'geosite:cn\ndomain:example.com',
                    })}
                    value={row.domainText}
                    onChange={e => {
                      const v = e.target.value
                      const rr = ruleRows.map((x, j) => (j === i ? { ...x, domainText: v } : x))
                      setRuleRows(rr)
                      syncDnsRules(rr)
                    }}
                  />
                </div>
              </div>
            ))}
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="w-full gap-1.5"
              onClick={() => {
                const rr = [...ruleRows, { action: 'hijack', qtype: '', domainText: '' }]
                setRuleRows(rr)
              }}
            >
              <Plus className="h-4 w-4" />
              {t('coreEditor.outbound.dns.addRule', { defaultValue: 'Add rule' })}
            </Button>
          </AccordionContent>
        </AccordionItem>
      </Accordion>
    </div>
  )
}

function OutboundWireGuardSettings({ ob, patchOutbound, t }: { ob: Outbound; patchOutbound: PatchOutbound; t: TFunction }) {
  const s = readSettings(ob)
  const secretKey = typeof s.secretKey === 'string' ? s.secretKey : ''
  const addresses = Array.isArray(s.address) ? s.address.map(v => String(v).trim()).filter(Boolean) : []
  const mtu = s.mtu !== undefined && s.mtu !== null ? String(s.mtu) : ''
  const workers = s.workers !== undefined && s.workers !== null ? String(s.workers) : ''
  const domainStrategy = typeof s.domainStrategy === 'string' && s.domainStrategy.trim() ? s.domainStrategy : '__default__'
  const dnsServers: string[] = Array.isArray(s.remoteDNS)
    ? s.remoteDNS.map(v => String(v).trim()).filter(Boolean)
    : typeof s.remoteDNS === 'string' && s.remoteDNS.trim()
      ? [s.remoteDNS.trim()]
      : typeof s.DNS === 'string' && s.DNS.trim()
        ? [s.DNS.trim()]
        : []
  const dnsIssue = wireguardOutboundSettingsIssues(s).find(issue => issue.field === 'remoteDNS')
  const kernelTunChoice = wireguardKernelTunChoice(s)
  const [reservedText, setReservedText] = useState(() => formatWireguardReserved(s.reserved))

  useEffect(() => {
    const current = readSettings(ob).reserved
    setReservedText(prev => (wireguardReservedInputMatches(prev, current) ? prev : formatWireguardReserved(current)))
  }, [ob])

  // A stored value Xray cannot read (for example the string "1,2,3") blocks Modify even when its text parses.
  const reservedInvalid = !parseWireguardReservedInput(reservedText).ok || wireguardReservedBytes(s.reserved) === null

  const commitWireGuard = (next: Record<string, unknown>) => {
    commitSettings(ob, next, patchOutbound)
  }

  const parseNumberSetting = (value: string): number | undefined => {
    const trimmed = value.trim()
    if (trimmed === '') return undefined
    const n = Number(trimmed)
    return Number.isFinite(n) ? Math.trunc(n) : undefined
  }

  const peers: WireGuardPeerRow[] = Array.isArray(s.peers)
    ? s.peers.map(item => {
        const peer = item && typeof item === 'object' && !Array.isArray(item) ? (item as Record<string, unknown>) : {}
        return {
          publicKey: typeof peer.publicKey === 'string' ? peer.publicKey : '',
          preSharedKey: typeof peer.preSharedKey === 'string' && peer.preSharedKey.trim() !== '' ? peer.preSharedKey : undefined,
          endpoint: typeof peer.endpoint === 'string' && peer.endpoint.trim() !== '' ? peer.endpoint : undefined,
          keepAlive: peer.keepAlive !== undefined && peer.keepAlive !== null ? String(peer.keepAlive) : undefined,
          allowedIPs: Array.isArray(peer.allowedIPs) ? peer.allowedIPs.map(v => String(v).trim()).filter(Boolean) : [],
        }
      })
    : []

  const commitPeers = (nextPeers: WireGuardPeerRow[]) => {
    const next = { ...readSettings(ob) }
    const cleaned = nextPeers.map(peer => {
      const row: Record<string, unknown> = {
        publicKey: peer.publicKey,
      }
      if (peer.preSharedKey && peer.preSharedKey.trim()) row.preSharedKey = peer.preSharedKey
      if (peer.endpoint && peer.endpoint.trim()) row.endpoint = peer.endpoint
      if (peer.keepAlive !== undefined && String(peer.keepAlive).trim() !== '') {
        const n = Number(peer.keepAlive)
        row.keepAlive = Number.isFinite(n) ? Math.trunc(n) : peer.keepAlive
      }
      if (peer.allowedIPs.length > 0) row.allowedIPs = peer.allowedIPs
      return row
    })
    if (cleaned.length > 0) next.peers = cleaned
    else delete next.peers
    commitWireGuard(next)
  }

  return (
    <div className="flex w-full flex-col gap-4">
      <div className="grid w-full gap-4 sm:grid-cols-2">
        <div className="flex w-full min-w-0 flex-col gap-2 sm:col-span-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.secretKey', { defaultValue: 'Secret Key' })}</Label>
          <Input
            type="password"
            autoComplete="new-password"
            dir="ltr"
            className="h-10 w-full min-w-0 text-xs"
            value={secretKey}
            onChange={e => {
              const v = e.target.value.trim()
              const next = { ...readSettings(ob) }
              if (!v) delete next.secretKey
              else next.secretKey = v
              commitWireGuard(next)
            }}
          />
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2 sm:col-span-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.address', { defaultValue: 'Server Address' })}</Label>
          <StringArrayPopoverInput
            value={addresses}
            onChange={nextAddresses => {
              const next = { ...readSettings(ob) }
              if (nextAddresses.length > 0) next.address = nextAddresses
              else delete next.address
              commitWireGuard(next)
            }}
            placeholder="172.16.0.2/32"
            addPlaceholder={t('coreEditor.outbound.wireguard.addressAddPlaceholder', { defaultValue: 'Add address' })}
            addButtonLabel={t('coreEditor.outbound.wireguard.addItem', { defaultValue: 'Add' })}
            itemsLabel={t('coreEditor.outbound.wireguard.addressItems', { defaultValue: 'Addresses' })}
            emptyMessage={t('coreEditor.outbound.wireguard.noAddresses', { defaultValue: 'No address added.' })}
            className="h-10 w-full max-w-none min-w-0"
          />
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.mtu', { defaultValue: 'MTU' })}</Label>
          <Input
            dir="ltr"
            inputMode="numeric"
            className="h-10 w-full min-w-0 text-xs"
            placeholder="1280"
            value={mtu}
            onChange={e => {
              const next = { ...readSettings(ob) }
              const parsed = parseNumberSetting(e.target.value)
              if (parsed === undefined) delete next.mtu
              else next.mtu = parsed
              commitWireGuard(next)
            }}
          />
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.workers', { defaultValue: 'Workers' })}</Label>
          <Input
            dir="ltr"
            inputMode="numeric"
            className="h-10 w-full min-w-0 text-xs"
            placeholder="2"
            value={workers}
            onChange={e => {
              const next = { ...readSettings(ob) }
              const parsed = parseNumberSetting(e.target.value)
              if (parsed === undefined) delete next.workers
              else next.workers = parsed
              commitWireGuard(next)
            }}
          />
          <p className="text-muted-foreground text-xs leading-relaxed">
            {t('coreEditor.outbound.wireguard.legacyFieldHint', {
              ...WIREGUARD_OUTBOUND_LEGACY_FIELDS.workers,
              defaultValue: 'Only Xray {{lastRelease}} and older read this; {{removedIn}} removed it.',
            })}
          </p>
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.reserved', { defaultValue: 'Reserved' })}</Label>
          <Input
            dir="ltr"
            className="h-10 w-full min-w-0 text-xs"
            placeholder="0, 0, 0"
            value={reservedText}
            onChange={e => {
              const text = e.target.value
              setReservedText(text)
              commitWireGuard(applyWireguardOutboundReservedInput(readSettings(ob), text))
            }}
          />
          {reservedInvalid ? (
            <p className="text-destructive text-xs">{wireguardOutboundIssueMessage(t, { field: 'reserved' })}</p>
          ) : (
            <p className="text-muted-foreground text-xs leading-relaxed">
              {t('coreEditor.outbound.wireguard.reservedHint', {
                defaultValue: 'Three bytes from 0 to 255, for example 1, 2, 3 or [1,2,3].',
              })}
            </p>
          )}
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.domainStrategy', { defaultValue: 'Domain Strategy' })}</Label>
          <Select
            dir="ltr"
            value={domainStrategy}
            onValueChange={v => {
              const next = { ...readSettings(ob) }
              if (v === '__default__') delete next.domainStrategy
              else next.domainStrategy = v
              commitWireGuard(next)
            }}
          >
            <SelectTrigger className="h-10 w-full min-w-0" dir="ltr">
              <SelectValue />
            </SelectTrigger>
            <SelectContent dir="ltr">
              <SelectItem value="__default__">{t('coreEditor.outbound.wireguard.default', { defaultValue: 'Default' })}</SelectItem>
              <SelectItem value="ForceIP">ForceIP</SelectItem>
              <SelectItem value="ForceIPv4">ForceIPv4</SelectItem>
              <SelectItem value="ForceIPv6">ForceIPv6</SelectItem>
            </SelectContent>
          </Select>
          <p className="text-muted-foreground text-xs leading-relaxed">
            {t('coreEditor.outbound.wireguard.legacyFieldHint', {
              ...WIREGUARD_OUTBOUND_LEGACY_FIELDS.domainStrategy,
              defaultValue: 'Only Xray {{lastRelease}} and older read this; {{removedIn}} removed it.',
            })}
          </p>
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.dns', { defaultValue: 'DNS' })}</Label>
          <StringArrayPopoverInput
            value={dnsServers}
            onChange={nextDns => {
              const next = { ...readSettings(ob) }
              delete next.DNS
              if (nextDns.length > 0) next.remoteDNS = nextDns
              else delete next.remoteDNS
              commitWireGuard(next)
            }}
            placeholder="1.1.1.1"
            addPlaceholder={t('coreEditor.outbound.wireguard.dnsAddPlaceholder', { defaultValue: 'Add DNS server' })}
            addButtonLabel={t('coreEditor.outbound.wireguard.addItem', { defaultValue: 'Add' })}
            itemsLabel={t('coreEditor.outbound.wireguard.dnsItems', { defaultValue: 'DNS servers' })}
            emptyMessage={t('coreEditor.outbound.wireguard.noDns', { defaultValue: 'No DNS server added.' })}
            className="h-10 w-full max-w-none min-w-0"
          />
          <p className="text-muted-foreground text-xs leading-relaxed">{t('coreEditor.outbound.wireguard.dnsHint', { defaultValue: 'IP addresses only. Read by Xray v26.9.8 and newer.' })}</p>
          {dnsIssue && <p className="text-destructive text-xs">{wireguardOutboundIssueMessage(t, dnsIssue)}</p>}
        </div>

        <div className="flex w-full min-w-0 flex-col gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.kernelMode', { defaultValue: 'Kernel mode' })}</Label>
          <Select dir="ltr" value={kernelTunChoice} onValueChange={v => commitWireGuard(applyWireguardKernelTunChoice(readSettings(ob), v as WireguardKernelTunChoice))}>
            <SelectTrigger className="h-10 w-full min-w-0" dir="ltr">
              <SelectValue />
            </SelectTrigger>
            <SelectContent dir="ltr">
              <SelectItem value="__default__">{t('coreEditor.outbound.wireguard.kernelModeDefault', { defaultValue: 'Default' })}</SelectItem>
              <SelectItem value="kernel">{t('coreEditor.outbound.wireguard.kernelModeKernel', { defaultValue: 'Kernel TUN' })}</SelectItem>
              <SelectItem value="userspace">{t('coreEditor.outbound.wireguard.kernelModeUserspace', { defaultValue: 'Userspace (gVisor)' })}</SelectItem>
            </SelectContent>
          </Select>
          <p className="text-muted-foreground text-xs leading-relaxed">
            {t('coreEditor.outbound.wireguard.kernelModeHint', {
              defaultValue: 'Saved as noKernelTun. Kernel TUN needs Linux and CAP_NET_ADMIN; otherwise Xray uses userspace. Default behaves like Kernel TUN: Xray uses kernel TUN when supported, otherwise userspace.',
            })}
          </p>
        </div>
      </div>

      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs font-medium">{t('coreEditor.outbound.wireguard.peers', { defaultValue: 'Peers' })}</Label>
          <Button
            type="button"
            variant="outline"
            size="icon"
            className="size-9"
            title={t('coreEditor.outbound.wireguard.addPeer', { defaultValue: 'Add peer' })}
            aria-label={t('coreEditor.outbound.wireguard.addPeer', { defaultValue: 'Add peer' })}
            onClick={() => commitPeers([...peers, { publicKey: '', endpoint: '', allowedIPs: ['0.0.0.0/0', '::/0'] }])}
          >
            <Plus className="size-4" aria-hidden />
          </Button>
        </div>

        <div className="rounded-md border">
          {peers.length === 0 ? (
            <div className="text-muted-foreground px-3 py-2 text-xs">{t('coreEditor.outbound.wireguard.noPeers', { defaultValue: 'No peers added.' })}</div>
          ) : (
            <div className="divide-y">
              {peers.map((peer, index) => (
                <div key={`outbound-wg-peer-${index}`} className="w-full min-w-0 space-y-3 p-3">
                  <div className="flex items-center justify-between">
                    <span className="text-muted-foreground text-xs font-medium">
                      {t('coreEditor.outbound.wireguard.peerLabel', { defaultValue: 'Peer' })} {index + 1}
                    </span>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="text-destructive hover:text-destructive size-8"
                      title={t('coreEditor.outbound.wireguard.removePeer', { defaultValue: 'Remove peer' })}
                      aria-label={t('coreEditor.outbound.wireguard.removePeer', { defaultValue: 'Remove peer' })}
                      onClick={() => commitPeers(peers.filter((_, i) => i !== index))}
                    >
                      <Trash2 className="size-4" aria-hidden />
                    </Button>
                  </div>

                  <div className="grid gap-3 sm:grid-cols-2">
                    <div className="flex min-w-0 flex-col gap-1.5 sm:col-span-2">
                      <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.wireguard.publicKey', { defaultValue: 'Public Key' })}</Label>
                      <Input
                        dir="ltr"
                        className="h-10 w-full min-w-0 text-xs"
                        value={peer.publicKey}
                        onChange={e => {
                          const next = [...peers]
                          next[index] = { ...next[index], publicKey: e.target.value }
                          commitPeers(next)
                        }}
                      />
                    </div>

                    <div className="flex min-w-0 flex-col gap-1.5 sm:col-span-2">
                      <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.wireguard.preSharedKey', { defaultValue: 'PreShared Key' })}</Label>
                      <Input
                        type="password"
                        autoComplete="new-password"
                        dir="ltr"
                        className="h-10 w-full min-w-0 text-xs"
                        value={peer.preSharedKey ?? ''}
                        onChange={e => {
                          const next = [...peers]
                          next[index] = { ...next[index], preSharedKey: e.target.value.trim() === '' ? undefined : e.target.value }
                          commitPeers(next)
                        }}
                      />
                    </div>

                    <div className="flex min-w-0 flex-col gap-1.5">
                      <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.wireguard.endpoint', { defaultValue: 'Endpoint' })}</Label>
                      <Input
                        dir="ltr"
                        className="h-10 w-full min-w-0 text-xs"
                        placeholder="example.com:51820"
                        value={peer.endpoint ?? ''}
                        onChange={e => {
                          const next = [...peers]
                          next[index] = { ...next[index], endpoint: e.target.value.trim() === '' ? undefined : e.target.value }
                          commitPeers(next)
                        }}
                      />
                    </div>

                    <div className="flex min-w-0 flex-col gap-1.5">
                      <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.wireguard.keepAlive', { defaultValue: 'Keep alive' })}</Label>
                      <Input
                        dir="ltr"
                        inputMode="numeric"
                        className="h-10 w-full min-w-0 text-xs"
                        placeholder="25"
                        value={peer.keepAlive !== undefined ? String(peer.keepAlive) : ''}
                        onChange={e => {
                          const next = [...peers]
                          next[index] = { ...next[index], keepAlive: e.target.value.trim() === '' ? undefined : e.target.value }
                          commitPeers(next)
                        }}
                      />
                    </div>

                    <div className="flex min-w-0 flex-col gap-1.5 sm:col-span-2">
                      <Label className="text-muted-foreground text-xs font-medium">{t('coreEditor.outbound.wireguard.allowedIPs', { defaultValue: 'Allowed IPs' })}</Label>
                      <StringArrayPopoverInput
                        value={peer.allowedIPs}
                        onChange={nextAllowedIps => {
                          const next = [...peers]
                          next[index] = { ...next[index], allowedIPs: nextAllowedIps }
                          commitPeers(next)
                        }}
                        placeholder="0.0.0.0/0"
                        addPlaceholder={t('coreEditor.outbound.wireguard.allowedIPsAddPlaceholder', { defaultValue: 'Add CIDR' })}
                        addButtonLabel={t('coreEditor.outbound.wireguard.addItem', { defaultValue: 'Add' })}
                        itemsLabel={t('coreEditor.outbound.wireguard.allowedIPsItems', { defaultValue: 'Allowed IPs' })}
                        emptyMessage={t('coreEditor.outbound.wireguard.noAllowedIPs', { defaultValue: 'No CIDR added.' })}
                        className="h-10 w-full max-w-none min-w-0"
                      />
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

function OutboundLoopbackInboundTagSelect({ ob, patchOutbound, t }: { ob: Outbound; patchOutbound: PatchOutbound; t: TFunction }) {
  const profile = useCoreEditorStore(s => s.xrayProfile)
  const inboundTags = useMemo(() => {
    const list = profile?.inbounds ?? []
    const seen = new Set<string>()
    const out: string[] = []
    for (const ib of list as Array<{ tag?: string }>) {
      const tag = String(ib.tag ?? '').trim()
      if (!tag || seen.has(tag)) continue
      seen.add(tag)
      out.push(tag)
    }
    out.sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }))
    return out
  }, [profile])

  const s = readSettings(ob)
  const inboundTag = typeof s.inboundTag === 'string' ? s.inboundTag.trim() : ''
  const selectValue = inboundTag || '__none__'
  const orphan = Boolean(inboundTag && !inboundTags.includes(inboundTag))

  return (
    <div className="flex max-w-xl flex-col gap-2">
      <Label className="text-xs font-medium">{t('coreEditor.outbound.loopback.inboundTag', { defaultValue: 'Inbound tag' })}</Label>
      <Select
        dir="ltr"
        value={selectValue}
        onValueChange={v => {
          const cur = readSettings(ob)
          const next = { ...cur }
          if (v === '__none__') delete next.inboundTag
          else next.inboundTag = v
          commitSettings(ob, next, patchOutbound)
        }}
      >
        <SelectTrigger className="h-10 text-xs" dir="ltr">
          <SelectValue placeholder={t('coreEditor.outbound.loopback.pickInbound', { defaultValue: 'Choose an inbound tag…' })} />
        </SelectTrigger>
        <SelectContent dir="ltr">
          <SelectItem value="__none__">{t('coreEditor.outbound.loopback.none', { defaultValue: '— None —' })}</SelectItem>
          {orphan ? (
            <SelectItem value={inboundTag}>
              {t('coreEditor.outbound.loopback.orphanTag', {
                tag: inboundTag,
                defaultValue: '{{tag}} (not in current inbounds)',
              })}
            </SelectItem>
          ) : null}
          {inboundTags.map(tag => (
            <SelectItem key={tag} value={tag}>
              {tag}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <p className="text-muted-foreground text-xs">
        {t('coreEditor.outbound.loopback.hint', {
          defaultValue: 'Traffic from this outbound is re-injected into routing using this inbound tag.',
        })}
      </p>
    </div>
  )
}

function OutboundBlackholeSettings({ ob, patchOutbound, t }: { ob: Outbound; patchOutbound: PatchOutbound; t: TFunction }) {
  const s = readSettings(ob)
  const resp = (s.response && typeof s.response === 'object' && !Array.isArray(s.response) ? s.response : {}) as Record<string, unknown>
  const responseType = resp.type === 'http' ? 'http' : 'none'

  return (
    <div className="flex flex-col gap-2">
      <Label className="text-xs font-medium">{t('coreEditor.outbound.blackhole.responseType', { defaultValue: 'Response' })}</Label>
      <Select
        dir="ltr"
        value={responseType}
        onValueChange={v => {
          const cur = readSettings(ob)
          const next = { ...cur }
          if (v === 'none') {
            delete next.response
          } else {
            next.response = { type: 'http' }
          }
          commitSettings(ob, next, patchOutbound)
        }}
      >
        <SelectTrigger className="h-10 max-w-md" dir="ltr">
          <SelectValue />
        </SelectTrigger>
        <SelectContent dir="ltr">
          <SelectItem value="none">{t('coreEditor.outbound.blackhole.responseNone', { defaultValue: 'Close immediately (none)' })}</SelectItem>
          <SelectItem value="http">{t('coreEditor.outbound.blackhole.responseHttp', { defaultValue: 'HTTP 403 then close' })}</SelectItem>
        </SelectContent>
      </Select>
    </div>
  )
}

/**
 * MASQUE client settings: the server (`settings`), the masque transport (`streamSettings.masqueSettings`) and the HTTP
 * version (`streamSettings.tlsSettings.alpn`). The stream accordion keeps the network, security and other TLS fields.
 * `issues` are the dialog's `streamFieldIssuesForOutbound(ob)`, so the kit check runs once per draft.
 */
function OutboundMasqueSettings({
  ob,
  patchOutbound,
  t,
  issues,
  onInvalidInputsChange,
}: {
  ob: Outbound
  patchOutbound: PatchOutbound
  t: TFunction
  issues: readonly StreamFieldIssue[]
  onInvalidInputsChange: ReportInvalidInputs
}) {
  const settings = readSettings(ob)
  const rawStream = (ob as { streamSettings?: unknown }).streamSettings
  const stream = isPlainObject(rawStream) ? rawStream : {}
  const masque = isPlainObject(stream.masqueSettings) ? stream.masqueSettings : {}
  const tls = isPlainObject(stream.tlsSettings) ? stream.tlsSettings : {}
  const patchStream = (next: Record<string, unknown>) => patchOutbound(stripEmptyStreamSettingsFromRecord({ ...(ob as Record<string, unknown>), streamSettings: next }) as Outbound)

  return (
    <MasqueSettingsFields
      side="client"
      settings={settings}
      onSettingsChange={next => commitSettings(ob, next, patchOutbound)}
      transport={masque}
      onTransportChange={next => patchStream({ ...stream, masqueSettings: next })}
      alpn={tls.alpn}
      onAlpnChange={alpn => patchStream({ ...stream, tlsSettings: { ...tls, alpn } })}
      issues={issues}
      onInvalidInputsChange={onInvalidInputsChange}
      t={t}
    />
  )
}

export function OutboundSpecialProtocolSettings({
  ob,
  patchOutbound,
  t,
  streamIssues,
  onInvalidInputsChange,
}: {
  ob: Outbound
  patchOutbound: PatchOutbound
  t: TFunction
  /** Kit issues the MASQUE box shows: `streamFieldIssuesForOutbound(ob)`, computed once by the dialog. */
  streamIssues: readonly StreamFieldIssue[]
  /** Inputs of the MASQUE box holding text that does not parse (`[]` once it unmounts). */
  onInvalidInputsChange?: ReportInvalidInputs
}) {
  if (ob.protocol === 'freedom') {
    return (
      <>
        <Separator className="my-1" />
        <OutboundFreedomSettings ob={ob} patchOutbound={patchOutbound} t={t} />
      </>
    )
  }
  if (ob.protocol === 'dns') {
    return (
      <>
        <Separator className="my-1" />
        <OutboundDnsSettings ob={ob} patchOutbound={patchOutbound} t={t} />
      </>
    )
  }
  if (ob.protocol === 'blackhole') {
    return (
      <>
        <Separator className="my-1" />
        <OutboundBlackholeSettings ob={ob} patchOutbound={patchOutbound} t={t} />
      </>
    )
  }
  if (ob.protocol === 'loopback') {
    return (
      <>
        <Separator className="my-1" />
        <OutboundLoopbackInboundTagSelect ob={ob} patchOutbound={patchOutbound} t={t} />
      </>
    )
  }
  if (ob.protocol === 'wireguard') {
    return (
      <>
        <Separator className="my-1" />
        <OutboundWireGuardSettings ob={ob} patchOutbound={patchOutbound} t={t} />
      </>
    )
  }
  if (ob.protocol === 'masque') {
    return (
      <>
        <Separator className="my-1" />
        <OutboundMasqueSettings ob={ob} patchOutbound={patchOutbound} t={t} issues={streamIssues} onInvalidInputsChange={onInvalidInputsChange ?? noop} />
      </>
    )
  }
  return null
}
