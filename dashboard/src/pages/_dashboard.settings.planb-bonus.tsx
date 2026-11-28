import PageHeader from '@/components/layout/page-header'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { getAuthToken } from '@/utils/authStorage'
import { useEffect, useState } from 'react'
import { toast } from 'sonner'

type BonusStatus = { configured: boolean; sharing_enabled: boolean }

async function requestBonusSettings(method: 'GET' | 'PUT', payload?: { url: string; sharing_enabled: boolean }): Promise<BonusStatus> {
  const token = getAuthToken()
  if (!token) throw new Error('Сессия администратора завершилась. Войдите в панель снова.')
  const response = await fetch('/api/client/admin/bonus-subscription', {
    method,
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`,
      ...(payload ? { 'Content-Type': 'application/json' } : {}),
    },
    body: payload ? JSON.stringify(payload) : undefined,
    cache: 'no-store',
  })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `Ошибка панели (${response.status})`)
  return body as BonusStatus
}

export default function PlanBBonusSettings() {
  const [status, setStatus] = useState<BonusStatus | null>(null)
  const [url, setUrl] = useState('')
  const [sharingEnabled, setSharingEnabled] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let cancelled = false
    requestBonusSettings('GET')
      .then(result => { if (!cancelled) { setStatus(result); setSharingEnabled(result.sharing_enabled) } })
      .catch(error => { if (!cancelled) toast.error(error.message || 'Не удалось проверить настройку бонуса.') })
    return () => { cancelled = true }
  }, [])

  const save = async () => {
    if (!url.trim()) {
      toast.error('Вставьте новую ссылку. Чтобы удалить старую, используйте отдельную кнопку.')
      return
    }
    setBusy(true)
    try {
      const result = await requestBonusSettings('PUT', { url: url.trim(), sharing_enabled: sharingEnabled })
      setStatus(result)
      setUrl('')
      setSharingEnabled(result.sharing_enabled)
      toast.success('Бонусная ссылка сохранена в зашифрованном виде.')
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Не удалось сохранить ссылку.')
    } finally {
      setBusy(false)
    }
  }

  const clear = async () => {
    if (!window.confirm('Удалить сохранённую бонусную ссылку и выключить её показ пользователям?')) return
    setBusy(true)
    try {
      const result = await requestBonusSettings('PUT', { url: '', sharing_enabled: false })
      setStatus(result)
      setUrl('')
      setSharingEnabled(false)
      toast.success('Бонусная ссылка удалена.')
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Не удалось удалить ссылку.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="w-full p-4 sm:py-6 lg:py-8">
      <PageHeader
        title="Бонусная подписка План Б"
        description="Ссылка хранится на сервере в зашифрованном виде и не возвращается в административный интерфейс."
      />
      <div className="mx-auto mt-6 max-w-3xl space-y-5 rounded-xl border bg-card p-4 sm:p-6">
        <div className="space-y-2">
          <label htmlFor="planb-bonus-url" className="text-sm font-medium">Ссылка бонусной подписки</label>
          <Input
            id="planb-bonus-url"
            type="password"
            autoComplete="new-password"
            spellCheck={false}
            value={url}
            onChange={event => setUrl(event.target.value)}
            placeholder={status?.configured ? 'Ссылка уже сохранена · вставьте новую для замены' : 'Вставьте HTTPS-ссылку'}
            aria-describedby="planb-bonus-description"
          />
          <p id="planb-bonus-description" className="text-xs text-muted-foreground">
            Текущая ссылка никогда не показывается повторно. Доступ получают только пользователи, которым разрешён обмен и которые включили его в своём профиле.
          </p>
        </div>
        <div className="flex items-center justify-between gap-4 rounded-lg border p-3">
          <div>
            <div className="text-sm font-medium">Разрешить пользователям делиться подпиской</div>
            <div className="text-xs text-muted-foreground">Можно выключить в любой момент; личные VPN-подписки пользователей не затрагиваются.</div>
          </div>
          <Switch checked={sharingEnabled} onCheckedChange={setSharingEnabled} disabled={!status?.configured || busy} />
        </div>
        <div className="flex flex-wrap gap-2">
          <Button onClick={save} disabled={busy || !url.trim()}>Сохранить ссылку</Button>
          <Button variant="outline" onClick={clear} disabled={busy || !status?.configured}>Удалить ссылку</Button>
          <span className="self-center text-sm text-muted-foreground">
            {status ? status.configured ? 'Источник настроен' : 'Источник не добавлен' : 'Проверяем настройку…'}
          </span>
        </div>
      </div>
    </div>
  )
}
