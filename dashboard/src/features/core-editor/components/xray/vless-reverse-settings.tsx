import { Checkbox } from '@/components/ui/checkbox'
import { Switch } from '@/components/ui/switch'
import { StringListField, TrimmedTextField, type StreamFormT } from '@/features/core-editor/components/xray/stream-form-inputs'
import { cleanStringList, isPlainObject, SNIFFING_DEST_OVERRIDE_OPTIONS } from '@/features/core-editor/kit/stream-form-fields'

interface VlessReverseSettingsProps {
  reverse: Record<string, unknown> | undefined
  onChange: (reverse: Record<string, unknown> | undefined) => void
  t: StreamFormT
}

export function VlessReverseSettings({ reverse, onChange, t }: VlessReverseSettingsProps) {
  const sniffing = isPlainObject(reverse?.sniffing) ? reverse.sniffing : undefined
  const protocols = cleanStringList(sniffing?.destOverride)
  const patchSniffing = (patch: Record<string, unknown>) => onChange({ ...reverse, sniffing: { ...sniffing, ...patch } })

  return (
    <div className="space-y-4 rounded-md border p-4">
      <Toggle label={t('coreEditor.outbound.reverseSection', { defaultValue: 'Reverse proxy' })} checked={reverse !== undefined} onChange={enabled => onChange(enabled ? { tag: '' } : undefined)} />
      {reverse && (
        <>
          <TrimmedTextField
            label={t('coreEditor.outbound.reverseTag', { defaultValue: 'Reverse inbound tag' })}
            stored={reverse.tag}
            onValue={tag => onChange({ ...reverse, tag: tag ?? '' })}
            placeholder="r-inbound"
          />
          <Toggle
            label={t('coreEditor.inbound.sniffing.section', { defaultValue: 'Sniffing' })}
            checked={sniffing?.enabled === true}
            onChange={enabled => patchSniffing({ enabled, destOverride: sniffing?.destOverride ?? [...SNIFFING_DEST_OVERRIDE_OPTIONS] })}
          />
          {sniffing?.enabled === true && (
            <div className="space-y-4 border-t pt-4">
              <fieldset className="space-y-2">
                <legend className="text-sm">{t('coreEditor.inbound.sniffing.destOverride', { defaultValue: 'Dest override' })}</legend>
                <div className="flex flex-wrap gap-x-5 gap-y-2.5">
                  {SNIFFING_DEST_OVERRIDE_OPTIONS.map(protocol => (
                    <label key={protocol} className="flex cursor-pointer items-center gap-2 text-xs font-medium uppercase">
                      <Checkbox
                        checked={protocols.includes(protocol)}
                        onCheckedChange={checked => patchSniffing({ destOverride: checked === true ? [...protocols, protocol] : protocols.filter(p => p !== protocol) })}
                      />
                      {protocol}
                    </label>
                  ))}
                </div>
              </fieldset>
              <Toggle
                label={t('coreEditor.inbound.sniffing.metadataOnly', { defaultValue: 'Metadata only' })}
                checked={sniffing.metadataOnly === true}
                onChange={metadataOnly => patchSniffing({ metadataOnly })}
              />
              <Toggle label={t('coreEditor.inbound.sniffing.routeOnly', { defaultValue: 'Route only' })} checked={sniffing.routeOnly === true} onChange={routeOnly => patchSniffing({ routeOnly })} />
              <StringListField
                label={t('coreEditor.inbound.sniffing.domainsExcluded', { defaultValue: 'Excluded domains' })}
                placeholder="full:example.org"
                value={cleanStringList(sniffing.domainsExcluded)}
                onChange={domainsExcluded => patchSniffing({ domainsExcluded })}
                t={t}
              />
              <StringListField
                label={t('coreEditor.inbound.sniffing.ipsExcluded', { defaultValue: 'Excluded IPs' })}
                placeholder="192.0.2.0/24"
                value={cleanStringList(sniffing.ipsExcluded)}
                onChange={ipsExcluded => patchSniffing({ ipsExcluded })}
                t={t}
              />
            </div>
          )}
        </>
      )}
    </div>
  )
}

function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange: (checked: boolean) => void }) {
  return (
    <label className="flex cursor-pointer items-center justify-between gap-3 text-sm font-medium">
      {label}
      <Switch checked={checked} onCheckedChange={onChange} />
    </label>
  )
}
