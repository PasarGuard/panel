import { useTheme } from '@/app/providers/theme-provider'
import { composeTheme } from '@/constants/color-themes'
import useDirDetection from '@/hooks/use-dir-detection'
import { applyThemeCustomization, resolveTokenHex } from '@/lib/theme-color'
import { cn } from '@/lib/utils'
import { useLayoutEffect, useMemo, useRef, type ReactNode } from 'react'
import { MobileGlassBackdrop } from './mobile-glass-backdrop'
import { mountOptics, type Optics } from './optics'
import { createGlassPalette } from './palette'

export function LiquidNavigation({ frame = false, dockClassName, children }: { frame?: boolean; dockClassName?: string; children: ReactNode }) {
  const direction = useDirDetection()
  const { colorTheme, customization, resolvedTheme } = useTheme()
  const palette = useMemo(() => {
    const vars = applyThemeCustomization(composeTheme(customization.baseColor, colorTheme, resolvedTheme), customization)
    const surfaceToken = resolvedTheme === 'light' ? '--card' : '--sidebar-background'
    return createGlassPalette(resolveTokenHex(vars, surfaceToken), resolveTokenHex(vars, '--primary'), resolvedTheme, frame)
  }, [colorTheme, customization, frame, resolvedTheme])
  const stage = useRef<HTMLDivElement>(null)
  const surface = useRef<HTMLDivElement>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const fallback = useRef<HTMLCanvasElement>(null)
  const dock = useRef<HTMLDivElement>(null)
  const optics = useRef<Optics | null>(null)

  useLayoutEffect(() => {
    if (!stage.current || !surface.current || !canvas.current || !fallback.current || !dock.current) return
    const renderer = mountOptics({
      stage: stage.current,
      surface: surface.current,
      canvas: canvas.current,
      fallback: fallback.current,
      dock: dock.current,
      framed: frame,
    })
    optics.current = renderer
    return () => {
      renderer?.destroy()
      optics.current = null
    }
  }, [frame])

  useLayoutEffect(() => {
    optics.current?.setPalette(palette)
  }, [palette, frame])

  return (
    <div ref={stage} className="group/liquid relative isolate">
      {frame && <MobileGlassBackdrop />}
      <div
        ref={surface}
        aria-hidden="true"
        className={cn('pointer-events-none absolute', frame ? '-inset-x-3 -top-24 -bottom-[calc(0.625rem+env(safe-area-inset-bottom))] min-[540px]:-inset-x-12' : '-inset-x-2 -inset-y-16')}
      >
        <canvas ref={canvas} className="invisible absolute inset-0 size-full group-data-[optics=ready]/liquid:visible" />
        <canvas ref={fallback} className="invisible absolute inset-0 size-full group-data-[optics=fallback]/liquid:visible" />
      </div>
      <div ref={dock} dir={direction} className={dockClassName}>
        {children}
      </div>
    </div>
  )
}
