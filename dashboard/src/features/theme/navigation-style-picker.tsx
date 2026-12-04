import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group'
import useDirDetection from '@/hooks/use-dir-detection'
import { navigationStyles, type NavigationStyle } from '@/lib/theme-color'
import { cn } from '@/lib/utils'
import { Check, Menu } from 'lucide-react'
import { useId } from 'react'
import { useTranslation } from 'react-i18next'

function NavigationPreview({ style }: { style: NavigationStyle }) {
  const liquid = style === 'liquid'
  const classic = style === 'classic'

  return (
    <div
      aria-hidden="true"
      className={cn(
        'border-border/65 bg-muted/50 relative flex h-16 w-28 shrink-0 items-center justify-center gap-1.5 overflow-hidden rounded-lg border px-2 min-[600px]:h-22 min-[600px]:w-full min-[600px]:gap-2.5',
        liquid && 'from-primary/15 via-background to-accent bg-linear-to-br',
      )}
    >
      <div className="bg-background border-border relative flex h-9 w-14 overflow-hidden rounded-[5px] border shadow-sm min-[600px]:h-12 min-[600px]:w-20">
        <div
          className={cn(
            'border-border bg-muted flex w-1/3 shrink-0 flex-col gap-0.75 border-e px-0.75 py-1',
            liquid && 'border-primary/22 bg-primary/10 m-0.75 rounded-sm border',
            !classic && !liquid && 'bg-background',
          )}
        >
          <div className="bg-foreground/35 h-1 w-2/3 rounded-full" />
          <div className={cn('bg-primary/45 h-1 w-full rounded-[1px]', liquid && 'bg-primary/35 rounded-full', style === 'underline' && 'h-px')} />
          <div className="bg-foreground/12 h-0.5 w-4/5 rounded-full" />
        </div>
        <div className="flex min-w-0 flex-1 flex-col gap-1 p-1.5">
          <div className="bg-foreground/22 h-0.75 w-3/4 rounded-full" />
          <div className="bg-muted border-border/75 h-3 rounded-[2px] border min-[600px]:h-5" />
        </div>
      </div>
      <div className="bg-background border-border relative h-12 w-6 overflow-hidden rounded-[5px] border shadow-sm min-[600px]:h-15 min-[600px]:w-8">
        {classic && (
          <div className="border-border/65 bg-muted flex h-2 items-center justify-between border-b px-0.75">
            <span className="bg-foreground/30 h-0.5 w-1.5 rounded-full" />
            <Menu className="text-foreground/70 size-1.25" />
          </div>
        )}
        <div className="bg-muted m-0.75 h-4 rounded-[2px] min-[600px]:h-6" />
        {!classic && (
          <div
            className={cn(
              'border-border bg-card absolute inset-x-0 bottom-0 flex h-2 items-center justify-around border-t',
              liquid && 'border-primary/25 bg-primary/12 inset-x-0.75 bottom-0.75 rounded-full border',
            )}
          >
            <span className={cn('bg-primary/65 h-px w-1/4 rounded-full', liquid && 'h-0.75')} />
            <span className="bg-foreground/25 size-0.5 rounded-full" />
            <span className="bg-foreground/25 size-0.5 rounded-full" />
          </div>
        )}
      </div>
    </div>
  )
}

export function NavigationStylePicker({ value, onChange }: { value: NavigationStyle; onChange: (value: NavigationStyle) => void }) {
  const { t } = useTranslation()
  const direction = useDirDetection()
  const id = useId()

  return (
    <RadioGroup
      value={value}
      onValueChange={next => {
        const style = navigationStyles.find(option => option === next)
        if (style) onChange(style)
      }}
      dir={direction}
      aria-label={t('theme.navigation.title')}
      className="min-[600px]:grid-cols-3"
    >
      {navigationStyles.map(style => {
        const optionId = `${id}-${style}`
        return (
          <div key={style} className="relative min-w-0">
            <RadioGroupItem id={optionId} value={style} className="peer sr-only" aria-labelledby={`${optionId}-label`} aria-describedby={`${optionId}-description`} />
            <label
              htmlFor={optionId}
              className="border-border/75 bg-card hover:bg-muted/35 peer-data-[state=checked]:border-primary/65 peer-data-[state=checked]:bg-primary/5 peer-focus-visible:ring-ring flex h-full cursor-pointer items-center gap-3 rounded-xl border p-2 text-start peer-focus-visible:ring-2 motion-safe:transition-colors min-[600px]:flex-col min-[600px]:items-stretch min-[600px]:p-2.5"
            >
              <NavigationPreview style={style} />
              <span className="min-w-0 flex-1 space-y-1 px-0.5">
                <span className="flex items-center justify-between gap-1.5 text-sm font-semibold">
                  <span id={`${optionId}-label`}>{t(`theme.navigation.${style}.label`)}</span>
                  {value === style && <Check aria-hidden="true" className="text-primary size-3.5 shrink-0" />}
                </span>
                <span id={`${optionId}-description`} className="text-muted-foreground block text-xs leading-relaxed">
                  {t(`theme.navigation.${style}.description`)}
                </span>
              </span>
            </label>
          </div>
        )
      })}
    </RadioGroup>
  )
}
