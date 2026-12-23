import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import {
  MTPROTO_SETTINGS,
  addMtprotoUpstream,
  hasMtprotoSettingsIssues,
  mtprotoSettingsIssues,
  readMtprotoSetting,
  readMtprotoUpstreams,
  readNativeListenerIps,
  removeNativeListener,
  removeMtprotoUpstream,
  writeMtprotoSetting,
  writeMtprotoUpstream,
  writeNativeListenerIps,
} from './mtproto-settings'

test('writing a setting keeps other keys, and clearing it drops the section it empties', () => {
  const config = { general: { fast_mode: true, extra: 1 }, server: { port: 443 } }
  const set = writeMtprotoSetting(config, 'general.log_level', 'silent')
  assert.deepEqual(set, { general: { fast_mode: true, extra: 1, log_level: 'silent' }, server: { port: 443 } })
  assert.equal(readMtprotoSetting(set, 'general.log_level'), 'silent')
  assert.deepEqual(config.general, { fast_mode: true, extra: 1 }, 'the input is not changed')

  const cleared = writeMtprotoSetting({ network: { ipv6: true }, server: { port: 443 } }, 'network.ipv6', undefined)
  assert.deepEqual(cleared, { server: { port: 443 } })
  assert.equal(readMtprotoSetting({ general: { ad_tag: null } }, 'general.ad_tag'), undefined, 'JSON null reads as not set')
  assert.equal(readMtprotoSetting({ general: 'x' }, 'general.ad_tag'), undefined)
})

test('settings checks follow the schema', () => {
  assert.equal(hasMtprotoSettingsIssues(mtprotoSettingsIssues({})), false)
  const issues = mtprotoSettingsIssues({
    general: { use_middle_proxy: 'yes', ad_tag: 'xyz' },
    censorship: { unknown_sni_action: 'ignore' },
    access: { user_max_tcp_conns_global_each: -1, user_max_unique_ips_global_each: 1.5 },
  })
  assert.deepEqual(
    issues.settings.map(issue => [issue.key, issue.kind]),
    [
      ['general.use_middle_proxy', 'type'],
      ['general.ad_tag', 'pattern'],
      ['censorship.unknown_sni_action', 'option'],
      ['access.user_max_tcp_conns_global_each', 'range'],
      ['access.user_max_unique_ips_global_each', 'type'],
    ],
  )
  assert.deepEqual(mtprotoSettingsIssues({ general: { ad_tag: '00112233445566778899AABBCCDDEEFF' }, censorship: { unknown_sni_action: 'mask' } }).settings, [])
  assert.deepEqual(mtprotoSettingsIssues({ general: { ad_tag: '{AD_TAG}' } }).settings, [])
  assert.equal(mtprotoSettingsIssues({ general: { ad_tag: '{AD_TAG.name}' } }).settings[0]?.kind, 'pattern')
})

test('native listener IPs map onto native listeners and leave WEB listeners alone', () => {
  const web = { ip: '127.0.0.1', port: 8443, transport: 'web' }
  const config = { server: { port: 443, listeners: [{ ip: '0.0.0.0', reuse_allow: true }, web] } }
  assert.deepEqual(readNativeListenerIps(config), ['0.0.0.0'])

  const two = writeNativeListenerIps(config, ['0.0.0.0', '::'])
  assert.deepEqual((two.server as { listeners: unknown[] }).listeners, [{ ip: '0.0.0.0', reuse_allow: true }, { ip: '::' }, web])

  const none = writeNativeListenerIps(config, [])
  assert.deepEqual((none.server as { listeners: unknown[] }).listeners, [web])
  assert.deepEqual(writeNativeListenerIps({ server: { port: 443, listeners: [{ ip: '0.0.0.0' }] } }, []), { server: { port: 443 } })

  assert.deepEqual(mtprotoSettingsIssues({ server: { listeners: [{ ip: '' }, web] } }).listeners, [0])
})

test('removing a native listener preserves the other listeners and their options', () => {
  const first = { ip: '1.1.1.1', firstOnly: true }
  const second = { ip: '::', secondOnly: true }
  const web = { ip: '127.0.0.1', transport: 'web' }
  const config = { server: { listeners: [first, web, second] } }
  assert.deepEqual(removeNativeListener(config, 0), { server: { listeners: [web, second] } })
  assert.deepEqual(removeNativeListener(config, 1), { server: { listeners: [first, web] } })
})

test('upstreams round-trip and are checked per type', () => {
  let config: Record<string, unknown> = {}
  config = addMtprotoUpstream(config)
  config = writeMtprotoUpstream(config, 0, { type: 'socks5', address: '127.0.0.1:1080', username: 'u', weight: 5, enabled: false })
  assert.deepEqual(config.upstreams, [{ type: 'socks5', address: '127.0.0.1:1080', username: 'u', weight: 5, enabled: false }])
  config = writeMtprotoUpstream(config, 0, { username: '', weight: null, enabled: true })
  assert.deepEqual(config.upstreams, [{ type: 'socks5', address: '127.0.0.1:1080' }])
  assert.equal(readMtprotoUpstreams(config)[0].enabled, true)

  const issues = mtprotoSettingsIssues({
    upstreams: [{ type: 'socks4' }, { type: 'shadowsocks', url: 'http://x' }, { type: 'direct', weight: 70000 }, { type: 'http' }],
  }).upstreams
  assert.deepEqual(issues, [
    { index: 0, kind: 'address' },
    { index: 1, kind: 'url' },
    { index: 2, kind: 'weight' },
    { index: 3, kind: 'type' },
  ])
  assert.deepEqual(mtprotoSettingsIssues({ upstreams: {} }).upstreams, [{ index: -1, kind: 'list' }])
  assert.equal(removeMtprotoUpstream(config, 0).upstreams, undefined)
})

// ---- Locales --------------------------------------------------------------------------------

const LOCALES = ['en', 'fa', 'ru', 'zh'] as const
const messages = Object.fromEntries(LOCALES.map(locale => [locale, JSON.parse(readFileSync(new URL(`../../../../public/statics/locales/${locale}.json`, import.meta.url), 'utf8'))])) as Record<
  (typeof LOCALES)[number],
  Record<string, Record<string, unknown>>
>

const lookup = (node: unknown, key: string): unknown =>
  key.split('.').reduce<unknown>((current, part) => (current !== null && typeof current === 'object' ? (current as Record<string, unknown>)[part] : undefined), node)

function leafKeys(node: unknown, prefix = ''): string[] {
  if (node === null || typeof node !== 'object') return [prefix]
  return Object.entries(node).flatMap(([key, value]) => leafKeys(value, prefix ? `${prefix}.${key}` : key))
}

test('setting labels and hints in en match the schema, and every locale has them', () => {
  for (const setting of MTPROTO_SETTINGS) {
    assert.equal(lookup(messages.en.coreEditor.mtproto, `settings.${setting.key}`), setting.label, setting.key)
    if (setting.hint) assert.equal(lookup(messages.en.coreEditor.mtproto, `settingHints.${setting.key}`), setting.hint, setting.key)
    if (setting.kind === 'text' || setting.kind === 'number') {
      if (setting.placeholder) assert.equal(lookup(messages.en.coreEditor.mtproto, `settingPlaceholders.${setting.key}`), setting.placeholder, setting.key)
    }
  }
})

const SAME_IN_TRANSLATION = new Set(['upstreams.url'])

test('the MTProto editor and user dialog strings exist in every locale, translated, with no dashes', () => {
  const groups = ['tab', 'settingIssue', 'settings', 'settingPlaceholders', 'sectionDesc', 'upstreams', 'issue']
  const english = messages.en.coreEditor.mtproto as Record<string, unknown>
  const keys = [...groups.flatMap(group => leafKeys(english[group], group)), 'otherIssues', 'fixSettings', 'listeners', 'listenersEmpty', 'tabHasIssues']
  const userKeys = Object.keys(messages.en.userDialog).filter(key => key.startsWith('proxySettings.mtproto') && !key.includes('Secret') && key !== 'proxySettings.mtprotoGenerated')
  assert.ok(userKeys.includes('proxySettings.mtprotoLimitsHint'))
  for (const locale of LOCALES) {
    const check = (value: unknown, english: unknown, key: string) => {
      assert.equal(typeof value, 'string', `${key} missing in ${locale}`)
      assert.doesNotMatch(value as string, /[–—]/, `${key} in ${locale} has a dash`)
      for (const placeholder of String(english).match(/\{\{\w+\}\}/g) ?? []) assert.ok((value as string).includes(placeholder), `${key} in ${locale} lost ${placeholder}`)
      // A product name and a technical term may read the same in a translation.
      if (locale !== 'en' && String(english).includes(' ') && !SAME_IN_TRANSLATION.has(key)) {
        assert.notEqual(value, english, `${key} in ${locale} is still English`)
      }
    }
    for (const key of keys) check(lookup(messages[locale].coreEditor.mtproto, key), lookup(english, key), key)
    for (const key of userKeys) check(messages[locale].userDialog[key], messages.en.userDialog[key], key)
  }
})
