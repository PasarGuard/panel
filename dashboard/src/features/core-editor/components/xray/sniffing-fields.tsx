import { Checkbox } from '@/components/ui/checkbox'
import { StringListField, SwitchField, type StreamFormT } from '@/features/core-editor/components/xray/stream-form-inputs'
import { cleanStringList } from '@/features/core-editor/kit/stream-form-fields'
import type { Sniffing } from '@pasarguard/xray-config-kit'

const DEST_OVERRIDE_OPTIONS = ['http', 'tls', 'quic', 'fakedns'] as const

interface SniffingFieldsProps {
  label: string
  value?: Partial<Sniffing>
  onChange: (value: Sniffing) => void
  t: StreamFormT
}

export function SniffingFields({ label, value, onChange, t }: SniffingFieldsProps) {
  const enabled = value?.enabled === true
  const overrides = Array.isArray(value?.destOverride) ? value.destOverride : []
  const patch = (fields: Partial<Sniffing>) => onChange({ ...value, enabled, ...fields })

  return (
    <div className="space-y-4">
      <SwitchField label={label} checked={enabled} onChange={enabled => patch({ enabled, destOverride: value?.destOverride ?? [...DEST_OVERRIDE_OPTIONS] })} />
      {enabled && (
        <div className="space-y-4 border-t pt-4">
          <fieldset className="space-y-2">
            <legend className="text-sm">{t('coreEditor.inbound.sniffing.destOverride', { defaultValue: 'Dest override' })}</legend>
            <div className="flex flex-wrap gap-x-5 gap-y-2.5">
              {DEST_OVERRIDE_OPTIONS.map(protocol => (
                <label key={protocol} className="flex cursor-pointer items-center gap-2 text-xs font-medium uppercase">
                  <Checkbox
                    checked={overrides.includes(protocol)}
                    onCheckedChange={checked => patch({ destOverride: checked === true ? [...overrides, protocol] : overrides.filter(value => value !== protocol) })}
                  />
                  {protocol}
                </label>
              ))}
            </div>
          </fieldset>
          <SwitchField
            label={t('coreEditor.inbound.sniffing.metadataOnly', { defaultValue: 'Metadata only' })}
            checked={value?.metadataOnly === true}
            onChange={metadataOnly => patch({ metadataOnly })}
          />
          <SwitchField label={t('coreEditor.inbound.sniffing.routeOnly', { defaultValue: 'Route only' })} checked={value?.routeOnly === true} onChange={routeOnly => patch({ routeOnly })} />
          <StringListField
            label={t('coreEditor.inbound.sniffing.domainsExcluded', { defaultValue: 'Excluded domains' })}
            placeholder="full:example.org"
            value={cleanStringList(value?.domainsExcluded)}
            onChange={domainsExcluded => patch({ domainsExcluded })}
            t={t}
          />
          <StringListField
            label={t('coreEditor.inbound.sniffing.ipsExcluded', { defaultValue: 'Excluded IPs' })}
            placeholder="192.0.2.0/24"
            value={cleanStringList(value?.ipsExcluded)}
            onChange={ipsExcluded => patch({ ipsExcluded })}
            t={t}
          />
        </div>
      )}
    </div>
  )
}
