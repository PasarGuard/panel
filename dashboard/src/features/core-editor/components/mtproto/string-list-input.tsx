import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Plus, Trash2 } from 'lucide-react'
import { useTranslation } from 'react-i18next'

/** Rows of text inputs with add and remove buttons; the parent owns the list. */
export function StringListInput({
  values,
  onChange,
  onRemove,
  disabled,
  placeholder,
  ariaLabel,
  invalidIndexes,
}: {
  values: readonly string[]
  onChange: (next: string[]) => void
  onRemove?: (index: number) => void
  disabled?: boolean
  placeholder?: string
  ariaLabel: string
  /** Rows to mark as invalid. */
  invalidIndexes?: readonly number[]
}) {
  const { t } = useTranslation()
  return (
    <div className="space-y-2">
      {values.map((value, index) => (
        <div key={index} className="flex items-center gap-2">
          <Input
            className="h-10"
            dir="ltr"
            disabled={disabled}
            value={value}
            placeholder={placeholder}
            aria-label={ariaLabel}
            isError={invalidIndexes?.includes(index)}
            onChange={e => onChange(values.map((item, i) => (i === index ? e.target.value : item)))}
          />
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="shrink-0"
            disabled={disabled}
            aria-label={t('coreEditor.mtproto.remove', { defaultValue: 'Remove' })}
            onClick={() => (onRemove ? onRemove(index) : onChange(values.filter((_, i) => i !== index)))}
          >
            <Trash2 className="h-4 w-4" />
          </Button>
        </div>
      ))}
      <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={() => onChange([...values, ''])}>
        <Plus className="h-4 w-4" />
        {t('coreEditor.mtproto.addEntry', { defaultValue: 'Add' })}
      </Button>
    </div>
  )
}
