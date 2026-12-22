import type { LucideIcon } from 'lucide-react'
import { useEffect, useState, type MouseEvent } from 'react'
import { matchPath, useLocation, useNavigation } from 'react-router'

type NavigationLink = {
  title: string
  url: string
  icon: LucideIcon
  matchPrefix?: boolean
  aliases?: string[]
}

export type NavigationItem = NavigationLink & { items?: NavigationLink[] }

export function matchesNavigationLink(item: NavigationLink, pathname: string) {
  return Boolean(matchPath({ path: item.url, end: !item.matchPrefix }, pathname) || item.aliases?.some(alias => matchPath(alias, pathname)))
}

export function matchesNavigationItem(item: NavigationItem, pathname: string) {
  return matchesNavigationLink(item, pathname) || Boolean(item.items?.some(link => matchesNavigationLink(link, pathname)))
}

export type NavigationActivation = (event: MouseEvent<HTMLAnchorElement>, pathname: string) => boolean

export function useNavigationSelection(liquid: boolean) {
  const location = useLocation()
  const { location: pendingLocation } = useNavigation()
  const [intent, setIntent] = useState<{ pathname: string; origin: string; pending: string | undefined }>()
  const preview = intent && intent.origin === location.key && intent.pending === pendingLocation?.key ? intent.pathname : undefined

  useEffect(() => {
    setIntent(undefined)
  }, [location.key])

  const activate: NavigationActivation = (event, pathname) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false

    // Keep this update on the click so loading a lazy route cannot defer the glass with it.
    if (liquid) setIntent({ pathname, origin: location.key, pending: pendingLocation?.key })
    return true
  }

  return {
    pathname: location.pathname,
    selectionPath: liquid ? (preview ?? pendingLocation?.pathname ?? location.pathname) : location.pathname,
    activate,
  }
}
