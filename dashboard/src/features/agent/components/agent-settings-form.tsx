import { useEffect, useMemo, useState, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { Check, Loader2, RotateCcw, Save } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { Badge } from '@/components/ui/badge'
import { Skeleton } from '@/components/ui/skeleton'
import { cn } from '@/lib/utils'
import { AgentSettings, AgentTool, apiKeyForPatch, buildSettingsPatch, useAgentTools, useUpdateAgentSettings } from '../api'

interface Props {
  settings?: AgentSettings
  isLoading: boolean
  canUpdate: boolean
}

function Field({ label, hint, children, className }: { label: string; hint?: string; children: ReactNode; className?: string }) {
  return (
    <div className={cn('space-y-1.5', className)}>
      <Label className="text-xs font-medium">{label}</Label>
      {children}
      {hint && <p className="text-muted-foreground text-[11px] leading-relaxed">{hint}</p>}
    </div>
  )
}

function SwitchRow({ label, hint, checked, onChange, disabled }: { label: string; hint?: string; checked: boolean; onChange: (value: boolean) => void; disabled?: boolean }) {
  return (
    <div className={cn('border-border/50 flex items-start justify-between gap-4 rounded-lg border p-3', disabled && 'opacity-60')}>
      <div className="min-w-0">
        <p className="text-sm font-medium">{label}</p>
        {hint && <p className="text-muted-foreground mt-0.5 text-[11px] leading-relaxed">{hint}</p>}
      </div>
      <Switch checked={checked} onCheckedChange={onChange} disabled={disabled} />
    </div>
  )
}

export function AgentSettingsForm({ settings, isLoading, canUpdate }: Props) {
  const { t } = useTranslation()
  const [draft, setDraft] = useState<AgentSettings | null>(null)
  const [apiKeyDraft, setApiKeyDraft] = useState('')
  const [showApiKey, setShowApiKey] = useState(false)
  const updateMutation = useUpdateAgentSettings()
  const toolsQuery = useAgentTools()

  useEffect(() => {
    if (settings) {
      setDraft(structuredClone(settings))
      setApiKeyDraft('')
    }
  }, [settings])

  const tools = (toolsQuery.data ?? []) as AgentTool[]
  const hasStoredKey = Boolean(settings?.api_key)
  const patch = useMemo(() => {
    if (!draft || !settings) return {}
    const base = buildSettingsPatch(draft, settings)
    const key = apiKeyForPatch(apiKeyDraft, settings.api_key)
    return key === undefined ? base : { ...base, api_key: key }
  }, [draft, settings, apiKeyDraft])

  const dirty = Object.keys(patch).length > 0

  const setValue = <K extends keyof AgentSettings>(key: K, value: AgentSettings[K]) => {
    setDraft(current => (current ? { ...current, [key]: value } : current))
  }

  const setNested = <K extends 'knowledge' | 'limits' | 'smart_connection' | 'landing'>(section: K, key: keyof AgentSettings[K], value: AgentSettings[K][keyof AgentSettings[K]]) => {
    setDraft(current => (current ? { ...current, [section]: { ...current[section], [key]: value } } : current))
  }

  const resetDraft = () => {
    if (settings) setDraft(structuredClone(settings))
    setApiKeyDraft('')
  }

  const save = () => {
    if (!dirty) return
    updateMutation.mutate(patch, {
      onSuccess: () => setApiKeyDraft(''),
    })
  }

  if (isLoading || !draft) {
    return (
      <div className="space-y-3">
        {Array.from({ length: 3 }).map((_, index) => (
          <Skeleton key={index} className="h-40 rounded-xl" />
        ))}
      </div>
    )
  }

  const toggleTool = (name: string) => {
    const current = new Set(draft.allow_tools)
    if (current.has(name)) current.delete(name)
    else current.add(name)
    setValue('allow_tools', Array.from(current))
  }

  return (
    <div className="space-y-4 pb-24">
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">{t('agent.settings.providerTitle')}</CardTitle>
          <CardDescription className="text-xs">{t('agent.settings.providerDescription')}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <SwitchRow label={t('agent.settings.enable')} hint={t('agent.settings.enableHint')} checked={draft.enable} onChange={value => setValue('enable', value)} disabled={!canUpdate} />

          <div className="grid gap-4 sm:grid-cols-2">
            <Field label={t('agent.settings.provider')} hint={t('agent.settings.providerHint')}>
              <Select value={draft.provider} onValueChange={value => setValue('provider', value as AgentSettings['provider'])} disabled={!canUpdate}>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="offline">{t('agent.settings.providerOffline')}</SelectItem>
                  <SelectItem value="openai">{t('agent.settings.providerOpenai')}</SelectItem>
                </SelectContent>
              </Select>
            </Field>

            <Field label={t('agent.settings.model')}>
              <Input value={draft.model} onChange={event => setValue('model', event.target.value)} disabled={!canUpdate} placeholder="gpt-4o-mini" dir="ltr" />
            </Field>

            <Field label={t('agent.settings.baseUrl')} hint={t('agent.settings.baseUrlHint')}>
              <Input value={draft.base_url} onChange={event => setValue('base_url', event.target.value)} disabled={!canUpdate} dir="ltr" placeholder="https://api.openai.com/v1" />
            </Field>

            <Field label={t('agent.settings.apiKey')} hint={hasStoredKey ? t('agent.settings.apiKeyStored') : t('agent.settings.apiKeyMissing')}>
              <div className="flex gap-2">
                <Input
                  type={showApiKey ? 'text' : 'password'}
                  value={apiKeyDraft}
                  onChange={event => setApiKeyDraft(event.target.value)}
                  disabled={!canUpdate}
                  dir="ltr"
                  autoComplete="new-password"
                  placeholder={hasStoredKey ? '***' : t('agent.settings.apiKeyPlaceholder')}
                />
                <Button type="button" variant="outline" size="sm" onClick={() => setShowApiKey(value => !value)} disabled={!canUpdate}>
                  {showApiKey ? t('agent.settings.hide') : t('agent.settings.show')}
                </Button>
              </div>
            </Field>

            <Field label={t('agent.settings.language')} hint={t('agent.settings.languageHint')}>
              <Select value={draft.language} onValueChange={value => setValue('language', value)} disabled={!canUpdate}>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="fa">فارسی</SelectItem>
                  <SelectItem value="en">English</SelectItem>
                  <SelectItem value="ru">Русский</SelectItem>
                  <SelectItem value="zh">中文</SelectItem>
                </SelectContent>
              </Select>
            </Field>

            <Field label={t('agent.settings.temperature', { value: draft.temperature.toFixed(2) })} hint={t('agent.settings.temperatureHint')}>
              <Input type="range" min={0} max={2} step={0.05} value={draft.temperature} onChange={event => setValue('temperature', Number(event.target.value))} disabled={!canUpdate} dir="ltr" />
            </Field>

            <Field label={t('agent.settings.maxTokens')}>
              <Input type="number" min={64} max={8192} value={draft.max_tokens} onChange={event => setValue('max_tokens', Number(event.target.value))} disabled={!canUpdate} dir="ltr" />
            </Field>

            <Field label={t('agent.settings.timeout')}>
              <Input type="number" min={3} max={180} value={draft.timeout_seconds} onChange={event => setValue('timeout_seconds', Number(event.target.value))} disabled={!canUpdate} dir="ltr" />
            </Field>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">{t('agent.settings.channelsTitle')}</CardTitle>
          <CardDescription className="text-xs">{t('agent.settings.channelsDescription')}</CardDescription>
        </CardHeader>
        <CardContent className="grid gap-3 sm:grid-cols-2">
          <SwitchRow
            label={t('agent.settings.telegram')}
            hint={t('agent.settings.telegramHint')}
            checked={draft.telegram_enable}
            onChange={value => setValue('telegram_enable', value)}
            disabled={!canUpdate}
          />
          <SwitchRow
            label={t('agent.settings.telegramClients')}
            hint={t('agent.settings.telegramClientsHint')}
            checked={draft.telegram_allow_clients}
            onChange={value => setValue('telegram_allow_clients', value)}
            disabled={!canUpdate}
          />
          <SwitchRow
            label={t('agent.settings.confirmWrites')}
            hint={t('agent.settings.confirmWritesHint')}
            checked={draft.require_confirmation_for_writes}
            onChange={value => setValue('require_confirmation_for_writes', value)}
            disabled={!canUpdate}
          />
          <SwitchRow
            label={t('agent.settings.smartConnection')}
            hint={t('agent.settings.smartConnectionHint')}
            checked={draft.smart_connection.enabled}
            onChange={value => setNested('smart_connection', 'enabled', value)}
            disabled={!canUpdate}
          />
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">{t('agent.settings.toolsTitle')}</CardTitle>
          <CardDescription className="text-xs">{t('agent.settings.toolsDescription')}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap gap-2">
            <Badge variant={draft.allow_tools.length === 0 ? 'green' : 'blank'}>
              {draft.allow_tools.length === 0 ? t('agent.settings.allTools') : t('agent.settings.selectedTools', { n: draft.allow_tools.length })}
            </Badge>
            {draft.allow_tools.length > 0 && canUpdate && (
              <Button type="button" size="sm" variant="ghost" onClick={() => setValue('allow_tools', [])}>
                <RotateCcw className="mr-1 h-3.5 w-3.5" />
                {t('agent.settings.clearTools')}
              </Button>
            )}
          </div>
          <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
            {tools.length === 0 && <p className="text-muted-foreground text-xs">{t('agent.settings.noTools')}</p>}
            {tools.map(tool => {
              const selected = draft.allow_tools.includes(tool.name)
              const unrestricted = draft.allow_tools.length === 0
              return (
                <button
                  key={tool.name}
                  type="button"
                  disabled={!canUpdate}
                  onClick={() => toggleTool(tool.name)}
                  className={cn(
                    'flex items-start gap-2 rounded-lg border p-2.5 text-start transition-colors',
                    selected || unrestricted ? 'border-primary/40 bg-primary/5' : 'border-border/60 hover:bg-muted/50',
                    !canUpdate && 'cursor-not-allowed opacity-60',
                  )}
                >
                  <span
                    className={cn(
                      'mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border',
                      selected || unrestricted ? 'border-primary bg-primary text-primary-foreground' : 'border-muted-foreground/40',
                    )}
                  >
                    {(selected || unrestricted) && <Check className="h-3 w-3" />}
                  </span>
                  <span className="min-w-0">
                    <span className="flex items-center gap-1.5">
                      <span className="truncate font-mono text-[11px] font-medium" dir="ltr">
                        {tool.name}
                      </span>
                      {tool.write && <Badge variant="orange">{t('agent.tools.write')}</Badge>}
                    </span>
                    <span className="text-muted-foreground mt-0.5 line-clamp-2 block text-[11px]">{tool.description}</span>
                  </span>
                </button>
              )
            })}
          </div>

          <Separator />

          <Field label={t('agent.settings.systemPromptExtra')} hint={t('agent.settings.systemPromptExtraHint')}>
            <Textarea
              value={draft.system_prompt_extra}
              onChange={event => setValue('system_prompt_extra', event.target.value)}
              disabled={!canUpdate}
              rows={4}
              maxLength={4000}
              className="font-mono text-xs"
            />
          </Field>
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="text-base">{t('agent.settings.knowledgeTitle')}</CardTitle>
            <CardDescription className="text-xs">{t('agent.settings.knowledgeDescription')}</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label={t('agent.settings.topK')} hint={t('agent.settings.topKHint')}>
                <Input type="number" min={1} max={20} value={draft.knowledge.top_k} onChange={event => setNested('knowledge', 'top_k', Number(event.target.value))} disabled={!canUpdate} dir="ltr" />
              </Field>
              <Field label={t('agent.settings.autoSync')} hint={t('agent.settings.autoSyncHint')}>
                <Input
                  type="number"
                  min={0}
                  max={43200}
                  value={draft.knowledge.auto_sync_minutes}
                  onChange={event => setNested('knowledge', 'auto_sync_minutes', Number(event.target.value))}
                  disabled={!canUpdate}
                  dir="ltr"
                />
              </Field>
            </div>
            <div className="space-y-2">
              <SwitchRow
                label={t('agent.settings.includeCurated')}
                checked={draft.knowledge.include_curated}
                onChange={value => setNested('knowledge', 'include_curated', value)}
                disabled={!canUpdate}
              />
              <SwitchRow
                label={t('agent.settings.includeDocs')}
                checked={draft.knowledge.include_builtin_docs}
                onChange={value => setNested('knowledge', 'include_builtin_docs', value)}
                disabled={!canUpdate}
              />
              <SwitchRow
                label={t('agent.settings.includeOpenapi')}
                checked={draft.knowledge.include_openapi}
                onChange={value => setNested('knowledge', 'include_openapi', value)}
                disabled={!canUpdate}
              />
              <SwitchRow
                label={t('agent.settings.includeSnapshot')}
                checked={draft.knowledge.include_panel_snapshot}
                onChange={value => setNested('knowledge', 'include_panel_snapshot', value)}
                disabled={!canUpdate}
              />
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="text-base">{t('agent.settings.limitsTitle')}</CardTitle>
            <CardDescription className="text-xs">{t('agent.settings.limitsDescription')}</CardDescription>
          </CardHeader>
          <CardContent className="grid gap-4 sm:grid-cols-2">
            <Field label={t('agent.settings.maxMessageChars')}>
              <Input
                type="number"
                min={100}
                max={8000}
                value={draft.limits.max_message_chars}
                onChange={event => setNested('limits', 'max_message_chars', Number(event.target.value))}
                disabled={!canUpdate}
                dir="ltr"
              />
            </Field>
            <Field label={t('agent.settings.maxToolCalls')}>
              <Input
                type="number"
                min={0}
                max={10}
                value={draft.limits.max_tool_calls}
                onChange={event => setNested('limits', 'max_tool_calls', Number(event.target.value))}
                disabled={!canUpdate}
                dir="ltr"
              />
            </Field>
            <Field label={t('agent.settings.messagesPerHour')}>
              <Input
                type="number"
                min={1}
                max={10000}
                value={draft.limits.messages_per_hour}
                onChange={event => setNested('limits', 'messages_per_hour', Number(event.target.value))}
                disabled={!canUpdate}
                dir="ltr"
              />
            </Field>
            <Field label={t('agent.settings.conversationsPerDay')}>
              <Input
                type="number"
                min={1}
                max={100000}
                value={draft.limits.conversations_per_day}
                onChange={event => setNested('limits', 'conversations_per_day', Number(event.target.value))}
                disabled={!canUpdate}
                dir="ltr"
              />
            </Field>
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">{t('agent.settings.landingTitle')}</CardTitle>
          <CardDescription className="text-xs">{t('agent.settings.landingDescription')}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <SwitchRow label={t('agent.settings.landingEnable')} checked={draft.landing.enabled} onChange={value => setNested('landing', 'enabled', value)} disabled={!canUpdate} />
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label={t('agent.settings.landingSlug')} hint={t('agent.settings.landingSlugHint')}>
              <Input value={draft.landing.slug} onChange={event => setNested('landing', 'slug', event.target.value)} disabled={!canUpdate} dir="ltr" />
            </Field>
            <Field label={t('agent.settings.landingTitleField')}>
              <Input value={draft.landing.title} onChange={event => setNested('landing', 'title', event.target.value)} disabled={!canUpdate} />
            </Field>
            <Field label={t('agent.settings.landingSubtitle')} className="sm:col-span-2">
              <Input value={draft.landing.subtitle} onChange={event => setNested('landing', 'subtitle', event.target.value)} disabled={!canUpdate} />
            </Field>
            <Field label={t('agent.settings.landingSupport')}>
              <Input value={draft.landing.support_url} onChange={event => setNested('landing', 'support_url', event.target.value)} disabled={!canUpdate} dir="ltr" placeholder="https://t.me/..." />
            </Field>
            <Field label={t('agent.settings.landingColor')}>
              <Input value={draft.landing.theme_color} onChange={event => setNested('landing', 'theme_color', event.target.value)} disabled={!canUpdate} dir="ltr" />
            </Field>
          </div>
        </CardContent>
      </Card>

      <div className="bg-background/80 border-border/60 sticky bottom-0 z-10 -mx-1 flex items-center justify-between gap-3 rounded-xl border px-4 py-3 backdrop-blur-md">
        <p className="text-muted-foreground text-xs">{dirty ? t('agent.settings.dirtyHint') : t('agent.settings.cleanHint')}</p>
        <div className="flex items-center gap-2">
          <Button type="button" variant="outline" size="sm" onClick={resetDraft} disabled={!dirty || updateMutation.isPending}>
            <RotateCcw className="mr-1 h-3.5 w-3.5" />
            {t('agent.settings.discard')}
          </Button>
          <Button type="button" size="sm" onClick={save} disabled={!dirty || !canUpdate || updateMutation.isPending}>
            {updateMutation.isPending ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Save className="mr-1 h-3.5 w-3.5" />}
            {t('agent.settings.save')}
          </Button>
        </div>
      </div>
    </div>
  )
}
