type Rgb = readonly [number, number, number]
type GlassAppearance = 'light' | 'dark'

const shadow: Rgb = [0.045, 0.05, 0.065]
const light: Rgb = [1, 1, 1]

function rgb(hex: string): Rgb {
  const value = Number.parseInt(hex.slice(1), 16)
  return [(value >> 16) / 255, ((value >> 8) & 255) / 255, (value & 255) / 255]
}

function mix(from: Rgb, to: Rgb, amount: number): Rgb {
  return [from[0] + (to[0] - from[0]) * amount, from[1] + (to[1] - from[1]) * amount, from[2] + (to[2] - from[2]) * amount]
}

function neutralTone([red, green, blue]: Rgb): Rgb {
  const tone = red * 0.2126 + green * 0.7152 + blue * 0.0722
  return [tone, tone, tone]
}

export function toCanvasColor(color: Rgb, alpha = 1) {
  return `rgba(${color.map(channel => Math.round(channel * 255)).join(', ')}, ${alpha})`
}

export function createGlassPalette(surface: string, primary: string, appearance: GlassAppearance, dock: boolean) {
  const isLight = appearance === 'light'
  const primaryColor = rgb(primary)
  const base = rgb(surface)
  const accent = dock ? primaryColor : neutralTone(primaryColor)
  const surfaceColor = dock || isLight ? base : neutralTone(base)
  const shade = dock ? shadow : neutralTone(shadow)
  const shell = isLight ? surfaceColor : mix(mix(shade, surfaceColor, 0.15), accent, 0.16)
  return {
    key: `${appearance}:${dock}:${surface}:${primary}`,
    appearance,
    shell,
    backdrop: mix(shell, accent, isLight ? 0.15 : 0.24),
    tint: mix(shell, accent, isLight ? 0.24 : dock ? 0.66 : 0.44),
    highlight: mix(accent, light, isLight ? 0.83 : dock ? 0.73 : 0.56),
  }
}

export type GlassPalette = ReturnType<typeof createGlassPalette>

export function interpolateGlassPalette(from: GlassPalette, to: GlassPalette, amount: number): GlassPalette {
  return {
    key: to.key,
    appearance: to.appearance,
    shell: mix(from.shell, to.shell, amount),
    backdrop: mix(from.backdrop, to.backdrop, amount),
    tint: mix(from.tint, to.tint, amount),
    highlight: mix(from.highlight, to.highlight, amount),
  }
}
