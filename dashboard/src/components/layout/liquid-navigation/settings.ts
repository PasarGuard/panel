export type NavSettings = {
  style: 'Burst' | 'Orbit' | 'Cascade' | 'Stream'
  particleCount: number
  spread: number
  animationTime: number
  timeVariance: number
  gooeyness: number
  wobble: number
  frost: number
  tint: number
  reflection: number
}

// Meniscus uses these settings for its default droplet burst.
export const defaultSettings: NavSettings = {
  style: 'Burst',
  particleCount: 8,
  spread: 50,
  animationTime: 450,
  timeVariance: 200,
  gooeyness: 0.5,
  wobble: 0.5,
  frost: 0.3,
  tint: 0.5,
  reflection: 0.85,
}
