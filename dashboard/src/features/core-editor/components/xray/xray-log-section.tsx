import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { SelectField, SwitchField, TrimmedTextField } from '@/features/core-editor/components/xray/stream-form-inputs'
import { patchProfileLog, setProfileLog } from '@/features/core-editor/kit/xray-config-sections'
import { useCoreEditorStore } from '@/features/core-editor/state/core-editor-store'
import { useId } from 'react'
import { useTranslation } from 'react-i18next'

const LOG_LEVELS = ['debug', 'info', 'warning', 'error', 'none']
const DEFAULT_LEVEL = '__default'

export function XrayLogSection() {
  const { t } = useTranslation()
  const profile = useCoreEditorStore(s => s.xrayProfile)
  const updateProfile = useCoreEditorStore(s => s.updateXrayProfile)
  const id = useId()
  if (!profile) return null

  const log = profile.log
  const storedLevel = log?.logLevel ?? log?.loglevel
  const level = typeof storedLevel === 'string' && storedLevel !== '' ? storedLevel.toLowerCase() : DEFAULT_LEVEL
  const levels = [{ value: DEFAULT_LEVEL, label: t('coreEditor.log.defaultLevel', { defaultValue: 'Default (warning)' }) }, ...LOG_LEVELS.map(value => ({ value, label: value }))]
  if (!levels.some(option => option.value === level)) levels.push({ value: level, label: level })

  const paths = [
    { key: 'access', label: t('coreEditor.log.access', { defaultValue: 'Access log path' }), placeholder: '/var/log/xray/access.log' },
    { key: 'error', label: t('coreEditor.log.error', { defaultValue: 'Error log path' }), placeholder: '/var/log/xray/error.log' },
  ]

  return (
    <div className="space-y-4 rounded-lg border p-4">
      <SwitchField
        label={t('coreEditor.log.configure', { defaultValue: 'Configure logging' })}
        checked={log !== undefined}
        onChange={enabled => updateProfile(p => setProfileLog(p, enabled ? {} : undefined))}
      />
      {log && (
        <>
          <div className="grid gap-4 sm:grid-cols-2">
            {paths.map(({ key, label, placeholder }) => (
              <div key={key} className="grid gap-1.5">
                <Label htmlFor={`${id}-${key}`} className="text-sm">
                  {label}
                </Label>
                <Input
                  id={`${id}-${key}`}
                  dir="ltr"
                  aria-describedby={`${id}-path-hint`}
                  value={typeof log[key] === 'string' ? log[key] : ''}
                  placeholder={placeholder}
                  onChange={event => {
                    const value = event.target.value
                    updateProfile(p => patchProfileLog(p, { [key]: value || undefined }))
                  }}
                />
              </div>
            ))}
            <p id={`${id}-path-hint`} className="text-muted-foreground text-xs sm:col-span-2">
              {t('coreEditor.log.pathHint', { defaultValue: 'Enter a path or use “none” to disable that log. Leave blank for stdout.' })}
            </p>
            <SelectField
              label={t('coreEditor.log.level', { defaultValue: 'Log level' })}
              value={level}
              options={levels}
              onValueChange={value => updateProfile(p => patchProfileLog(p, { logLevel: value === DEFAULT_LEVEL ? undefined : value, loglevel: undefined }))}
            />
            <TrimmedTextField
              label={t('coreEditor.log.maskAddress', { defaultValue: 'IP address mask' })}
              hint={t('coreEditor.log.maskAddressHint', { defaultValue: 'Use quarter, half, full, or a custom mask such as /16+/32. Leave blank to keep addresses visible.' })}
              stored={log.maskAddress}
              onValue={maskAddress => updateProfile(p => patchProfileLog(p, { maskAddress }))}
              placeholder="quarter"
            />
          </div>
          <SwitchField label={t('coreEditor.log.dnsLog', { defaultValue: 'Log DNS queries' })} checked={log.dnsLog === true} onChange={dnsLog => updateProfile(p => patchProfileLog(p, { dnsLog }))} />
        </>
      )}
    </div>
  )
}
