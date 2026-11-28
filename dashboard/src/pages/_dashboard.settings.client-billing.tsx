import PageHeader from '@/components/layout/page-header'
import { Switch } from '@/components/ui/switch'
import { getAuthToken } from '@/utils/authStorage'
import { useEffect, useState } from 'react'
import { toast } from 'sonner'

type BillingSwitch = { enabled: boolean; ready: boolean; has_published_plan: boolean }
type Plan = { code: string; title: string; amount_minor: number; currency: string; duration_days: number; published: boolean }

async function requestSwitch(method: 'GET' | 'PUT', enabled?: boolean): Promise<BillingSwitch> {
  const token = getAuthToken()
  if (!token) throw new Error('Сессия администратора завершилась. Войдите в панель снова.')
  const response = await fetch('/api/client/admin/client-billing', {
    method,
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`,
      ...(enabled !== undefined ? { 'Content-Type': 'application/json' } : {}),
    },
    body: enabled !== undefined ? JSON.stringify({ enabled }) : undefined,
    cache: 'no-store',
  })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `Ошибка панели (${response.status})`)
  return body as BillingSwitch
}

async function requestPlans(method: 'GET' | 'PUT', plan?: Plan): Promise<{ plans?: Plan[]; plan?: Plan } & Partial<Plan>> {
  const token = getAuthToken()
  if (!token) throw new Error('Сессия администратора завершилась. Войдите в панель снова.')
  const response = await fetch(plan ? `/api/client/admin/plans/${encodeURIComponent(plan.code)}` : '/api/client/admin/plans', {
    method,
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`,
      ...(plan ? { 'Content-Type': 'application/json' } : {}),
    },
    body: plan ? JSON.stringify(plan) : undefined,
    cache: 'no-store',
  })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `Ошибка панели (${response.status})`)
  return body
}

export default function PlanBClientBillingSettings() {
  const [status, setStatus] = useState<BillingSwitch | null>(null)
  const [plans, setPlans] = useState<Plan[]>([])
  const [code, setCode] = useState('monthly')
  const [title, setTitle] = useState('')
  const [amount, setAmount] = useState('')
  const [currency, setCurrency] = useState('RUB')
  const [days, setDays] = useState('30')
  const [published, setPublished] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let cancelled = false
    Promise.all([requestSwitch('GET'), requestPlans('GET')])
      .then(([switchStatus, catalog]) => {
        if (!cancelled) {
          setStatus(switchStatus)
          setPlans(catalog.plans ?? [])
        }
      })
      .catch(error => { if (!cancelled) toast.error(error.message || 'Не удалось прочитать настройки оплат.') })
    return () => { cancelled = true }
  }, [])

  const update = async (enabled: boolean) => {
    setBusy(true)
    try {
      const result = await requestSwitch('PUT', enabled)
      setStatus(current => current ? { ...current, ...result } : { ...result, ready: false, has_published_plan: false })
      toast.success(enabled ? 'Приём новых оплат включён.' : 'Новые оплаты выключены. Бесплатный режим включён.')
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Не удалось изменить режим оплат.')
    } finally {
      setBusy(false)
    }
  }

  const editPlan = (plan: Plan) => {
    setCode(plan.code)
    setTitle(plan.title)
    setAmount((plan.amount_minor / 100).toFixed(2))
    setCurrency(plan.currency)
    setDays(String(plan.duration_days))
    setPublished(plan.published)
  }

  const savePlan = async () => {
    const numericAmount = Number(amount)
    const numericDays = Number(days)
    if (!code.trim() || !title.trim() || !Number.isFinite(numericAmount) || numericAmount <= 0 ||
      !Number.isInteger(numericDays) || numericDays < 1 || numericDays > 3660 || !/^[A-Za-z]{3}$/.test(currency)) {
      toast.error('Проверьте код, название, цену, валюту и срок тарифа.')
      return
    }
    setBusy(true)
    try {
      const result = await requestPlans('PUT', {
        code: code.trim().toLowerCase(), title: title.trim(), amount_minor: Math.round(numericAmount * 100),
        currency: currency.toUpperCase(), duration_days: numericDays, published,
      })
      const saved = (result.plan ?? result) as Plan
      setPlans(current => [...current.filter(item => item.code !== saved.code), saved].sort((a, b) => a.code.localeCompare(b.code)))
      const switchStatus = await requestSwitch('GET')
      setStatus(switchStatus)
      toast.success('Тариф сохранён.')
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'Не удалось сохранить тариф.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="w-full p-4 sm:py-6 lg:py-8">
      <PageHeader
        title="Платные подписки План Б"
        description="Переключатель управляет только новыми продажами. Подтверждённые платежи и сроки доступа обрабатываются дальше."
      />
      <div className="mx-auto mt-6 max-w-3xl space-y-4 rounded-xl border bg-card p-4 sm:p-6">
        <div className="flex items-center justify-between gap-4 rounded-lg border p-4">
          <div>
            <div className="text-sm font-medium">Принимать оплату за подписки</div>
            <div className="mt-1 text-xs text-muted-foreground">
              Выключено: пользователи получают привычный бесплатный доступ. Включить можно после настройки сервера, провайдера и тарифа.
            </div>
          </div>
          <Switch
            checked={status?.enabled ?? false}
            onCheckedChange={update}
            disabled={!status || busy || (!status.enabled && !status.ready)}
            aria-label="Принимать оплату за подписки"
          />
        </div>
        <div className="text-sm text-muted-foreground">
          {status ? status.ready
            ? status.enabled ? 'Продажи включены.' : 'Всё готово к запуску. Переключатель пока выключен.'
            : 'Для включения нужны реквизиты провайдера, TrustTunnel agent, проверенный Hysteria2 fallback, готовый PasarGuard и опубликованный тариф.'
            : 'Проверяем готовность…'}
        </div>
        <p className="text-xs text-muted-foreground">
          Переключатель не хранит платёжные секреты. Секреты YooKassa и адрес TrustTunnel agent задаются в серверной конфигурации.
        </p>
      </div>
      <div className="mx-auto mt-5 max-w-3xl space-y-4 rounded-xl border bg-card p-4 sm:p-6">
        <div>
          <h2 className="text-base font-semibold">Тарифы</h2>
          <p className="mt-1 text-xs text-muted-foreground">Задайте сумму и срок сами. Опубликованные тарифы сразу доступны пользователям, когда приём оплаты включён.</p>
        </div>
        {plans.map(plan => (
          <button key={plan.code} type="button" onClick={() => editPlan(plan)} className="flex w-full items-center justify-between rounded-lg border p-3 text-left hover:bg-muted/40">
            <span><span className="font-medium">{plan.title}</span><span className="ml-2 text-xs text-muted-foreground">{plan.code}</span></span>
            <span className="text-sm">{(plan.amount_minor / 100).toFixed(2)} {plan.currency} · {plan.duration_days} дн. · {plan.published ? 'опубликован' : 'черновик'}</span>
          </button>
        ))}
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="space-y-1 text-sm">Код тарифа<input className="w-full rounded-md border bg-background px-3 py-2" value={code} onChange={event => setCode(event.target.value)} /></label>
          <label className="space-y-1 text-sm">Название<input className="w-full rounded-md border bg-background px-3 py-2" value={title} onChange={event => setTitle(event.target.value)} /></label>
          <label className="space-y-1 text-sm">Цена<input className="w-full rounded-md border bg-background px-3 py-2" inputMode="decimal" placeholder="например, 499.00" value={amount} onChange={event => setAmount(event.target.value)} /></label>
          <label className="space-y-1 text-sm">Валюта<input className="w-full rounded-md border bg-background px-3 py-2" maxLength={3} value={currency} onChange={event => setCurrency(event.target.value)} /></label>
          <label className="space-y-1 text-sm">Срок, дней<input className="w-full rounded-md border bg-background px-3 py-2" inputMode="numeric" value={days} onChange={event => setDays(event.target.value)} /></label>
          <label className="flex items-center justify-between gap-3 rounded-md border p-3 text-sm">Опубликовать тариф<Switch checked={published} onCheckedChange={setPublished} disabled={busy} /></label>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <button type="button" className="rounded-md bg-primary px-4 py-2 text-sm text-primary-foreground disabled:opacity-50" onClick={savePlan} disabled={busy}>Сохранить тариф</button>
          <button type="button" className="rounded-md border px-4 py-2 text-sm" onClick={() => { setCode('monthly'); setTitle(''); setAmount(''); setCurrency('RUB'); setDays('30'); setPublished(false) }} disabled={busy}>Новый тариф</button>
        </div>
      </div>
    </div>
  )
}
