import { useTranslation } from 'react-i18next'
import { TriangleAlert } from 'lucide-react'
import { BaseHost, HostResponse } from '@/service/api'

export const getInvalidSettings = (host?: BaseHost | HostResponse | null): string[] => (host && 'invalid_settings' in host && host.invalid_settings) || []

/** Tells that a host is not served because its stored settings cannot be read, and in the editor what saving does to them. */
export default function HostInvalidSettings({ host, editing = false }: { host?: BaseHost | HostResponse | null; editing?: boolean }) {
  const { t } = useTranslation()
  const invalid = getInvalidSettings(host)
  if (!invalid.length) return null

  const fields = invalid.join(', ')
  return (
    <div className="flex items-start gap-1 text-xs whitespace-normal text-amber-600 dark:text-amber-500">
      <TriangleAlert className="mt-0.5 h-3 w-3 shrink-0" />
      <span>
        {editing
          ? t('hostsDialog.invalidSettingsEdit', {
              fields,
              defaultValue: 'These stored settings are invalid and shown empty here: {{fields}}. Saving permanently replaces the stored values with what you see.',
            })
          : t('hostsDialog.invalidSettings', { fields, defaultValue: 'Not served, invalid stored settings: {{fields}}. Edit the host to replace them.' })}
      </span>
    </div>
  )
}
