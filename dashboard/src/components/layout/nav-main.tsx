import { LiquidNavigation } from '@/components/layout/liquid-navigation/liquid-navigation'
import { matchesNavigationItem, matchesNavigationLink, type NavigationActivation, type NavigationItem } from '@/components/layout/navigation-items'
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import {
  SidebarGroup,
  SidebarGroupLabel,
  SidebarMenu,
  SidebarMenuAction,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarMenuSub,
  SidebarMenuSubButton,
  SidebarMenuSubItem,
  useSidebar,
} from '@/components/ui/sidebar'
import useDirDetection from '@/hooks/use-dir-detection'
import type { NavigationStyle } from '@/lib/theme-color'
import { cn } from '@/lib/utils'
import { ChevronRight } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router'

type NavigationSelection = { pathname: string; selectionPath: string; activate: NavigationActivation }

const liquidRow =
  'text-foreground hover:text-foreground active:text-foreground data-[active=true]:text-foreground rounded-full hover:bg-black/4 focus-visible:ring-neutral-500/75 active:bg-black/8 data-[active=true]:bg-black/5 data-[active=true]:shadow-[0_1px_3px_#0000000b] data-[active=true]:before:hidden motion-safe:transition-[background-color,box-shadow] motion-safe:duration-300 motion-reduce:transition-none dark:hover:bg-white/4 dark:focus-visible:ring-neutral-400/75 dark:active:bg-white/8 dark:data-[active=true]:bg-white/6 dark:data-[active=true]:shadow-none'

function NavMainItem({ item, pathname, selectionPath, active, style, activate }: NavigationSelection & { item: NavigationItem; active: boolean; style: NavigationStyle }) {
  const { t } = useTranslation()
  const direction = useDirDetection()
  const { setOpenMobile, state, isMobile } = useSidebar()
  const [open, setOpen] = useState(active)
  const grouped = Boolean(item.items?.length)
  const showChildren = grouped && (isMobile || state === 'expanded')
  const liquid = style === 'liquid'
  const activeChild = liquid && active && showChildren && open ? item.items?.find(link => matchesNavigationLink(link, selectionPath)) : undefined
  const liquidCurrent = liquid && active && !activeChild
  const current = matchesNavigationLink(item, pathname) && !(showChildren && open && item.items?.some(link => matchesNavigationLink(link, pathname)))

  useEffect(() => {
    if (active) setOpen(true)
  }, [active])

  return (
    <Collapsible asChild open={open} onOpenChange={setOpen}>
      <SidebarMenuItem>
        <SidebarMenuButton
          asChild
          tooltip={{ children: t(item.title), side: direction === 'rtl' ? 'left' : 'right' }}
          isActive={liquid ? liquidCurrent : active}
          className={cn(
            'text-start focus-visible:ring-inset motion-reduce:transition-none',
            liquid && liquidRow,
            liquid && 'h-10 lg:h-9',
            style === 'underline' && 'hover:data-[active=true]:bg-sidebar-accent/55 h-10 rounded-lg data-[active=true]:bg-transparent data-[active=true]:before:hidden lg:h-9',
          )}
        >
          <Link
            to={item.url}
            aria-current={current ? 'page' : undefined}
            data-liquid-item={item.title}
            data-liquid-current={liquidCurrent ? '' : undefined}
            onClick={event => {
              if (!activate(event, item.url)) return
              if (grouped) setOpen(true)
              setOpenMobile(false)
            }}
          >
            <item.icon aria-hidden="true" className={style === 'underline' ? cn('motion-safe:transition-transform motion-safe:duration-300', active && 'scale-110') : undefined} />
            <span className="relative max-w-full min-w-0 truncate">
              {t(item.title)}
              {style === 'underline' && (
                <span
                  aria-hidden="true"
                  className={cn(
                    'bg-primary/75 absolute inset-x-0 bottom-0 h-px origin-left rounded-full motion-safe:transition-[scale,opacity] motion-safe:duration-300 rtl:origin-right',
                    active ? 'scale-x-100 opacity-100' : 'scale-x-0 opacity-0',
                  )}
                />
              )}
            </span>
            {style === 'underline' && active && (
              <span aria-hidden="true" className="bg-primary absolute start-0 top-1/2 hidden h-3 w-0.5 -translate-y-1/2 rounded-full group-data-[collapsible=icon]:block" />
            )}
          </Link>
        </SidebarMenuButton>
        {grouped && (
          <>
            <CollapsibleTrigger asChild>
              <SidebarMenuAction
                className={cn(
                  'data-[state=open]:rotate-90 motion-reduce:transition-none data-[state=open]:rtl:-rotate-90',
                  style !== 'classic' && 'peer-data-[size=default]/menu-button:top-2.5 lg:peer-data-[size=default]/menu-button:top-2',
                  liquid && 'text-foreground',
                )}
                aria-label={t('theme.navigation.toggleGroup', { group: t(item.title) })}
              >
                <ChevronRight className="rtl:rotate-180" />
              </SidebarMenuAction>
            </CollapsibleTrigger>
            <CollapsibleContent
              className={style === 'underline' ? 'motion-safe:data-[state=open]:animate-in motion-safe:data-[state=open]:fade-in-0 overflow-hidden motion-safe:duration-200' : undefined}
            >
              <SidebarMenuSub className={style !== 'classic' ? 'my-1.5' : undefined}>
                {item.items?.map(link => {
                  const selected = matchesNavigationLink(link, pathname)
                  const liquidSelected = activeChild === link
                  return (
                    <SidebarMenuSubItem key={link.title}>
                      <SidebarMenuSubButton
                        asChild
                        className={cn('flex h-8 items-center gap-2', style !== 'classic' && 'lg:h-7', liquid && liquidRow, liquid && '[&>svg]:text-current')}
                        isActive={liquid ? liquidSelected : selected}
                      >
                        <Link
                          to={link.url}
                          aria-current={selected ? 'page' : undefined}
                          data-liquid-item={`${item.title}/${link.title}`}
                          data-liquid-current={liquidSelected ? '' : undefined}
                          onClick={event => {
                            if (activate(event, link.url)) setOpenMobile(false)
                          }}
                        >
                          <link.icon aria-hidden="true" />
                          <span>{t(link.title)}</span>
                        </Link>
                      </SidebarMenuSubButton>
                    </SidebarMenuSubItem>
                  )
                })}
              </SidebarMenuSub>
            </CollapsibleContent>
          </>
        )}
      </SidebarMenuItem>
    </Collapsible>
  )
}

export function NavMain({ items, style, pathname, selectionPath, activate }: NavigationSelection & { items: NavigationItem[]; style: NavigationStyle }) {
  const { t } = useTranslation()
  const selection = items.find(item => matchesNavigationItem(item, selectionPath))?.title
  const menu = (
    <SidebarMenu className={style === 'underline' ? 'gap-0.5' : undefined}>
      {items.map(item => (
        <NavMainItem key={item.title} item={item} pathname={pathname} selectionPath={selectionPath} active={item.title === selection} style={style} activate={activate} />
      ))}
    </SidebarMenu>
  )

  return (
    <nav aria-label={t('theme.navigation.menu')}>
      <SidebarGroup>
        <SidebarGroupLabel className={style !== 'classic' ? 'text-[10px] font-semibold tracking-[0.16em] uppercase' : undefined}>{t('platform')}</SidebarGroupLabel>
        {style === 'liquid' ? <LiquidNavigation>{menu}</LiquidNavigation> : menu}
      </SidebarGroup>
    </nav>
  )
}
