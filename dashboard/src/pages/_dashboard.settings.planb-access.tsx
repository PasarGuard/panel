import PageHeader from '@/components/layout/page-header'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { getAuthToken } from '@/utils/authStorage'
import { useEffect, useState } from 'react'
import { toast } from 'sonner'

type AccessOptions = {
  web_enabled: boolean
  email_enabled: boolean
  yandex_enabled: boolean
  telegram_enabled: boolean
  registration_enabled: boolean
  email_ready: boolean
  yandex_ready: boolean
  telegram_ready: boolean
  registration_ready: boolean
  web_ready: boolean
}

type SMTPSettings = {
  configured: boolean
  ready: boolean
  host: string
  port: number
  username: string
  sender: string
  starttls: boolean
  has_password: boolean
  verified: boolean
}

type SMTPForm = Pick<SMTPSettings, 'host' | 'port' | 'username' | 'sender' | 'starttls'> & { password: string }

async function requestAccessOptions(method: 'GET' | 'PUT', payload?: Pick<AccessOptions,
  'web_enabled' | 'email_enabled' | 'yandex_enabled' | 'telegram_enabled' | 'registration_enabled'>): Promise<AccessOptions> {
  const token = getAuthToken()
  if (!token) throw new Error('Сессия администратора завершилась. Войдите в панель снова.')
  const response = await fetch('/api/client/admin/access-options', {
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
  return body as AccessOptions
}

async function requestSMTP(method: 'GET' | 'PUT', payload?: SMTPForm): Promise<SMTPSettings> {
  const token = getAuthToken()
  if (!token) throw new Error('Сессия администратора завершилась. Войдите в панель снова.')
  const response = await fetch('/api/client/admin/smtp-settings', {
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
  return body as SMTPSettings
}

async function requestSMTPTest(): Promise<{ recipient: string }> {
  const token = getAuthToken()
  if (!token) throw new Error('Сессия администратора завершилась. Войдите в панель снова.')
  const response = await fetch('/api/client/admin/smtp-settings/test', {
    method: 'POST',
    headers: { Accept: 'application/json', Authorization: `Bearer ${token}` },
    cache: 'no-store',
  })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `Ошибка панели (${response.status})`)
  return body as { recipient: string }
}

export default function PlanBAccessSettings() {
  const [value, setValue] = useState<AccessOptions | null>(null)
  const [smtp, setSMTP] = useState<SMTPForm>({ host: '', port: 587, username: '', password: '', sender: '', starttls: true })
  const [smtpStatus, setSMTPStatus] = useState<SMTPSettings | null>(null)
  const [busy, setBusy] = useState(false)
  const [testingSMTP, setTestingSMTP] = useState(false)

  useEffect(() => {
    let cancelled = false
    Promise.all([requestAccessOptions('GET'), requestSMTP('GET')])
      .then(([result, mail]) => {
        if (!cancelled) {
          setValue(result)
          setSMTP({ host: mail.host, port: mail.port, username: mail.username, password: '', sender: mail.sender, starttls: mail.starttls })
          setSMTPStatus(mail)
        }
      })
      .catch(error => { if (!cancelled) toast.error(error.message || 'Не удалось загрузить управление доступом.') })
    return () => { cancelled = true }
  }, [])

  const change = (key: keyof Pick<AccessOptions, 'web_enabled' | 'email_enabled' | 'yandex_enabled' | 'telegram_enabled' | 'registration_enabled'>, checked: boolean) => {
    setValue(current => current ? { ...current, [key]: checked } : current)
  }

  const save = async () => {
    if (!value) return
    setBusy(true)
    try {
      const smtpChanged = Boolean(smtp.password) || !smtpStatus || smtp.host.trim() !== smtpStatus.host ||
        smtp.port !== smtpStatus.port || smtp.username.trim() !== smtpStatus.username ||
        smtp.sender.trim() !== smtpStatus.sender || smtp.starttls !== smtpStatus.starttls
      const mail = smtpChanged ? await requestSMTP('PUT', smtp) : smtpStatus
      const result = await requestAccessOptions('PUT', value)
      setValue(result)
      if (mail) setSMTPStatus(mail)
      setSMTP(current => ({ ...current, password: '' }))
      toast.success('Настройки доступа сохранены.')
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Не удалось сохранить настройки доступа.')
      try {
        const [access, mail] = await Promise.all([requestAccessOptions('GET'), requestSMTP('GET')])
        setValue(access)
        setSMTP({ host: mail.host, port: mail.port, username: mail.username, password: '', sender: mail.sender, starttls: mail.starttls })
        setSMTPStatus(mail)
      } catch { /* Keep the current values visible for retry. */ }
    } finally {
      setBusy(false)
    }
  }

  const testSMTP = async () => {
    setTestingSMTP(true)
    try {
      const result = await requestSMTPTest()
      const [mail, access] = await Promise.all([requestSMTP('GET'), requestAccessOptions('GET')])
      setSMTPStatus(mail)
      setValue(access)
      toast.success(`SMTP принял письмо для ${result.recipient}. Проверьте входящие и папку «Спам».`)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Не удалось отправить тестовое письмо.')
    } finally {
      setTestingSMTP(false)
    }
  }

  const methodRow = (
    key: 'email_enabled' | 'yandex_enabled' | 'telegram_enabled',
    readyKey: 'email_ready' | 'yandex_ready' | 'telegram_ready',
    title: string,
    explanation: string,
    unavailable: string,
  ) => {
    if (!value) return null
    const enabled = value[key]
    const ready = value[readyKey]
    return (
      <div key={key} className="flex items-center justify-between gap-4 rounded-lg border p-4">
        <div>
          <div className="text-sm font-medium">{title}</div>
          <div className="mt-1 text-xs text-muted-foreground">{ready ? explanation : unavailable}</div>
        </div>
        <Switch checked={enabled} onCheckedChange={checked => change(key, checked)} disabled={busy || (!ready && !enabled)} />
      </div>
    )
  }

  return (
    <div className="w-full p-4 sm:py-6 lg:py-8">
      <PageHeader
        title="Вход и регистрация План Б"
        description="Здесь включаются только подготовленные способы входа. Секреты и пароли остаются в защищённой конфигурации сервера."
      />
      <div className="mx-auto mt-6 max-w-3xl space-y-4 rounded-xl border bg-card p-4 sm:p-6">
        <div className="space-y-4 rounded-lg border p-4">
          <div>
            <div className="text-sm font-medium">Исходящая почта для кодов</div>
            <div className="mt-1 text-xs text-muted-foreground">SMTP-настройки хранятся зашифрованными в базе. Пароль никогда не показывается после сохранения.</div>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-xs text-muted-foreground">SMTP-сервер
              <input className="h-10 w-full rounded-md border bg-background px-3 text-sm text-foreground" value={smtp.host} onChange={event => setSMTP(current => ({ ...current, host: event.target.value }))} placeholder="smtp.example.com" autoComplete="off" />
            </label>
            <label className="space-y-1 text-xs text-muted-foreground">Порт
              <input className="h-10 w-full rounded-md border bg-background px-3 text-sm text-foreground" type="number" min={1} max={65535} value={smtp.port} onChange={event => setSMTP(current => ({ ...current, port: Number(event.target.value) }))} />
            </label>
            <label className="space-y-1 text-xs text-muted-foreground">Логин SMTP
              <input className="h-10 w-full rounded-md border bg-background px-3 text-sm text-foreground" value={smtp.username} onChange={event => setSMTP(current => ({ ...current, username: event.target.value }))} autoComplete="username" />
            </label>
            <label className="space-y-1 text-xs text-muted-foreground">Пароль SMTP
              <input className="h-10 w-full rounded-md border bg-background px-3 text-sm text-foreground" type="password" value={smtp.password} onChange={event => setSMTP(current => ({ ...current, password: event.target.value }))} placeholder={smtpStatus?.has_password ? 'Пароль сохранён · пустое поле оставит его' : 'Введите пароль, если он нужен'} autoComplete="new-password" />
            </label>
            <label className="space-y-1 text-xs text-muted-foreground sm:col-span-2">Адрес отправителя
              <input className="h-10 w-full rounded-md border bg-background px-3 text-sm text-foreground" type="email" value={smtp.sender} onChange={event => setSMTP(current => ({ ...current, sender: event.target.value }))} placeholder="login@example.com" autoComplete="off" />
            </label>
          </div>
          <div className="flex items-center justify-between gap-4 rounded-lg bg-muted/50 p-3">
            <div>
              <div className="text-sm font-medium">Использовать STARTTLS</div>
              <div className="text-xs text-muted-foreground">Для порта 465 используется TLS-соединение при подключении.</div>
            </div>
            <Switch checked={smtp.starttls} onCheckedChange={checked => setSMTP(current => ({ ...current, starttls: checked }))} disabled={busy || smtp.port === 465} />
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <Button variant="outline" onClick={testSMTP} disabled={busy || testingSMTP || !smtpStatus?.ready}>{testingSMTP ? 'Отправляем…' : 'Отправить тестовое письмо'}</Button>
            <span className="text-xs text-muted-foreground">{smtpStatus ? smtpStatus.ready ? smtpStatus.verified ? 'Тест принят SMTP-сервером. Проверьте, что письмо пришло.' : 'Настройки заполнены. Перед включением почты отправьте тест.' : 'Заполните сервер, отправителя и безопасное TLS-соединение. Провайдер должен разрешать отправку от указанного адреса.' : 'Проверяем настройки почты…'}</span>
          </div>
        </div>
        <div className="space-y-3">
          {value && (
            <div className="flex items-center justify-between gap-4 rounded-lg border p-4">
              <div>
                <div className="text-sm font-medium">Веб-кабинет</div>
                <div className="mt-1 text-xs text-muted-foreground">Выключение запретит вход через сайт. Сессии и доступ из Android-приложения не отключаются.</div>
              </div>
              <Switch checked={value.web_enabled} onCheckedChange={checked => change('web_enabled', checked)} disabled={busy || (!value.web_ready && !value.web_enabled)} />
            </div>
          )}
          {methodRow('email_enabled', 'email_ready', 'Привязка профиля и вход по почте', 'Код отправляется через настроенный TLS SMTP relay.', 'Сначала настройте SMTP-сервер и отправителя выше.')}
          {methodRow('yandex_enabled', 'yandex_ready', 'Вход через Яндекс ID', 'Позволяет входить в профиль и получить подтверждённый email Яндекса.', 'Не хватает защищённых OAuth настроек Яндекса на сервере.')}
          {methodRow('telegram_enabled', 'telegram_ready', 'Вход через Telegram', 'Вход через отдельное приложение Plan B в Telegram.', 'Не хватает защищённых OIDC настроек Telegram на сервере.')}
        </div>
        {value && (
          <div className="flex items-center justify-between gap-4 rounded-lg border p-4">
            <div>
              <div className="text-sm font-medium">Разрешить создание новых профилей</div>
              <div className="mt-1 text-xs text-muted-foreground">
                Выключение оставляет вход существующим пользователям, но закрывает новые регистрации.
                {!value.registration_ready ? ' Серверная выдача профилей ещё не настроена.' : ''}
              </div>
            </div>
            <Switch
              checked={value.registration_enabled}
              onCheckedChange={checked => change('registration_enabled', checked)}
              disabled={busy || (!value.registration_ready && !value.registration_enabled)}
            />
          </div>
        )}
        <div className="rounded-lg bg-muted/50 p-3 text-xs text-muted-foreground">
          Способ входа действует на сайт и приложение. Перед его выключением проверьте, что у пользователей есть другой привязанный способ: иначе они не смогут войти. Выключение регистрации не затрагивает существующие профили. Оплата и бонусная подписка настраиваются в соседних разделах.
        </div>
        <div className="flex items-center gap-3">
          <Button onClick={save} disabled={busy || !value}>{busy ? 'Сохраняем…' : 'Сохранить настройки'}</Button>
          <span className="text-xs text-muted-foreground">
            {value ? value.web_ready ? 'Веб-кабинет подготовлен' : 'Веб-кабинет ждёт настройки сайта' : 'Загружаем настройки…'}
          </span>
        </div>
      </div>
    </div>
  )
}
