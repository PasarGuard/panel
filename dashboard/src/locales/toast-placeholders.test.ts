import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import i18next from 'i18next'

const languages = ['en', 'fa', 'ru', 'zh']
const keys = [
  'core.toggleSuccess',
  'core.toggleFailed',
  'core.deleteSuccess',
  'core.deleteFailed',
  'coreConfigModal.createSuccess',
  'coreConfigModal.createFailed',
  'coreConfigModal.editSuccess',
  'coreConfigModal.editFailed',
]

const i18n = i18next.createInstance()
await i18n.init({
  lng: 'en',
  fallbackLng: false,
  interpolation: { escapeValue: false },
  resources: Object.fromEntries(
    languages.map(lng => [lng, { translation: JSON.parse(readFileSync(new URL(`../../public/statics/locales/${lng}.json`, import.meta.url), 'utf8')) }]),
  ),
})

for (const lng of languages) {
  test(`core messages show the core name in ${lng}`, () => {
    for (const key of keys) {
      const message = i18n.t(key, { lng, name: 'my-core' })
      assert.match(message, /my-core/, key)
      assert.doesNotMatch(message, /[{}]/, key)
    }
  })
}
