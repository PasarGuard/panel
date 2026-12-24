import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import {
  MTPROTO_UPSTREAM_TYPES,
  addMtprotoUpstream,
  readMtprotoUpstreams,
  removeMtprotoUpstream,
  writeMtprotoUpstream,
  type MtprotoUpstreamFields,
  type MtprotoUpstreamIssue,
} from '@/features/core-editor/kit/mtproto-settings'
import { Plus, Trash2 } from 'lucide-react'
import { useTranslation } from 'react-i18next'

function TextField({
  id,
  label,
  value,
  placeholder,
  disabled,
  invalid,
  type,
  onChange,
}: {
  id: string
  label: string
  value: string
  placeholder?: string
  disabled: boolean
  invalid?: boolean
  type?: 'password'
  onChange: (value: string) => void
}) {
  return (
    <div className="grid content-start gap-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Input id={id} className="h-10" dir="ltr" type={type} autoComplete="off" disabled={disabled} value={value} placeholder={placeholder} isError={invalid} onChange={e => onChange(e.target.value)} />
    </div>
  )
}

/** telemt `[[upstreams]]`: how the node reaches Telegram (directly, or through SOCKS or Shadowsocks). */
export function MtprotoUpstreamsEditor({
  config,
  disabled,
  issues,
  onChange,
}: {
  config: Record<string, unknown>
  disabled: boolean
  issues: readonly MtprotoUpstreamIssue[]
  onChange: (next: Record<string, unknown>) => void
}) {
  const { t } = useTranslation()
  const upstreams = readMtprotoUpstreams(config)
  const change = (index: number, patch: Partial<MtprotoUpstreamFields>) => onChange(writeMtprotoUpstream(config, index, patch))
  const issueKinds = (index: number) => new Set(issues.filter(issue => issue.index === index).map(issue => issue.kind))
  const listIssue = issues.some(issue => issue.kind === 'list')

  return (
    <div className="space-y-4">
      {upstreams.length === 0 && !listIssue && (
        <p className="text-muted-foreground text-sm">{t('coreEditor.mtproto.upstreams.empty', { defaultValue: 'No upstreams: the node connects to Telegram directly.' })}</p>
      )}
      {listIssue && <p className="text-destructive text-xs">{t('coreEditor.mtproto.upstreams.issue.list', { defaultValue: 'upstreams must be a list of objects. Fix it in the JSON.' })}</p>}
      {upstreams.map((upstream, index) => {
        const kinds = issueKinds(index)
        const idPrefix = `mtproto-upstream-${index}`
        const socks = upstream.type === 'socks4' || upstream.type === 'socks5'
        return (
          <div key={index} className="space-y-3 rounded-lg border p-4">
            <div className="flex flex-wrap items-end justify-between gap-3">
              <div className="grid w-full max-w-[220px] content-start gap-1.5">
                <Label htmlFor={`${idPrefix}-type`}>{t('coreEditor.mtproto.upstreams.type', { defaultValue: 'Type' })}</Label>
                <Select value={MTPROTO_UPSTREAM_TYPES.includes(upstream.type as never) ? upstream.type : ''} disabled={disabled} onValueChange={type => change(index, { type })}>
                  <SelectTrigger id={`${idPrefix}-type`} className={`h-10 w-full ${kinds.has('type') ? 'border-destructive' : ''}`}>
                    <SelectValue placeholder={upstream.type || '—'} />
                  </SelectTrigger>
                  <SelectContent>
                    {MTPROTO_UPSTREAM_TYPES.map(type => (
                      <SelectItem key={type} value={type}>
                        {t(`coreEditor.mtproto.upstreams.types.${type}`, { defaultValue: type })}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="flex items-center gap-4">
                <div className="flex items-center gap-2">
                  <Switch id={`${idPrefix}-enabled`} checked={upstream.enabled} disabled={disabled} onCheckedChange={enabled => change(index, { enabled })} />
                  <Label htmlFor={`${idPrefix}-enabled`} className="font-normal">
                    {t('coreEditor.mtproto.upstreams.enabled', { defaultValue: 'Enabled' })}
                  </Label>
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  disabled={disabled}
                  aria-label={t('coreEditor.mtproto.remove', { defaultValue: 'Remove' })}
                  onClick={() => onChange(removeMtprotoUpstream(config, index))}
                >
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {socks && (
                <TextField
                  id={`${idPrefix}-address`}
                  label={t('coreEditor.mtproto.upstreams.address', { defaultValue: 'Address (host:port)' })}
                  placeholder="127.0.0.1:1080"
                  value={upstream.address}
                  disabled={disabled}
                  invalid={kinds.has('address')}
                  onChange={address => change(index, { address })}
                />
              )}
              {upstream.type === 'socks4' && (
                <TextField
                  id={`${idPrefix}-user-id`}
                  label={t('coreEditor.mtproto.upstreams.userId', { defaultValue: 'User ID (optional)' })}
                  value={upstream.userId}
                  disabled={disabled}
                  onChange={userId => change(index, { userId })}
                />
              )}
              {upstream.type === 'socks5' && (
                <>
                  <TextField
                    id={`${idPrefix}-username`}
                    label={t('coreEditor.mtproto.upstreams.username', { defaultValue: 'Username (optional)' })}
                    value={upstream.username}
                    disabled={disabled}
                    onChange={username => change(index, { username })}
                  />
                  <TextField
                    id={`${idPrefix}-password`}
                    type="password"
                    label={t('coreEditor.mtproto.upstreams.password', { defaultValue: 'Password (optional)' })}
                    value={upstream.password}
                    disabled={disabled}
                    onChange={password => change(index, { password })}
                  />
                </>
              )}
              {upstream.type === 'shadowsocks' && (
                <div className="sm:col-span-2">
                  <TextField
                    id={`${idPrefix}-url`}
                    label={t('coreEditor.mtproto.upstreams.url', { defaultValue: 'Shadowsocks URL' })}
                    placeholder="ss://2022-blake3-aes-256-gcm:BASE64PASSWORD@127.0.0.1:8388"
                    value={upstream.url}
                    disabled={disabled}
                    invalid={kinds.has('url')}
                    onChange={url => change(index, { url })}
                  />
                </div>
              )}
              {(upstreams.length > 1 || upstream.weight !== null) && (
                <div className="grid content-start gap-1.5">
                  <Label htmlFor={`${idPrefix}-weight`}>{t('coreEditor.mtproto.upstreams.weight', { defaultValue: 'Weight' })}</Label>
                  <Input
                    id={`${idPrefix}-weight`}
                    className="h-10"
                    dir="ltr"
                    type="number"
                    inputMode="numeric"
                    min={0}
                    max={65535}
                    placeholder="1"
                    disabled={disabled}
                    value={upstream.weight ?? ''}
                    isError={kinds.has('weight')}
                    onChange={e => {
                      const raw = e.target.value.trim()
                      if (raw === '') return change(index, { weight: null })
                      const weight = Number(raw)
                      if (Number.isInteger(weight)) change(index, { weight })
                    }}
                  />
                </div>
              )}
            </div>
            {[...kinds]
              .filter(kind => kind !== 'list')
              .map(kind => (
                <p key={kind} className="text-destructive text-xs">
                  {t(`coreEditor.mtproto.upstreams.issue.${kind}`)}
                </p>
              ))}
          </div>
        )
      })}
      <Button type="button" variant="outline" size="sm" disabled={disabled || listIssue} onClick={() => onChange(addMtprotoUpstream(config))}>
        <Plus className="h-4 w-4" />
        {t('coreEditor.mtproto.upstreams.add', { defaultValue: 'Add upstream' })}
      </Button>
    </div>
  )
}
