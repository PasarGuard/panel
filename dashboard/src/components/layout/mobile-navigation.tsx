import { LiquidNavigation } from '@/components/layout/liquid-navigation/liquid-navigation'
import { matchesNavigationItem, matchesNavigationLink, type NavigationActivation, type NavigationItem } from '@/components/layout/navigation-items'
import { Button } from '@/components/ui/button'
import { useSidebar } from '@/components/ui/sidebar'
import type { NavigationStyle } from '@/lib/theme-color'
import { cn } from '@/lib/utils'
import { Ellipsis, type LucideIcon } from 'lucide-react'
import type { Ref } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router'

const featuredTitles = ['dashboard', 'users', 'hosts', 'settings.title', 'statistics', 'groups']

export function MobileNavigation({
  items,
  style,
  menuId,
  menuTriggerRef,
  showUpdate,
  pathname,
  selectionPath,
  activate,
}: {
  items: NavigationItem[]
  style: Exclude<NavigationStyle, 'classic'>
  menuId: string
  menuTriggerRef: Ref<HTMLButtonElement>
  showUpdate: boolean
  pathname: string
  selectionPath: string
  activate: NavigationActivation
}) {
  const { t } = useTranslation()
  const { openMobile, toggleSidebar } = useSidebar()
  const featured = featuredTitles.flatMap(title => items.find(item => item.title === title) ?? []).slice(0, 4)
  const liquid = style === 'liquid'
  const selection = featured.find(item => matchesNavigationItem(item, selectionPath))?.title ?? 'more'
  const controlClassName = cn(
    'group relative z-10 flex h-12 min-w-0 flex-1 flex-col items-center justify-center gap-1 px-0.5 text-[10px] leading-none font-medium text-muted-foreground outline-none max-[359px]:text-[9px] data-[selected=true]:font-semibold data-[selected=true]:text-foreground focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring motion-safe:transition-colors sm:h-13 sm:gap-2 sm:text-[11px]',
    liquid
      ? 'rounded-full hover:bg-primary/8 dark:group-data-[optics]/liquid:text-white/85 dark:group-data-[optics]/liquid:[text-shadow:0_1px_5px_#000b] dark:group-data-[optics]/liquid:hover:bg-white/8 dark:group-data-[optics]/liquid:focus-visible:ring-white/80 dark:group-data-[optics]/liquid:data-[selected=true]:text-white sm:flex-row'
      : 'rounded-lg hover:bg-muted motion-safe:transition-[color,background-color,scale] motion-safe:active:scale-95 sm:flex-row',
  )

  function face(Icon: LucideIcon, label: string) {
    return (
      <>
        <Icon aria-hidden="true" className="size-[18px] shrink-0 stroke-[1.65] sm:size-5" />
        <span className="max-w-full truncate">{label}</span>
        {!liquid && (
          <span
            aria-hidden="true"
            className="bg-primary absolute inset-x-1/4 top-0 h-0.5 scale-x-0 rounded-full opacity-0 group-data-[selected=true]:scale-x-100 group-data-[selected=true]:opacity-100 motion-safe:transition-[scale,opacity] motion-safe:duration-300"
          />
        )}
      </>
    )
  }

  const controls = (
    <>
      {featured.map(item => {
        const selected = selection === item.title
        const current = matchesNavigationItem(item, pathname)
        const label = t(item.title === 'dashboard' ? 'theme.navigation.home' : item.title)
        return (
          <Link
            key={item.title}
            to={item.url}
            aria-label={label}
            aria-current={current ? (matchesNavigationLink(item, pathname) ? 'page' : 'location') : undefined}
            data-selected={selected}
            data-liquid-item={item.title}
            data-liquid-current={selected ? '' : undefined}
            className={controlClassName}
            onClick={event => activate(event, item.url)}
          >
            {face(item.icon, label)}
          </Link>
        )
      })}
      <Button
        ref={menuTriggerRef}
        type="button"
        variant="ghost"
        aria-haspopup="dialog"
        aria-expanded={openMobile}
        aria-controls={openMobile ? menuId : undefined}
        data-selected={selection === 'more' || openMobile}
        data-liquid-item="more"
        data-liquid-current={selection === 'more' ? '' : undefined}
        className={controlClassName}
        onClick={toggleSidebar}
      >
        {face(Ellipsis, t('theme.navigation.more'))}
        {showUpdate && (
          <span className="bg-background absolute end-2.5 top-1.5 grid size-2.5 place-items-center rounded-full sm:end-3 sm:top-2" aria-label={t('version.newVersionAvailable')}>
            <span className="size-1.5 rounded-full bg-amber-500" />
          </span>
        )}
      </Button>
    </>
  )

  return (
    <nav
      aria-label={t('theme.navigation.menu')}
      data-navigation={style}
      className={cn(
        'fixed inset-x-0 bottom-0 z-30 lg:hidden',
        liquid
          ? 'pointer-events-none overflow-hidden pt-24 pr-[max(0.625rem,env(safe-area-inset-right))] pb-[calc(0.625rem+env(safe-area-inset-bottom))] pl-[max(0.625rem,env(safe-area-inset-left))]'
          : 'bg-background/95 border-border/80 border-t pr-[env(safe-area-inset-right)] pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)] shadow-[0_-6px_24px_-18px_#0005] backdrop-blur-lg',
      )}
    >
      {liquid ? (
        <div className={cn('pointer-events-auto mx-auto', featured.length <= 1 ? 'max-w-64' : featured.length === 2 ? 'max-w-80' : 'max-w-lg')}>
          <LiquidNavigation
            frame
            dockClassName="ring-border/70 relative flex w-full items-center gap-0.5 rounded-full p-1.5 shadow-[0_8px_24px_#0002] ring-1 dark:bg-card dark:ring-primary/30 dark:shadow-[0_14px_36px_#0006] dark:group-data-[optics]/liquid:bg-transparent dark:group-data-[optics]/liquid:ring-0"
          >
            {controls}
          </LiquidNavigation>
        </div>
      ) : (
        <div className="relative isolate mx-auto flex w-full max-w-xl items-center px-2 py-1">{controls}</div>
      )}
    </nav>
  )
}
