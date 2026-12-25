import { useCallback, useEffect, useRef, useMemo, useState, memo } from 'react'
import { useLocation } from 'react-router'
import { useTheme } from '@/app/providers/theme-provider'
import { composeTheme } from '@/constants/color-themes'
import { applyThemeCustomization, hslCssToHex } from '@/lib/theme-color'
import LoadingBar from 'react-top-loading-bar'

const shouldIgnoreRoute = (pathname: string): boolean => {
  const IGNORED_ROUTE_PATTERNS = [/^\/settings\/(general|notifications|subscriptions|telegram|webhook|cleanup|theme)$/, /^\/nodes\/(cores|logs)$/]

  const shouldIgnore = IGNORED_ROUTE_PATTERNS.some(pattern => pattern.test(pathname))

  if (process.env.NODE_ENV === 'development') {
  }

  return shouldIgnore
}

declare global {
  interface Window {
    resetLoadingBarInitialState?: () => void
  }
}

interface TopLoadingBarProps {
  height?: number
  color?: string
  shadow?: boolean
  className?: string
}

function TopLoadingBar({ height = 3, color, shadow = false, className = '' }: TopLoadingBarProps) {
  const [progress, setProgress] = useState(0)
  const completeTimeoutRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const progressIntervalRef = useRef<ReturnType<typeof setInterval> | undefined>(undefined)
  const lastLocationRef = useRef('')
  const { resolvedTheme, customization, colorTheme } = useTheme()
  const location = useLocation()

  const pathname = useMemo(() => location.pathname, [location.pathname])

  const clearTimers = useCallback(() => {
    if (completeTimeoutRef.current) {
      clearTimeout(completeTimeoutRef.current)
      completeTimeoutRef.current = undefined
    }

    if (progressIntervalRef.current) {
      clearInterval(progressIntervalRef.current)
      progressIntervalRef.current = undefined
    }
  }, [])

  const complete = useCallback(() => {
    clearTimers()
    setProgress(100)
  }, [clearTimers])

  const start = useCallback(() => {
    clearTimers()
    setProgress(20)

    progressIntervalRef.current = setInterval(() => {
      setProgress(current => {
        if (current >= 90) return current
        return Math.min(current + Math.max(2, (90 - current) * 0.18), 90)
      })
    }, 180)

    completeTimeoutRef.current = setTimeout(() => {
      complete()
    }, 800)
  }, [clearTimers, complete])

  const primaryColor = useMemo(() => {
    if (color) return color

    const vars = applyThemeCustomization(composeTheme(customization.baseColor, colorTheme, resolvedTheme), customization)
    return hslCssToHex(vars['--primary'] ?? '') ?? (resolvedTheme === 'dark' ? '#3b82f6' : '#2563eb')
  }, [color, resolvedTheme, colorTheme, customization])

  useEffect(() => {
    const currentPath = location.pathname + location.search

    if (currentPath !== lastLocationRef.current && lastLocationRef.current !== '') {
      if ((window as any).resetLoadingBarInitialState) {
        ;(window as any).resetLoadingBarInitialState()
      }
    }

    lastLocationRef.current = currentPath

    if (shouldIgnoreRoute(pathname)) {
      complete()
    } else {
      start()
    }

    return clearTimers
  }, [clearTimers, complete, pathname, location.pathname, location.search, start])

  useEffect(() => {
    return clearTimers
  }, [clearTimers])

  const loadingBarProps = useMemo(
    () => ({
      progress,
      color: primaryColor,
      height,
      shadow,
      className: `${className} pointer-events-none [direction:ltr] !top-[env(safe-area-inset-top)]`,
      onLoaderFinished: () => setProgress(0),
      waitingTime: 0,
      transitionTime: 200,
    }),
    [progress, primaryColor, height, shadow, className],
  )

  return (
    <div dir="ltr">
      <LoadingBar {...loadingBarProps} />
    </div>
  )
}

export { TopLoadingBar }

export default memo(TopLoadingBar)
