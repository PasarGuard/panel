import { StringTagPicker } from '@/components/common/string-tag-picker'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { TrimmedTextField } from '@/features/core-editor/components/xray/stream-form-inputs'
import { patchJsonObject, readJsonObject } from '@/features/core-editor/kit/xray-config-sections'
import { cleanStringList } from '@/features/core-editor/kit/stream-form-fields'
import type { JsonObject, JsonValue } from '@pasarguard/xray-config-kit'
import { useId } from 'react'
import { useTranslation } from 'react-i18next'

interface XrayBurstObservatoryFieldsProps {
  value: JsonObject
  onChange: (value: JsonObject) => void
  outboundTags: readonly string[]
}

export function XrayBurstObservatoryFields({ value, onChange, outboundTags }: XrayBurstObservatoryFieldsProps) {
  const { t } = useTranslation()
  const id = useId()
  const ping = readJsonObject(value.pingConfig)
  const patchPing = (patch: Record<string, JsonValue | undefined>) => onChange({ ...value, pingConfig: patchJsonObject(ping, patch) })

  return (
    <div className="space-y-4">
      <div role="group" aria-labelledby={`${id}-selectors`} className="grid gap-1.5">
        <p id={`${id}-selectors`} className="text-sm">
          {t('coreEditor.balancer.subjectSelector', { defaultValue: 'Subject selector' })}
        </p>
        <StringTagPicker
          mode="multi"
          options={outboundTags}
          valueMulti={cleanStringList(value.subjectSelector)}
          onChangeMulti={subjectSelector => onChange({ ...value, subjectSelector })}
          placeholder={t('coreEditor.balancer.subjectSelectorPlaceholder', { defaultValue: 'Select outbound tag prefixes...' })}
          clearAllLabel={t('coreEditor.balancer.clearSelectors', { defaultValue: 'Clear all' })}
          addButtonLabel={t('coreEditor.balancer.addOutboundTag', { defaultValue: 'Add tag' })}
        />
      </div>
      <div className="grid gap-4 sm:grid-cols-2">
        <TrimmedTextField
          label={t('coreEditor.balancer.observation.destination', { defaultValue: 'Destination' })}
          hint={t('coreEditor.burstObservatory.destinationHint', { defaultValue: 'Probe URL that returns HTTP 204.' })}
          stored={ping?.destination}
          onValue={destination => patchPing({ destination })}
          placeholder="https://connectivitycheck.gstatic.com/generate_204"
        />
        <TrimmedTextField
          label={t('coreEditor.balancer.observation.connectivity', { defaultValue: 'Connectivity' })}
          hint={t('coreEditor.burstObservatory.connectivityHint', { defaultValue: 'Optional local connectivity check. Used when the destination probe fails.' })}
          stored={ping?.connectivity}
          onValue={connectivity => patchPing({ connectivity: connectivity ?? '' })}
          placeholder="https://connectivitycheck.gstatic.com/generate_204"
        />
        <TrimmedTextField label={t('coreEditor.balancer.observation.interval', { defaultValue: 'Interval' })} stored={ping?.interval} onValue={interval => patchPing({ interval })} placeholder="1m" />
        <TrimmedTextField label={t('coreEditor.balancer.observation.timeout', { defaultValue: 'Timeout' })} stored={ping?.timeout} onValue={timeout => patchPing({ timeout })} placeholder="5s" />
        <div className="grid content-start gap-1.5">
          <Label htmlFor={`${id}-sampling`} className="text-sm">
            {t('coreEditor.balancer.observation.sampling', { defaultValue: 'Sampling' })}
          </Label>
          <Input
            id={`${id}-sampling`}
            dir="ltr"
            type="number"
            min={0}
            max={2_147_483_647}
            step={1}
            placeholder="10"
            value={typeof ping?.sampling === 'number' ? ping.sampling : ''}
            onChange={event => {
              const { value, valueAsNumber, validity } = event.target
              if (!validity.valid) return
              patchPing({ sampling: value === '' ? undefined : valueAsNumber })
            }}
          />
        </div>
        <TrimmedTextField
          label={t('coreEditor.balancer.observation.httpMethod', { defaultValue: 'HTTP method' })}
          stored={ping?.httpMethod}
          onValue={httpMethod => patchPing({ httpMethod })}
          placeholder="HEAD"
        />
      </div>
    </div>
  )
}
