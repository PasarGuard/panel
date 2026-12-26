import { Input } from '@/components/ui/input'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Label } from '@/components/ui/label'
import { CustomVariablesPopover } from '@/components/ui/variables-popover'
import { StringListInput } from '@/features/core-editor/components/mtproto/string-list-input'
import { SelectField, SwitchField } from '@/features/core-editor/components/xray/stream-form-inputs'
import {
  MTPROTO_SETTINGS,
  readMtprotoSetting,
  readNativeListenerIps,
  removeNativeListener,
  writeMtprotoSetting,
  writeNativeListenerIps,
  type MtprotoSetting,
  type MtprotoSettingsIssues,
} from '@/features/core-editor/kit/mtproto-settings'
import { useId } from 'react'
import { useTranslation } from 'react-i18next'
import { Globe, ShieldCheck, SlidersHorizontal } from 'lucide-react'

type InputSettingProps = {
  setting: Extract<MtprotoSetting, { kind: 'text' | 'number' }>
  config: Record<string, unknown>
  invalid: boolean
  onChange: (value: unknown) => void
}

function InputSetting({ setting, config, invalid, onChange }: InputSettingProps) {
  const { t } = useTranslation()
  const id = useId()
  const value = readMtprotoSetting(config, setting.key)
  const placeholder = setting.placeholder && t(`coreEditor.mtproto.settingPlaceholders.${setting.key}`, { defaultValue: setting.placeholder })
  return (
    <div className="grid content-start gap-1.5">
      <div className="flex items-center gap-2">
        <Label htmlFor={id}>{t(`coreEditor.mtproto.settings.${setting.key}`, { defaultValue: setting.label })}</Label>
        {setting.key === 'general.ad_tag' && <CustomVariablesPopover />}
      </div>
      {setting.kind === 'number' ? (
        <Input
          id={id}
          className="h-10"
          dir="ltr"
          type="number"
          inputMode="numeric"
          min={setting.min}
          placeholder={placeholder}
          value={typeof value === 'number' && value !== 0 ? value : ''}
          isError={invalid}
          onChange={e => {
            const raw = e.target.value.trim()
            const next = Number(raw)
            // 0 is telemt's "no limit", the same as not set.
            if (raw === '' || next === 0) onChange(undefined)
            else if (Number.isInteger(next)) onChange(next)
          }}
        />
      ) : (
        <Input
          id={id}
          className="h-10"
          dir="ltr"
          placeholder={placeholder}
          value={typeof value === 'string' ? value : ''}
          isError={invalid}
          onChange={e => onChange(e.target.value.trim() === '' ? undefined : e.target.value)}
        />
      )}
      {setting.key === 'general.ad_tag' && (
        <p className="text-muted-foreground text-xs leading-relaxed">
          {t('coreEditor.mtproto.adTagTemplateHint', {
            defaultValue: 'Use a 32-character tag or a custom variable such as {AD_TAG}. Each admin’s value must resolve to a 32-character hexadecimal tag. A user’s tag takes priority.',
          })}
        </p>
      )}
      {invalid && (
        <p className="text-destructive text-xs">
          {setting.kind === 'number'
            ? t('coreEditor.mtproto.settingIssue.range', { min: setting.min, max: setting.max })
            : setting.key === 'general.ad_tag'
              ? t('coreEditor.mtproto.adTagTemplateInvalid', { defaultValue: 'Enter 32 hexadecimal characters or an uppercase custom variable such as {AD_TAG}.' })
              : t('coreEditor.mtproto.settingIssue.pattern')}
        </p>
      )}
    </div>
  )
}

/** The telemt settings people change, in the Xray editor's card layout; the rest are edited in the JSON. */
export function MtprotoSettingsForm({
  config,
  issues,
  onChange,
  disabled = false,
}: {
  config: Record<string, unknown>
  issues: MtprotoSettingsIssues
  onChange: (next: Record<string, unknown>) => void
  disabled?: boolean
}) {
  const { t } = useTranslation()
  const set = (key: string, value: unknown) => onChange(writeMtprotoSetting(config, key, value))
  const label = (setting: MtprotoSetting) => t(`coreEditor.mtproto.settings.${setting.key}`, { defaultValue: setting.label })

  return (
    <fieldset disabled={disabled} className="space-y-4 disabled:opacity-60">
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="flex items-center gap-2 text-sm font-medium">
            <Globe className="text-muted-foreground h-4 w-4" aria-hidden />
            {t('coreEditor.mtproto.settingsGroups.connection', { defaultValue: 'Connection' })}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-x-4 gap-y-4 sm:grid-cols-2">
            {MTPROTO_SETTINGS.map(setting => {
              if (setting.kind !== 'boolean') return null
              const value = readMtprotoSetting(config, setting.key)
              return <SwitchField key={setting.key} label={label(setting)} checked={typeof value === 'boolean' ? value : setting.defaultValue} onChange={checked => set(setting.key, checked)} />
            })}
          </div>
          <div className="grid gap-1.5">
            <Label>{t('coreEditor.mtproto.listeners', { defaultValue: 'Listen addresses' })}</Label>
            <StringListInput
              values={readNativeListenerIps(config)}
              placeholder="0.0.0.0"
              ariaLabel={t('coreEditor.mtproto.listeners', { defaultValue: 'Listen addresses' })}
              invalidIndexes={issues.listeners}
              disabled={disabled}
              onRemove={index => onChange(removeNativeListener(config, index))}
              onChange={ips => onChange(writeNativeListenerIps(config, ips))}
            />
            {issues.listeners.length > 0 && <p className="text-destructive text-xs">{t('coreEditor.mtproto.listenersEmpty', { defaultValue: 'Remove empty addresses or fill them in.' })}</p>}
          </div>
        </CardContent>
      </Card>
      {(['identity', 'limits'] as const).map(group => (
        <Card key={group}>
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 text-sm font-medium">
              {group === 'identity' ? <ShieldCheck className="text-muted-foreground h-4 w-4" aria-hidden /> : <SlidersHorizontal className="text-muted-foreground h-4 w-4" aria-hidden />}
              {group === 'identity'
                ? t('coreEditor.mtproto.settingsGroups.traffic', { defaultValue: 'Traffic and identity' })
                : t('coreEditor.mtproto.settingsGroups.limits', { defaultValue: 'User limits' })}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <div className="grid items-start gap-x-4 gap-y-5 sm:grid-cols-2">
              {MTPROTO_SETTINGS.map(setting => {
                if (setting.kind === 'boolean' || (group === 'limits' ? !setting.key.startsWith('access.') : setting.key.startsWith('access.'))) return null
                if (setting.kind === 'select') {
                  const value = readMtprotoSetting(config, setting.key)
                  return (
                    <SelectField
                      key={setting.key}
                      label={label(setting)}
                      value={typeof value === 'string' && setting.options.includes(value) ? value : setting.defaultValue}
                      options={setting.options.map(option => ({ value: option, label: t(`coreEditor.mtproto.sniActions.${option}`, { defaultValue: option }) }))}
                      onValueChange={next => set(setting.key, next)}
                    />
                  )
                }
                return (
                  <InputSetting key={setting.key} setting={setting} config={config} invalid={issues.settings.some(issue => issue.key === setting.key)} onChange={value => set(setting.key, value)} />
                )
              })}
            </div>
          </CardContent>
        </Card>
      ))}
      {MTPROTO_SETTINGS.flatMap(setting => {
        // Switches and lists have no room for an error; a wrong value from the JSON is named here.
        const issue = setting.kind === 'boolean' || setting.kind === 'select' ? issues.settings.find(item => item.key === setting.key) : undefined
        return issue
          ? [
              <p key={setting.key} className="text-destructive text-xs">
                {label(setting)}: {t(`coreEditor.mtproto.settingIssue.${issue.kind}`)}
              </p>,
            ]
          : []
      })}
    </fieldset>
  )
}
