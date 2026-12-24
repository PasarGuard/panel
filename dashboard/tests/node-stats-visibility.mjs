// From dashboard/, build with VITE_BASE_API=http://test.local, then run
// node tests/node-stats-visibility.mjs [build-directory] with Playwright Chromium.
import assert from 'node:assert/strict'
import { resolve, sep } from 'node:path'
import { chromium } from 'playwright'

const root = resolve(process.argv[2] || 'build')
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM || undefined })

try {
  const page = await browser.newPage({ serviceWorkers: 'block' })
  const requests = []
  const errors = []
  const sample = { mem_total: 4000, mem_used: 1000, cpu_cores: 4, cpu_usage: 25, incoming_bandwidth_speed: 100, outgoing_bandwidth_speed: 200, uptime: 92 }
  page.on('pageerror', error => errors.push(error.message))
  await page.addInitScript(() => localStorage.setItem('token', 'mock'))
  await page.route('**/*', route => {
    const { origin, pathname } = new URL(route.request().url())
    if (origin !== 'http://test.local') return route.abort()
    if (!pathname.startsWith('/api/')) {
      const file = resolve(root, pathname === '/' ? 'index.html' : '.' + pathname)
      return file.startsWith(root + sep) ? route.fulfill({ path: file }) : route.abort()
    }
    if (pathname === '/api/admin') {
      const role = { name: 'observer', is_owner: false, permissions: { nodes: { stats: true, read_simple: true } }, limits: {}, features: {}, access: {} }
      return route.fulfill({ json: { id: 1, username: 'test', status: 'active', role } })
    }
    if (pathname.includes('/realtime_stats')) {
      if (pathname.endsWith('/stream')) {
        requests.push('stream')
        // One valid event followed by EOF makes the hook fall back to polling.
        return route.fulfill({ contentType: 'text/event-stream', body: 'data: ' + JSON.stringify(sample) + '\n\n' })
      }
      requests.push('poll')
      return route.fulfill({ json: sample })
    }
    if (pathname.includes('/nodes')) {
      return route.fulfill({ json: { nodes: [{ id: 7, name: 'Test node', status: 'connected' }], total: 1 } })
    }
    return route.fulfill({ json: {} })
  })

  const setHidden = hidden =>
    page.evaluate(value => {
      Object.defineProperty(document, 'hidden', { value, configurable: true })
      Object.defineProperty(document, 'visibilityState', { value: value ? 'hidden' : 'visible', configurable: true })
      document.dispatchEvent(new Event('visibilitychange'))
    }, hidden)
  const waitForPoll = () => page.waitForResponse(/realtime_stats$/, { timeout: 12000 })
  await Promise.all([waitForPoll(), page.goto('http://test.local/#/statistics')])
  assert.deepEqual(requests.slice(0, 2), ['stream', 'poll'])
  for (let cycle = 0; cycle < 2; cycle++) {
    await setHidden(true)
    const pausedAt = requests.length
    await page.waitForTimeout(1800) // Longer than the 1.5-second polling interval.
    assert.equal(requests.length, pausedAt)
    await Promise.all([waitForPoll(), setHidden(false)])
    await page.waitForTimeout(250)
    assert.equal(requests.filter(request => request === 'stream').length, 1)
  }
  assert.deepEqual(errors, [])
} finally {
  await browser.close()
}
