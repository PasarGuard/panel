import { cn } from '@/lib/utils'
import { useLayoutEffect, useRef, useState } from 'react'

function createDisplacementMap(canvas: HTMLCanvasElement, width: number, height: number) {
  const context = canvas.getContext('2d')
  if (!context || width < height || !height) return undefined
  canvas.width = width
  canvas.height = height

  const radius = height / 2
  const bevel = Math.min(18, radius * 0.56)
  const capWidth = Math.ceil(radius - 0.5)
  const image = context.createImageData(width, height)
  const pixels = image.data
  const rimBend = (distance: number) => {
    const depth = radius - distance
    if (depth < 0 || depth >= bevel || distance === 0) return 0
    return (Math.pow(1 - depth / bevel, 1.45) * 113) / distance
  }

  // Each row has a flat center and two mirrored end caps.
  for (let y = 0; y < height; y++) {
    const dy = y + 0.5 - radius
    const start = y * width * 4
    const centerGreen = 128 - dy * rimBend(Math.abs(dy))
    for (let x = capWidth; x < width - capWidth; x++) {
      const offset = start + x * 4
      pixels[offset] = 128
      pixels[offset + 1] = centerGreen
      pixels[offset + 3] = 255
    }
    for (let x = 0; x < capWidth; x++) {
      const dx = x + 0.5 - radius
      const bend = rimBend(Math.hypot(dx, dy))
      const green = 128 - dy * bend
      const left = start + x * 4
      const right = start + (width - x - 1) * 4
      pixels[left] = 128 - dx * bend
      pixels[right] = 128 + dx * bend
      pixels[left + 1] = pixels[right + 1] = green
      pixels[left + 3] = pixels[right + 3] = 255
    }
  }

  context.putImageData(image, 0, 0)
  return canvas.toDataURL()
}

export function MobileGlassBackdrop() {
  const layer = useRef<HTMLDivElement>(null)
  const [map, setMap] = useState<string>()

  useLayoutEffect(() => {
    const element = layer.current
    // This backdrop reference filter renders in Chromium. Other engines use the frosted surface.
    if (!element || !/Chrom(?:e|ium)\//.test(navigator.userAgent) || !CSS.supports('backdrop-filter', 'url(#pasarguard-mobile-glass)')) return
    const canvas = document.createElement('canvas')
    let width = 0
    let height = 0

    const observer = new ResizeObserver(([entry]) => {
      const nextWidth = Math.round(entry.contentRect.width)
      const nextHeight = Math.round(entry.contentRect.height)
      if (nextWidth === width && nextHeight === height) return
      width = nextWidth
      height = nextHeight
      setMap(createDisplacementMap(canvas, width, height))
    })

    observer.observe(element)
    return () => observer.disconnect()
  }, [])

  return (
    <>
      {map && (
        <svg aria-hidden="true" className="pointer-events-none absolute size-0">
          <defs>
            <filter id="pasarguard-mobile-glass" x="0%" y="0%" width="100%" height="100%" colorInterpolationFilters="sRGB">
              <feImage href={map} x="0%" y="0%" width="100%" height="100%" preserveAspectRatio="none" result="refractionMap" />
              <feGaussianBlur in="SourceGraphic" stdDeviation="0.8" edgeMode="duplicate" result="glass" />
              <feDisplacementMap in="glass" in2="refractionMap" scale="33" xChannelSelector="R" yChannelSelector="G" />
            </filter>
          </defs>
        </svg>
      )}
      <div
        ref={layer}
        aria-hidden="true"
        data-glass-backdrop={map ? 'refracted' : 'frosted'}
        className={cn(
          'pointer-events-none absolute inset-0 rounded-full bg-card/65 [background-image:linear-gradient(174deg,#ffffff80,transparent_46%,transparent_76%,#ffffff26)] shadow-[inset_0_1px_1px_#fffc,inset_0_-1px_2px_#0001] dark:bg-black/34 dark:[background-image:linear-gradient(174deg,#ffffff0e,transparent_34%,transparent_75%,#ffffff09)] dark:shadow-none',
          map
            ? '[backdrop-filter:blur(12px)_url(#pasarguard-mobile-glass)] dark:[backdrop-filter:url(#pasarguard-mobile-glass)]'
            : 'backdrop-blur-[12px] backdrop-saturate-125 dark:backdrop-blur-[2.5px]',
        )}
      />
    </>
  )
}
