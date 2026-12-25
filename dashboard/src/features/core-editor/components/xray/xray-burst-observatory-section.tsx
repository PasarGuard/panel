import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { XrayBurstObservatoryFields } from '@/features/core-editor/components/xray/xray-burst-observatory-fields'
import { collectOutboundSelectors, uniqueNonEmptyTags } from '@/features/core-editor/kit/xray-burst-observatory'
import { readTopLevelObject, setTopLevelObject } from '@/features/core-editor/kit/xray-config-sections'
import { useCoreEditorStore } from '@/features/core-editor/state/core-editor-store'
import type { JsonObject } from '@pasarguard/xray-config-kit'
import { useId } from 'react'
import { useTranslation } from 'react-i18next'

export function XrayBurstObservatorySection() {
  const { t } = useTranslation()
  const profile = useCoreEditorStore(s => s.xrayProfile)
  const updateProfile = useCoreEditorStore(s => s.updateXrayProfile)
  const id = useId()
  if (!profile) return null

  const burst = readTopLevelObject(profile, 'burstObservatory')
  const required = burst !== undefined && Boolean(profile.routing?.balancers?.length) && readTopLevelObject(profile, 'observatory') === undefined
  const update = (value: JsonObject | undefined) => updateProfile(p => setTopLevelObject(p, 'burstObservatory', value))

  return (
    <div className="space-y-4 rounded-lg border p-4">
      <div className="flex items-center justify-between gap-3">
        <Label htmlFor={id}>{t('coreEditor.burstObservatory.enable', { defaultValue: 'Enable Burst Observatory' })}</Label>
        <Switch
          id={id}
          checked={burst !== undefined}
          disabled={required}
          aria-describedby={required ? `${id}-required` : undefined}
          onCheckedChange={enabled => update(enabled ? { subjectSelector: collectOutboundSelectors(profile), pingConfig: {} } : undefined)}
        />
      </div>
      {required && (
        <p id={`${id}-required`} className="text-muted-foreground text-xs">
          {t('coreEditor.balancer.observationRequiredWithBalancers', { defaultValue: 'At least one observation source must stay enabled while this profile has balancers.' })}
        </p>
      )}
      {burst && <XrayBurstObservatoryFields value={burst} onChange={update} outboundTags={uniqueNonEmptyTags(profile.outbounds?.map(outbound => outbound.tag))} />}
    </div>
  )
}
