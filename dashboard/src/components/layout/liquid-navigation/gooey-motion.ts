import { defaultSettings, type NavSettings } from './settings'

export const PILL_LIMIT = 3
export const DROP_COUNT = 20

export type LensBounds = { x: number; y: number; halfWidth: number; halfHeight: number }
type Point = { x: number; y: number }
type Flight = {
  origin: number
  massAtOrigin: number
  start: number
  duration: number
  radius: number
  carried: boolean
  curve: [Point, Point, Point, Point]
}

const DEPARTURE = 90
const ARRIVAL = 120
const clamp = (t: number) => Math.min(1, Math.max(0, t))
const ease = (t: number) => t * t * (3 - 2 * t)
const random = (min: number, max: number) => min + (max - min) * Math.random()

function curvePoint([a, b, c, d]: Flight['curve'], t: number): Point {
  const s = 1 - t
  const first = s * s * s
  const second = 3 * s * s * t
  const third = 3 * s * t * t
  const fourth = t * t * t
  return {
    x: a.x * first + b.x * second + c.x * third + d.x * fourth,
    y: a.y * first + b.y * second + c.y * third + d.y * fourth,
  }
}

function positionAt(flight: Flight, now: number) {
  const t = clamp((now - flight.start) / flight.duration)
  return curvePoint(flight.curve, flight.carried ? t : ease(t))
}

function progress(flight: Flight, now: number) {
  const elapsed = now - flight.start
  const left = flight.massAtOrigin * (1 - ease(clamp(elapsed / DEPARTURE)))
  const landed = ease(clamp((elapsed - flight.duration) / ARRIVAL))
  return { left, landed }
}

function offset(center: Point, angle: number, length: number): Point {
  return { x: center.x + Math.cos(angle) * length, y: center.y + Math.sin(angle) * length }
}

function inside(lens: LensBounds, horizontal: number, vertical: number): Point {
  return { x: lens.x + random(-horizontal, horizontal) * lens.halfWidth, y: lens.y + random(-vertical, vertical) * lens.halfHeight }
}

export function createGooeyMotion() {
  const pillData = new Float32Array(PILL_LIMIT * 4)
  const dropData = new Float32Array(DROP_COUNT * 4)
  const tailData = new Float32Array(DROP_COUNT * 2)
  const pills = new Map<number, { scale: number; speed: number }>()
  let flights: Flight[] = []
  let selected = 0
  let bounds: (LensBounds | undefined)[] = []
  let count = 0
  let settings = defaultSettings

  function snap(index: number, rects: typeof bounds) {
    bounds = rects
    selected = index
    flights = []
    pills.clear()
    if (bounds[index]) pills.set(index, { scale: 1, speed: 0 })
  }

  function select(index: number, rects: typeof bounds, now: number) {
    const origin = bounds[selected]
    const destination = rects[index]
    if (!origin || !destination) {
      snap(index, rects)
      return
    }
    bounds = rects
    if (index === selected) return
    const reach = Math.max(0, Math.min(120, settings.spread))
    const total = Math.max(1, Math.min(DROP_COUNT, Math.round(settings.particleCount)))
    const rotation = random(0, Math.PI * 2)
    const previous = selected

    flights = Array.from({ length: total }, (_, slot) => {
      const flight = flights[slot]
      const state = flight && progress(flight, now)
      const flying = Boolean(flight && state && 1 - state.left - state.landed > 0.015)
      const departing = flight && state && state.left > 0
      const source = departing ? flight.origin : previous
      const startPoint = flight ? positionAt(flight, now) : inside(origin, 0.58, 0.33)
      const endPoint = inside(destination, 0.42, 0.2)
      const duration = Math.max(100, settings.animationTime * 0.78 + random(-0.35, 0.35) * settings.timeVariance)
      const angle = rotation + (slot / total) * Math.PI * 2 + random(-0.18, 0.18)
      let firstHandle = offset(startPoint, angle, reach * random(1.35, 2.05))
      let incoming = offset(endPoint, angle + random(-1.15, 1.15), reach * random(1.05, 1.7))
      if (settings.style === 'Orbit') {
        const sign = slot % 2 ? 1 : -1
        firstHandle = { x: startPoint.x, y: startPoint.y + sign * reach * 1.7 }
        incoming = { x: endPoint.x, y: endPoint.y + sign * reach * 1.7 }
      } else if (settings.style === 'Cascade') {
        firstHandle = { x: startPoint.x, y: startPoint.y - reach * (1 + slot / total) }
        incoming = { x: endPoint.x, y: endPoint.y - reach * 0.6 }
      } else if (settings.style === 'Stream') {
        firstHandle = { x: startPoint.x + (endPoint.x - startPoint.x) * 0.42, y: startPoint.y + reach * 0.18 }
        incoming = { x: endPoint.x, y: endPoint.y - reach * 0.18 }
      }
      if (flight && flying) {
        const before = positionAt(flight, now - 12)
        const tangent = Math.min(4.5, duration / 36)
        firstHandle = { x: startPoint.x + (startPoint.x - before.x) * tangent, y: startPoint.y + (startPoint.y - before.y) * tangent }
      }

      return {
        origin: source,
        massAtOrigin: state ? state.left + state.landed : 1,
        start: now + (flying ? 0 : settings.style === 'Cascade' || settings.style === 'Stream' ? (slot / total) * settings.animationTime * 0.45 : random(0, settings.animationTime * 0.16)),
        duration,
        radius: flight?.radius ?? origin.halfHeight * random(0.4, 0.55),
        carried: flying,
        curve: [startPoint, firstHandle, incoming, endPoint],
      }
    })
    selected = index
  }

  function render(now: number, step: number) {
    const masses = new Map<number, number>()
    const deposit = (index: number, amount: number) => {
      if (amount > 0) masses.set(index, (masses.get(index) ?? 0) + amount)
    }

    count = 0
    for (const flight of flights) {
      const { left, landed } = progress(flight, now)
      deposit(flight.origin, left / flights.length)
      deposit(selected, landed / flights.length)
      const radius = flight.radius * Math.max(0, 1 - left - landed)
      if (radius < 0.2) continue

      const { x, y } = positionAt(flight, now)
      const before = positionAt(flight, now - 18)
      const distance = Math.hypot(x - before.x, y - before.y)
      const tail = Math.min(1, (radius * 1.35) / Math.max(distance, 0.01))
      dropData.set([x, y, radius, 0], count * 4)
      tailData.set([(x - before.x) * tail, (y - before.y) * tail], count * 2)
      count++
    }

    if (!flights.length || flights.every(flight => now >= flight.start + flight.duration + ARRIVAL)) {
      flights = []
      masses.set(selected, 1)
    }

    for (const index of masses.keys()) {
      if (!pills.has(index)) pills.set(index, { scale: 0, speed: 0 })
    }

    let moving = flights.length > 0
    const substeps = Math.max(1, Math.ceil(step / 4))
    const dt = step / substeps / 1000
    for (const [index, state] of pills) {
      const goal = masses.get(index) ?? 0
      // Small integration steps keep the spring stable on slower displays.
      for (let n = 0; n < substeps; n++) {
        state.speed += ((goal - state.scale) * 700 - (52 - 40 * settings.wobble) * state.speed) * dt
        state.scale += state.speed * dt
      }
      if (Math.abs(goal - state.scale) > 0.0015 || Math.abs(state.speed) > 0.018) moving = true
      else {
        if (goal === 0) pills.delete(index)
        state.scale = goal
        state.speed = 0
      }
    }

    pillData.fill(0)
    let slot = 0
    for (const [index, state] of [...pills].sort((a, b) => b[1].scale - a[1].scale)) {
      if (slot === PILL_LIMIT) break
      const lens = bounds[index]
      if (!lens || state.scale < 0.006) continue
      const halfHeight = lens.halfHeight * Math.min(1.1, state.scale ** 0.4)
      const halfWidth = Math.max(halfHeight, lens.halfWidth * state.scale ** 0.73)
      pillData.set([lens.x, lens.y, halfWidth, halfHeight], slot++ * 4)
    }
    return moving
  }

  return {
    configure(value: NavSettings) {
      settings = value
    },
    reposition(rects: typeof bounds) {
      const previous = bounds[selected]
      const next = rects[selected]
      if (previous && next) {
        const dx = next.x - previous.x
        const dy = next.y - previous.y
        if (dx || dy) {
          for (const { curve } of flights) {
            // Keep the departure intact while the destination follows the layout.
            curve[2].x += dx
            curve[2].y += dy
            curve[3].x += dx
            curve[3].y += dy
          }
        }
      }
      bounds = rects
    },
    snap,
    select,
    render,
    pillData,
    dropData,
    tailData,
    get dropCount() {
      return count
    },
  }
}
