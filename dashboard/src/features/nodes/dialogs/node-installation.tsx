import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useQuery } from '@tanstack/react-query'
import { CheckCircle2, Copy, Loader2, AlertTriangle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { cancelNodeInstallation, getNodeInstallation, importNodeConnection, issueNodeInstallation, reconnectNode, type CoreSimple, type Issued, type NodeConnectionType } from '@/service/api'
import { queryClient } from '@/utils/query-client'
import { installationStage, panelBase, previewConnection } from '../forms/enrollment'

interface Props {
  cores: CoreSimple[]
  manual: () => void
  done: () => void
}

export function NodeInstallation({ cores, manual, done }: Props) {
  const { t } = useTranslation()
  const base = panelBase(window.location.origin, import.meta.env.VITE_BASE_API)
  const [mode, setMode] = useState(base ? 'install' : 'paste')
  const [name, setName] = useState('')
  const [address, setAddress] = useState('')
  const [port, setPort] = useState('62050')
  const [apiPort, setApiPort] = useState('62051')
  const [maintenance, setMaintenance] = useState(true)
  const [protocol, setProtocol] = useState<NodeConnectionType>('grpc')
  const [core, setCore] = useState('')
  const [connection, setConnection] = useState('')
  const preview = previewConnection(connection)
  const [issued, setIssued] = useState<Issued>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)
  const coreId = Number(core || cores[0]?.id)
  const {
    data: state,
    isError,
    refetch,
  } = useQuery({
    queryKey: ['/api/node-enrollments', issued?.id],
    queryFn: ({ signal }) => getNodeInstallation(issued!.id, { signal }),
    enabled: !!issued,
    refetchInterval: query => (query.state.data?.status === 'connected' ? false : 3000),
    retry: false,
    gcTime: 0,
  })
  const stage = state ? installationStage(state) : 'waiting'
  useEffect(() => {
    if (state?.node_id) {
      for (const path of ['/api/nodes', '/api/nodes/simple']) queryClient.invalidateQueries({ queryKey: [path] })
    }
  }, [state?.node_id, state?.status])

  async function run(action: () => Promise<void>) {
    setError('')
    setBusy(true)
    try {
      await action()
    } catch (e) {
      const detail = (e as { data?: { detail?: unknown } }).data?.detail
      setError(typeof detail === 'string' ? detail : t('enrollment.requestError'))
    } finally {
      setBusy(false)
    }
  }
  const generate = async () => {
    setCopied(false)
    setIssued(
      await issueNodeInstallation({
        name: name.trim(),
        address: address.trim(),
        core_config_id: coreId,
        port: Number(port),
        api_port: maintenance ? Number(apiPort) : 0,
        connection_type: protocol,
        panel_url: base,
      }),
    )
  }
  const submit = async () => {
    if (!issued && mode === 'install') return generate()
    const result = await importNodeConnection({ name: name.trim(), core_config_id: coreId, connection: connection.trim(), invitation_id: issued?.id })
    setConnection('')
    if (issued) await refetch()
    else if (result.node_id) done()
  }
  const reset = async () => {
    if (issued) {
      await cancelNodeInstallation(issued.id).catch(e => {
        // Already replaced by a newer command, e.g. from another tab.
        if ((e as { status?: number }).status !== 404) throw e
      })
    }
    setIssued(undefined)
    setConnection('')
  }
  const selectClass = 'bg-background border-input h-10 w-full rounded-md border px-3 text-sm'
  return (
    <div className="flex max-h-[76dvh] flex-col gap-4 overflow-y-auto px-1 pb-1 text-sm">
      {!issued && (
        <Tabs
          value={mode}
          onValueChange={value => {
            setError('')
            if (value === 'manual') manual()
            else setMode(value)
          }}
        >
          <TabsList className="grid w-full grid-cols-3">
            <TabsTrigger value="install" disabled={busy}>
              {t('enrollment.install')}
            </TabsTrigger>
            <TabsTrigger value="paste" disabled={busy}>
              {t('enrollment.paste')}
            </TabsTrigger>
            <TabsTrigger value="manual" disabled={busy}>
              {t('enrollment.manual')}
            </TabsTrigger>
          </TabsList>
        </Tabs>
      )}
      <form
        className="grid gap-4"
        onSubmit={event => {
          event.preventDefault()
          if (!busy && !state?.node_id) void run(submit)
        }}
      >
        {!issued ? (
          <>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="grid gap-1">
                {t('nodeModal.name')}
                <Input required disabled={busy} maxLength={256} value={name} onChange={event => setName(event.target.value)} placeholder="Germany-01" />
              </label>
              <label className="grid gap-1">
                {t('nodeModal.coreConfig')}
                <select required className={selectClass} value={core || cores[0]?.id || ''} onChange={e => setCore(e.target.value)}>
                  {cores.map(option => (
                    <option key={option.id} value={option.id}>
                      {option.name}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            {mode === 'install' && (
              <>
                <label className="grid gap-1">
                  {t('nodeModal.address')}
                  <Input dir="ltr" required disabled={busy} value={address} onChange={e => setAddress(e.target.value)} placeholder="203.0.113.10" />
                </label>
                <details>
                  <summary className="cursor-pointer font-medium">{t('enrollment.advanced')}</summary>
                  <div className="mt-3 grid grid-cols-2 gap-3">
                    <label className="grid gap-1">
                      {t('nodeModal.connectionType')}
                      <select className={selectClass} value={protocol} onChange={e => setProtocol(e.target.value as NodeConnectionType)}>
                        <option value="grpc">gRPC</option>
                        <option value="rest">REST</option>
                      </select>
                    </label>
                    <label className="grid gap-1">
                      {t('nodeModal.port')}
                      <Input type="number" min={1} max={65535} value={port} required onChange={e => setPort(e.target.value)} />
                    </label>
                    <label className="flex items-center gap-2">
                      <input type="checkbox" checked={maintenance} onChange={e => setMaintenance(e.target.checked)} />
                      {t('enrollment.maintenance')}
                    </label>
                    {maintenance && (
                      <label className="grid gap-1">
                        {t('nodeModal.apiPort')}
                        <Input type="number" min={1} max={65535} value={apiPort} required onChange={e => setApiPort(e.target.value)} />
                      </label>
                    )}
                  </div>
                </details>
                <p dir="auto" className="text-muted-foreground break-all">
                  {base ? t('enrollment.destination', { base }) : t('enrollment.local')}
                </p>
                <Button type="submit" disabled={busy || !coreId || !name.trim() || !address.trim()}>
                  {t('enrollment.generate')}
                </Button>
              </>
            )}
          </>
        ) : (
          <>
            <div className="flex items-center gap-2" role="status">
              {stage === 'online' ? (
                <CheckCircle2 className="size-5 text-green-500" />
              ) : stage === 'failed' || stage === 'expired' ? (
                <AlertTriangle className="size-5 text-amber-500" />
              ) : (
                <Loader2 className="size-4 animate-spin" />
              )}
              <strong className="truncate">{name}</strong>
              <span>{!base && !state?.node_id ? t('enrollment.local') : t('enrollment.' + stage)}</span>
            </div>
            {base && state && <span className="text-muted-foreground text-xs">{t('enrollment.updated', { time: new Date(state.updated * 1000).toLocaleTimeString() })}</span>}
            {isError && <p role="alert">{t('enrollment.missing')}</p>}
            {stage === 'failed' && state?.message && (
              <p role="alert" dir="ltr" className="bg-muted rounded-md p-3 text-xs break-words">
                {state.message}
              </p>
            )}
            {!state?.node_id && (
              <>
                {stage !== 'expired' && (
                  <>
                    {base && <p>{t('enrollment.run', { time: new Date(issued.expires * 1000).toLocaleTimeString() })}</p>}
                    <Textarea dir="ltr" aria-label={t('enrollment.command')} readOnly spellCheck={false} value={issued.command} className="h-24 font-mono text-xs" onFocus={e => e.target.select()} />
                    <Button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void run(async () => {
                          await navigator.clipboard.writeText(issued.command)
                          setCopied(true)
                        })
                      }
                    >
                      <Copy className="size-4" />
                      {t(copied ? 'enrollment.copied' : 'enrollment.copy')}
                    </Button>
                  </>
                )}
                <div className="flex gap-2">
                  <Button type="button" variant="outline" disabled={busy} onClick={() => void run(reset)}>
                    {t('enrollment.revoke')}
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    disabled={busy}
                    onClick={() =>
                      void run(async () => {
                        await reset()
                        await generate()
                      })
                    }
                  >
                    {t('enrollment.regenerate')}
                  </Button>
                </div>
              </>
            )}
            {state?.node_id && (
              <div className="flex justify-end gap-2">
                {stage === 'failed' && (
                  <Button
                    type="button"
                    variant="outline"
                    disabled={busy}
                    onClick={() =>
                      void run(async () => {
                        await reconnectNode(state.node_id!)
                        await refetch()
                      })
                    }
                  >
                    {t('enrollment.retry')}
                  </Button>
                )}
                <Button type="button" onClick={done}>
                  {t('enrollment.done')}
                </Button>
              </div>
            )}
          </>
        )}
        {!state?.node_id && (issued || mode === 'paste') && (
          <>
            <label className="grid gap-2">
              {t('enrollment.importHelp')}
              <Input type="password" dir="ltr" autoComplete="off" spellCheck={false} value={connection} onChange={event => setConnection(event.target.value)} placeholder="pasarguard://…" />
            </label>
            {preview && (
              <div dir="ltr" className="bg-muted grid gap-1 rounded-md p-3 font-mono text-xs break-all">
                <span>
                  {preview.protocol === 'grpc' ? 'gRPC' : 'REST'} · {preview.address} · {preview.port}
                </span>
                <span>
                  {t('nodeModal.apiPort')} · {preview.maintenance || t('enrollment.zero')}
                </span>
                <span>
                  {t('nodeModal.verificationFingerprint')} · {preview.fingerprint}
                </span>
              </div>
            )}
            <Button type="submit" variant={issued ? 'secondary' : 'default'} disabled={busy || !coreId || !name.trim() || !connection.trim()}>
              {t('enrollment.import')}
            </Button>
          </>
        )}
        {error && (
          <p className="text-destructive" role="alert">
            {error}
          </p>
        )}
      </form>
    </div>
  )
}
