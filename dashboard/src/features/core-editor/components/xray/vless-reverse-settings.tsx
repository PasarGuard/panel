import { SniffingFields } from '@/features/core-editor/components/xray/sniffing-fields'
import { SwitchField, TrimmedTextField, type StreamFormT } from '@/features/core-editor/components/xray/stream-form-inputs'
import { isPlainObject } from '@/features/core-editor/kit/stream-form-fields'
import type { Sniffing } from '@pasarguard/xray-config-kit'

interface VlessReverseSettingsProps {
  reverse: Record<string, unknown> | undefined
  onChange: (reverse: Record<string, unknown> | undefined) => void
  t: StreamFormT
}

export function VlessReverseSettings({ reverse, onChange, t }: VlessReverseSettingsProps) {
  const sniffing = isPlainObject(reverse?.sniffing) ? (reverse.sniffing as Partial<Sniffing>) : undefined

  return (
    <div className="space-y-4 rounded-md border p-4">
      <SwitchField
        label={t('coreEditor.outbound.reverseSection', { defaultValue: 'Reverse proxy' })}
        checked={reverse !== undefined}
        onChange={enabled => onChange(enabled ? { tag: '' } : undefined)}
      />
      {reverse && (
        <>
          <TrimmedTextField
            label={t('coreEditor.outbound.reverseTag', { defaultValue: 'Reverse inbound tag' })}
            stored={reverse.tag}
            onValue={tag => onChange({ ...reverse, tag: tag ?? '' })}
            placeholder="r-inbound"
          />
          <SniffingFields label={t('coreEditor.inbound.sniffing.section', { defaultValue: 'Sniffing' })} value={sniffing} onChange={sniffing => onChange({ ...reverse, sniffing })} t={t} />
        </>
      )}
    </div>
  )
}
