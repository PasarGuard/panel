import { useTranslation } from 'react-i18next'
import { TriangleAlert } from 'lucide-react'
import { BaseHost, HostResponse } from '@/service/api'

/** Tells that a host is not served, because its stored settings cannot be read. */
export default function HostInvalidSettings({ host }: { host: BaseHost | HostResponse }) {
  const { t } = useTranslation()
  const invalid = 'invalid_settings' in host ? host.invalid_settings : undefined
  if (!invalid?.length) return null

  return (
    <div className="flex items-start gap-1 text-xs whitespace-normal text-amber-600 dark:text-amber-500">
      <TriangleAlert className="mt-0.5 h-3 w-3 shrink-0" />
      <span>{t('hostsDialog.invalidSettings', { fields: invalid.join(', '), defaultValue: 'Not served, invalid stored settings: {{fields}}. Check the host and save it again.' })}</span>
    </div>
  )
}
