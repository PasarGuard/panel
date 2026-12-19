import { createGooeyMotion, DROP_COUNT, PILL_LIMIT } from './gooey-motion'
import { defaultSettings } from './settings'
import type { LensBounds } from './gooey-motion'
import { interpolateGlassPalette, toCanvasColor, type GlassPalette } from './palette'

const paletteTransitionDuration = 500

const vertexSource = `
  attribute vec2 a_position;
  varying vec2 v_uv;

  void main() {
    gl_Position = vec4(a_position, 0.0, 1.0);
    v_uv = a_position * vec2(0.5, -0.5) + 0.5;
  }
`

const fragmentSource = `
  precision highp float;

  varying vec2 v_uv;
  uniform vec2 u_size;
  uniform vec4 u_dock;
  uniform vec4 u_pills[${PILL_LIMIT}];
  uniform vec4 u_drops[${DROP_COUNT}];
  uniform vec2 u_tails[${DROP_COUNT}];
  uniform int u_dropCount;
  uniform vec2 u_material; // frost, reflection
  uniform vec4 u_tint;
  uniform vec3 u_shellColor;
  uniform vec3 u_highlight;
  uniform vec3 u_backdrop;
  uniform vec2 u_surface; // merge distance, frame visibility

  float capsule(vec2 p, vec2 halfSize) {
    p.x = max(abs(p.x) - (halfSize.x - halfSize.y), 0.0);
    return length(p) - halfSize.y;
  }

  float join(float a, float b, float radius) {
    float overlap = max(radius - abs(a - b), 0.0) / radius;
    return min(a, b) - overlap * overlap * radius * 0.25;
  }

  float liquid(vec2 p) {
    float distanceToGlass = 1000.0;
    for (int i = 0; i < ${PILL_LIMIT}; i++) {
      vec4 pill = u_pills[i];
      if (pill.w <= 0.0) break;
      distanceToGlass = join(distanceToGlass, capsule(p - pill.xy, pill.zw), u_surface.x);
    }
    for (int i = 0; i < ${DROP_COUNT}; i++) {
      if (i >= u_dropCount) break;
      vec4 drop = u_drops[i];
      vec2 tail = u_tails[i];
      vec2 local = p - drop.xy;
      float along = clamp(dot(-local, tail) / max(dot(tail, tail), 0.001), 0.0, 1.0);
      float distanceToDrop = length(local + tail * along) - drop.z;
      distanceToGlass = join(distanceToGlass, distanceToDrop, u_surface.x);
    }
    return distanceToGlass;
  }

  void main() {
    vec2 point = v_uv * u_size;
    vec2 dockPoint = point - u_dock.xy;
    float shell = capsule(dockPoint, u_dock.zw);
    if (u_surface.y < 0.5) shell = 1000.0;
    float pill = liquid(point);
    #ifdef USE_DERIVATIVES
      // Framebuffer Y points up, while the lens coordinates point down.
      vec2 slope = vec2(dFdx(pill), -dFdy(pill));
    #endif
    if (min(shell, pill) > 1.0) discard;
    vec3 color = vec3(0.0);
    float alpha = 1.0 - smoothstep(-0.65, 0.85, shell);
    float brightness = (u_shellColor.r + u_shellColor.g + u_shellColor.b) / 3.0;
    float isLight = smoothstep(0.24, 0.36, brightness);

    if (alpha > 0.0) {
      vec2 curve = vec2(dockPoint.x - clamp(dockPoint.x, -u_dock.z + u_dock.w, u_dock.z - u_dock.w), dockPoint.y);
      vec2 normal = curve / max(length(curve), 0.1);
      float bevel = exp(min(shell, 0.0) / 7.0);
      // Live page refraction is composited behind the canvas by the browser.
      color = mix(mix(u_backdrop * 0.88, u_shellColor, 0.28), u_shellColor, isLight);
      color += u_tint.rgb * 0.32 * bevel * (0.2 + 0.38 * max(-normal.y, 0.0));
      float upperRim = max(dot(normal, normalize(vec2(-0.37, -1.0))), 0.0);
      float lowerRim = max(dot(normal, normalize(vec2(0.49, 1.0))), 0.0);
      float edge = exp(-abs(shell + 0.7) * 1.2);
      float innerRim = exp(-abs(shell + 3.0) * 0.57);
      color += u_highlight * edge * (0.19 + 0.43 * upperRim + 0.19 * lowerRim);
      color += mix(u_tint.rgb, u_highlight, 0.56) * innerRim * (0.08 + 0.24 * lowerRim);
      alpha *= mix(0.52, 0.18, isLight) + mix(0.27, 0.50, isLight) * bevel;
    }

    if (pill < 0.9) {
      #ifndef USE_DERIVATIVES
        vec2 slope = vec2(liquid(point + vec2(1.0, 0.0)) - pill, liquid(point + vec2(0.0, 1.0)) - pill);
      #endif
      vec2 edgeDirection = normalize(slope + vec2(0.001));
      float depth = max(-pill, 0.0);
      float rim = exp(-depth / 6.0);
      vec3 frosted = mix(u_backdrop, vec3(0.76), u_material.x * 0.4);
      vec3 lens = mix(frosted * 0.9, u_tint.rgb, u_tint.a);
      float upperLight = max(dot(edgeDirection, vec2(-0.46, -0.89)), 0.0);
      float lowerLight = max(dot(edgeDirection, vec2(0.63, 0.77)), 0.0);
      lens += mix(u_tint.rgb, u_highlight, 0.36) * rim * (0.13 + 0.36 * upperLight);
      float rimReflection = u_material.y * mix(0.42, 1.0, u_surface.y);
      lens += rimReflection * u_highlight * exp(-abs(pill + 0.65) * 1.1)
              * (0.4 + 0.48 * upperLight + 0.19 * lowerLight);

      float coverage = 1.0 - smoothstep(-0.75, 0.85, pill);

      float pillAlpha = coverage * mix(0.8, 0.7, isLight);

      alpha = pillAlpha + alpha * (1.0 - pillAlpha);
      color = mix(color, lens, pillAlpha / max(alpha, 0.001));
    }
    gl_FragColor = vec4(color, alpha);
  }
`

type Elements = {
  stage: HTMLDivElement
  surface: HTMLDivElement
  canvas: HTMLCanvasElement
  fallback: HTMLCanvasElement
  dock: HTMLDivElement
  framed: boolean
}

export type Optics = {
  setPalette: (palette: GlassPalette) => void
  destroy: () => void
}

function compile(gl: WebGLRenderingContext, type: number, source: string) {
  const shader = gl.createShader(type)
  if (!shader) return null
  gl.shaderSource(shader, source)
  gl.compileShader(shader)
  if (gl.getShaderParameter(shader, gl.COMPILE_STATUS)) return shader
  gl.deleteShader(shader)
  return null
}

function createResources(gl: WebGLRenderingContext, framed: boolean) {
  const vertex = compile(gl, gl.VERTEX_SHADER, vertexSource)
  const derivatives = gl.getExtension('OES_standard_derivatives')
  const fragment =
    (derivatives && compile(gl, gl.FRAGMENT_SHADER, '#extension GL_OES_standard_derivatives : enable\n#define USE_DERIVATIVES\n' + fragmentSource)) || compile(gl, gl.FRAGMENT_SHADER, fragmentSource)
  const program = gl.createProgram()
  if (vertex && fragment && program) {
    gl.attachShader(program, vertex)
    gl.attachShader(program, fragment)
    gl.linkProgram(program)
  }
  gl.deleteShader(vertex)
  gl.deleteShader(fragment)
  if (!program || !gl.getProgramParameter(program, gl.LINK_STATUS)) {
    gl.deleteProgram(program)
    return null
  }

  const quad = gl.createBuffer()
  const position = gl.getAttribLocation(program, 'a_position')
  const uniform = (name: string) => gl.getUniformLocation(program, `u_${name}`)
  gl.useProgram(program)
  gl.bindBuffer(gl.ARRAY_BUFFER, quad)
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW)
  gl.enableVertexAttribArray(position)
  gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0)
  gl.uniform2f(uniform('material'), defaultSettings.frost, defaultSettings.reflection)
  gl.uniform2f(uniform('surface'), 0.1 + defaultSettings.gooeyness * 20, Number(framed))
  return {
    program,
    quad,
    size: uniform('size'),
    dock: uniform('dock'),
    pills: uniform('pills[0]'),
    drops: uniform('drops[0]'),
    tails: uniform('tails[0]'),
    dropCount: uniform('dropCount'),
    tint: uniform('tint'),
    shellColor: uniform('shellColor'),
    highlight: uniform('highlight'),
    backdrop: uniform('backdrop'),
  }
}

function paintTintedGlass(context: CanvasRenderingContext2D, motion: ReturnType<typeof createGooeyMotion>, palette: GlassPalette, shell?: LensBounds) {
  const highlight = toCanvasColor(palette.highlight)
  const backdrop = toCanvasColor(palette.backdrop)
  const tint = toCanvasColor(palette.tint)

  function paintCapsule(x: number, y: number, halfWidth: number, radius: number, framed = false) {
    const lightShell = framed && palette.appearance === 'light'
    const gradient = context.createLinearGradient(x, y - radius, x, y + radius)
    gradient.addColorStop(0, framed ? toCanvasColor(palette.highlight, lightShell ? 0.75 : 0.48) : highlight)
    gradient.addColorStop(framed ? 0.12 : 0.22, framed ? toCanvasColor(palette.backdrop, lightShell ? 0.18 : 0.5) : tint)
    gradient.addColorStop(0.69, framed ? toCanvasColor(palette.shell, lightShell ? 0.18 : 0.52) : backdrop)
    gradient.addColorStop(1, framed ? toCanvasColor(palette.highlight, 0.22) : tint)
    context.beginPath()
    if (typeof context.roundRect === 'function') {
      context.roundRect(x - halfWidth, y - radius, halfWidth * 2, radius * 2, radius)
    } else {
      const straight = halfWidth - radius
      context.arc(x + straight, y, radius, -Math.PI / 2, Math.PI / 2)
      context.arc(x - straight, y, radius, Math.PI / 2, Math.PI * 1.5)
      context.closePath()
    }
    context.fillStyle = gradient
    context.fill()
  }

  if (shell) paintCapsule(shell.x, shell.y, shell.halfWidth, shell.halfHeight, true)

  for (let index = 0; index < motion.pillData.length; index += 4) {
    const { pillData } = motion
    if (pillData[index + 3] === 0) break
    paintCapsule(pillData[index], pillData[index + 1], pillData[index + 2], pillData[index + 3])
  }
  for (let index = 0; index < motion.dropCount; index++) {
    const x = motion.dropData[index * 4]
    const y = motion.dropData[index * 4 + 1]
    const radius = motion.dropData[index * 4 + 2]
    const tailX = motion.tailData[index * 2]
    const tailY = motion.tailData[index * 2 + 1]
    const halfLength = Math.hypot(tailX, tailY) / 2
    context.save()
    context.translate(x - tailX / 2, y - tailY / 2)
    context.rotate(Math.atan2(tailY, tailX))
    paintCapsule(0, 0, radius + halfLength, radius)
    context.restore()
  }
}

export function mountOptics({ stage, surface, canvas, fallback, dock, framed }: Elements): Optics | null {
  const gl = canvas.getContext('webgl', { alpha: true, antialias: false, premultipliedAlpha: false })
  let resources = gl ? createResources(gl, framed) : null
  let fallbackContext = resources ? null : fallback.getContext('2d')
  if (!resources && !fallbackContext) return null

  let frame = 0
  let lastTime = 0
  let activeIndex = -1
  let palette: GlassPalette | undefined
  let uploadedPalette: GlassPalette | undefined
  let paletteTransition: { from: GlassPalette; to: GlassPalette; start: number } | undefined
  const droplets = createGooeyMotion()
  let width = 0
  let height = 0
  let shell: LensBounds = { x: 0, y: 0, halfWidth: 0, halfHeight: 0 }
  let geometryDirty = true
  const itemIndexes = new Map<string, number>()
  let itemBounds: (LensBounds | undefined)[] = []
  const preference = window.matchMedia('(prefers-reduced-motion: reduce)')
  const motionEnabled = () => !preference.matches
  const schedule = () => {
    if (!frame && (resources || fallbackContext)) frame = requestAnimationFrame(draw)
  }

  function changed(before: LensBounds | undefined, after: LensBounds | undefined) {
    if (!before || !after) return before !== after
    return before.x !== after.x || before.y !== after.y || before.halfWidth !== after.halfWidth || before.halfHeight !== after.halfHeight
  }

  function measure(forceDraw = false) {
    const stageBounds = surface.getBoundingClientRect()
    const dockBounds = dock.getBoundingClientRect()
    const nextShell = {
      x: dockBounds.left + dockBounds.width / 2 - stageBounds.left,
      y: dockBounds.top + dockBounds.height / 2 - stageBounds.top,
      halfWidth: dockBounds.width / 2,
      halfHeight: dockBounds.height / 2,
    }
    const geometryChanged = width !== stageBounds.width || height !== stageBounds.height || changed(shell, nextShell)
    width = stageBounds.width
    height = stageBounds.height
    shell = nextShell
    geometryDirty ||= geometryChanged
    const nextBounds: (LensBounds | undefined)[] = []
    let nextIndex = -1
    for (const item of dock.querySelectorAll<HTMLElement>('[data-liquid-item]')) {
      const id = item.dataset.liquidItem
      if (!id) continue
      const index = itemIndexes.get(id) ?? itemIndexes.size
      itemIndexes.set(id, index)
      const bounds = item.getBoundingClientRect()
      if (!bounds.width || !bounds.height) continue
      nextBounds[index] = {
        x: bounds.left + bounds.width / 2 - stageBounds.left,
        y: bounds.top + bounds.height / 2 - stageBounds.top,
        halfWidth: Math.max(0, bounds.width / 2 - 2),
        halfHeight: Math.min(bounds.height / 2, Math.max(0, bounds.width / 2 - 2)),
      }
      if (item.hasAttribute('data-liquid-current')) nextIndex = index
    }

    // A route can insert or reposition sidebar rows while droplets are in flight.
    const selectionChanged = nextIndex !== activeIndex
    const activeMoved = changed(itemBounds[activeIndex], nextBounds[nextIndex])
    if (selectionChanged) {
      if (motionEnabled() && nextIndex >= 0 && activeIndex >= 0) droplets.select(nextIndex, nextBounds, performance.now())
      else droplets.snap(nextIndex, nextBounds)
    } else {
      droplets.reposition(nextBounds)
    }
    activeIndex = nextIndex
    itemBounds = nextBounds
    // Reduce resolution for better performance - cap at 1.5x pixel ratio and lower total pixel budget
    const ratio = Math.min(window.devicePixelRatio || 1, 1.5, Math.sqrt(1200000 / Math.max(1, width * height)))
    const target = resources ? canvas : fallback
    const backingWidth = Math.max(1, Math.round(width * ratio))
    const backingHeight = Math.max(1, Math.round(height * ratio))
    const resized = target.width !== backingWidth || target.height !== backingHeight
    if (resized) {
      target.width = backingWidth
      target.height = backingHeight
      if (resources) gl?.viewport(0, 0, backingWidth, backingHeight)
    }
    if (selectionChanged || activeMoved || geometryChanged || resized || forceDraw) schedule()
  }

  function draw(time: number) {
    frame = 0
    const dt = lastTime ? Math.min(time - lastTime, 40) : 16
    if (!width || !height || !palette) return

    if (paletteTransition) {
      const progress = Math.min(1, Math.max(0, (time - paletteTransition.start) / paletteTransitionDuration))
      if (progress === 1) {
        palette = paletteTransition.to
        paletteTransition = undefined
      } else {
        const eased = progress * progress * (3 - 2 * progress)
        palette = interpolateGlassPalette(paletteTransition.from, paletteTransition.to, eased)
      }
    }

    const moving = droplets.render(time, dt)

    if (gl && resources) {
      gl.clear(gl.COLOR_BUFFER_BIT)
      if (shell.halfWidth && shell.halfHeight) {
        if (geometryDirty) {
          gl.uniform2f(resources.size, width, height)
          gl.uniform4f(resources.dock, shell.x, shell.y, shell.halfWidth, shell.halfHeight)
          geometryDirty = false
        }
        if (uploadedPalette !== palette) {
          gl.uniform4f(resources.tint, ...palette.tint, defaultSettings.tint)
          gl.uniform3f(resources.shellColor, ...palette.shell)
          gl.uniform3f(resources.highlight, ...palette.highlight)
          const backdrop = framed && palette.appearance === 'dark' ? [0, 0, 0] : palette.backdrop
          gl.uniform3f(resources.backdrop, backdrop[0], backdrop[1], backdrop[2])
          uploadedPalette = palette
        }
        gl.uniform4fv(resources.pills, droplets.pillData)
        if (droplets.dropCount) {
          gl.uniform4fv(resources.drops, droplets.dropData)
          gl.uniform2fv(resources.tails, droplets.tailData)
        }
        gl.uniform1i(resources.dropCount, droplets.dropCount)
        // Limit the shader to the area covered by the dock and moving drops.
        let left = framed ? shell.x - shell.halfWidth : width
        let top = framed ? shell.y - shell.halfHeight : height
        let right = framed ? shell.x + shell.halfWidth : 0
        let bottom = framed ? shell.y + shell.halfHeight : 0
        for (let i = 0; i < PILL_LIMIT * 4 && droplets.pillData[i + 3] > 0; i += 4) {
          const x = droplets.pillData[i]
          const y = droplets.pillData[i + 1]
          const halfWidth = droplets.pillData[i + 2]
          const halfHeight = droplets.pillData[i + 3]
          // Add smaller margin to prevent bleed
          left = Math.min(left, x - halfWidth - 2)
          top = Math.min(top, y - halfHeight - 2)
          right = Math.max(right, x + halfWidth + 2)
          bottom = Math.max(bottom, y + halfHeight + 2)
        }
        for (let i = 0; i < droplets.dropCount; i++) {
          const x = droplets.dropData[i * 4]
          const y = droplets.dropData[i * 4 + 1]
          // Reduce extent to prevent bleed
          const extent = droplets.dropData[i * 4 + 2] * 2.0 + 6
          left = Math.min(left, x - extent)
          top = Math.min(top, y - extent)
          right = Math.max(right, x + extent)
          bottom = Math.max(bottom, y + extent)
        }
        const sx = canvas.width / width
        const sy = canvas.height / height
        if (left < right && top < bottom) {
          gl.enable(gl.SCISSOR_TEST)
          // Tighter scissor margins to prevent bleed
          gl.scissor(Math.floor((left - 4) * sx), Math.floor((height - bottom - 4) * sy), Math.ceil((right - left + 9) * sx), Math.ceil((bottom - top + 9) * sy))
          gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4)
          gl.disable(gl.SCISSOR_TEST)
        }
      }
      if (stage.dataset.optics !== 'ready') stage.dataset.optics = 'ready'
    } else if (fallbackContext) {
      fallbackContext.setTransform(fallback.width / width, 0, 0, fallback.height / height, 0, 0)
      fallbackContext.clearRect(0, 0, width, height)
      paintTintedGlass(fallbackContext, droplets, palette, framed && shell.halfWidth > shell.halfHeight ? shell : undefined)
      if (stage.dataset.optics !== 'fallback') stage.dataset.optics = 'fallback'
    }

    const settling = moving || paletteTransition !== undefined
    lastTime = settling ? time : 0
    if (settling) schedule()
  }

  function changePreference() {
    if (!motionEnabled()) {
      droplets.snap(activeIndex, itemBounds)
      if (paletteTransition) {
        palette = paletteTransition.to
        paletteTransition = undefined
      }
    }
    schedule()
  }

  function loseContext(event: Event) {
    event.preventDefault()
    resources = null
    fallbackContext ??= fallback.getContext('2d')
    delete stage.dataset.optics
    measure(true)
  }

  function restoreContext() {
    if (!gl) return
    resources = createResources(gl, framed)
    geometryDirty = true
    uploadedPalette = undefined
    gl.viewport(0, 0, canvas.width, canvas.height)
    measure(true)
  }

  const observer = new ResizeObserver(() => measure())
  observer.observe(surface)
  observer.observe(dock)
  const selectionObserver = new MutationObserver(() => measure())
  selectionObserver.observe(dock, { attributes: true, attributeFilter: ['data-liquid-current', 'dir'], childList: true, subtree: true })
  canvas.addEventListener('webglcontextlost', loseContext)
  canvas.addEventListener('webglcontextrestored', restoreContext)
  preference.addEventListener('change', changePreference)
  measure()

  return {
    setPalette(next) {
      const target = paletteTransition?.to ?? palette
      if (target?.key === next.key) return
      if (palette?.appearance === next.appearance && !framed && motionEnabled()) {
        paletteTransition = { from: palette, to: next, start: performance.now() }
      } else {
        palette = next
        paletteTransition = undefined
      }
      schedule()
    },
    destroy() {
      cancelAnimationFrame(frame)
      observer.disconnect()
      selectionObserver.disconnect()
      canvas.removeEventListener('webglcontextlost', loseContext)
      canvas.removeEventListener('webglcontextrestored', restoreContext)
      preference.removeEventListener('change', changePreference)
      if (gl && resources) {
        gl.deleteBuffer(resources.quad)
        gl.deleteProgram(resources.program)
      }
      delete stage.dataset.optics
    },
  }
}
