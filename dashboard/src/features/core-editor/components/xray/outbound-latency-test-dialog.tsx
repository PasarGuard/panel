import { FormEvent, useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { CircleCheck, CircleX, Gauge, Loader2 } from 'lucide-react'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import { CoreEditorFormDialog } from '@/features/core-editor/components/shared/core-editor-form-dialog'
import { liveTestRequests } from '@/features/core-editor/kit/outbound-test-requests'
import { collectOutboundSelectors } from '@/features/core-editor/kit/xray-burst-observatory'
import { NodeOutboundLatency, NodeOutboundTestResult, NodeStatus, OutboundTestMode, nodeOutboundsLatency, testNodeOutbounds, useGetNodes } from '@/service/api'
import dayjs from '@/lib/dayjs'
import { dateUtils } from '@/utils/dateFormatter'
import { formatErrorDetail } from '@/utils/error-utils'
import { cn } from '@/lib/utils'
import type { Profile } from '@pasarguard/xray-config-kit'

interface OutboundLatencyTestDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  scope: { mode: 'single'; outboundTag: string } | { mode: 'all' } | null
  coreId: number | null
  /** The draft in the editor. Live tests use it as it is, saved or not. */
  profile: Profile | null
}

/** `background` shows what the observatory of the node measured last, the others test live. */
type TestType = 'background' | OutboundTestMode

interface OutboundRow {
  name: string
  alive: boolean
  delay: number
  latency?: NodeOutboundLatency
  test?: NodeOutboundTestResult
}

type LatencyHealth = 'ok' | 'down'

const getLatencyHealth = (item: OutboundRow): LatencyHealth => {
  if (!item.alive || item.delay < 0) return 'down'
  return 'ok'
}

const getLatencyClassName = (health: LatencyHealth) => {
  return health === 'ok' ? 'border-green-500/30 bg-green-500/10 text-green-700 dark:text-green-300' : 'border-destructive/30 bg-destructive/10 text-destructive'
}

const formatTimestamp = (timestamp: number, t: (key: string, options?: Record<string, unknown>) => string) => {
  if (!timestamp) return t('never', { defaultValue: 'Never' })
  return `${dayjs.unix(timestamp).fromNow()} (${dateUtils.formatDate(timestamp)})`
}

const getErrorMessage = (error: unknown, fallback: string) => {
  if (!error || typeof error !== 'object') return fallback
  const maybeError = error as { data?: { detail?: unknown }; message?: string }
  return formatErrorDetail(maybeError.data?.detail) || maybeError.message || fallback
}

function LiveTestDetails({ result, testTypeLabel }: { result: NodeOutboundTestResult; testTypeLabel: string }) {
  const { t } = useTranslation()
  const details = [
    { label: t('coreEditor.outbound.latency.testType', { defaultValue: 'Test type' }), value: testTypeLabel },
    { label: t('coreEditor.outbound.latency.httpStatus', { defaultValue: 'HTTP status' }), value: result.http_status },
    { label: t('coreEditor.outbound.latency.tlsDelay', { defaultValue: 'TLS handshake' }), value: result.tls_delay && `${result.tls_delay} ms` },
    { label: t('coreEditor.outbound.latency.firstByte', { defaultValue: 'First byte (new connection)' }), value: result.first_byte_delay && `${result.first_byte_delay} ms` },
    { label: t('coreEditor.outbound.latency.exitAddress', { defaultValue: 'Exit address' }), value: result.exit_country ? `${result.exit_ip} (${result.exit_country})` : result.exit_ip },
  ]
  return (
    <div className="text-muted-foreground grid gap-2 text-xs sm:grid-cols-2">
      {details.map(({ label, value }) =>
        value ? (
          <div key={label} className="min-w-0">
            <span>{label}: </span>
            <span className="text-foreground break-all" dir="ltr">
              {value}
            </span>
          </div>
        ) : null,
      )}
      {result.error ? (
        <p className="text-destructive break-words sm:col-span-2" dir="ltr">
          {result.error}
        </p>
      ) : result.mode === 'background' ? (
        <p className="sm:col-span-2">
          {t('coreEditor.outbound.latency.tunnelInUse', {
            defaultValue: 'This WireGuard tunnel is in use and a test would cut its traffic, so this is the last background check.',
          })}
        </p>
      ) : null}
    </div>
  )
}

export function OutboundLatencyTestDialog({ open, onOpenChange, scope, coreId, profile }: OutboundLatencyTestDialogProps) {
  const { t } = useTranslation()
  // No node runs a new core yet, so there is no background result for it.
  const [testType, setTestType] = useState<TestType>(coreId === null ? 'http' : 'background')
  const [selectedNodeId, setSelectedNodeId] = useState('')
  const [timeoutInput, setTimeoutInput] = useState('5')
  const [testUrl, setTestUrl] = useState('https://www.google.com/generate_204')
  const [rows, setRows] = useState<OutboundRow[]>([])
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [isTesting, setIsTesting] = useState(false)
  const abortRef = useRef<AbortController | null>(null)

  const isLive = testType !== 'background'
  const requestsUrl = testType === 'http' || testType === 'real'
  const isNewCore = coreId === null
  const listsNodes = !isNewCore || isLive

  const { data: nodesResponse, isLoading: isLoadingNodes } = useGetNodes(
    {
      status: NodeStatus.connected,
      // Any node can run a live test; only the nodes of this core have a background result for it.
      core_id: isLive ? undefined : (coreId ?? undefined),
      limit: 1000,
      offset: 0,
    },
    {
      query: {
        enabled: open && listsNodes,
        refetchOnWindowFocus: false,
        staleTime: 5000,
      },
    },
  )

  const nodes = useMemo(() => {
    if (!listsNodes) return []
    const list = nodesResponse?.nodes ?? []
    // The nodes that run this core come first; a node without a core runs core 1.
    const runsOther = (node: (typeof list)[number]) => Number(coreId !== null && (node.core_config_id ?? 1) !== Number(coreId))
    return [...list].sort((a, b) => runsOther(a) - runsOther(b) || Number(a.id) - Number(b.id))
  }, [coreId, listsNodes, nodesResponse?.nodes])
  const mode = scope?.mode ?? 'single'
  const isSingleMode = mode === 'single'
  const outboundTag = scope?.mode === 'single' ? scope.outboundTag : ''
  const scopeLabel = isSingleMode
    ? outboundTag || t('coreEditor.outbound.latency.untagged', { defaultValue: 'Untagged outbound' })
    : t('coreEditor.outbound.latency.allOutbounds', { defaultValue: 'All outbounds' })

  useEffect(() => {
    if (!open) return
    if (selectedNodeId && nodes.some(node => String(node.id) === selectedNodeId)) return
    setSelectedNodeId(nodes[0] ? String(nodes[0].id) : '')
  }, [nodes, open, selectedNodeId])

  // Closing the dialog also stops the requests of a test that are still to come.
  useEffect(() => {
    if (!open) return
    const controller = new AbortController()
    abortRef.current = controller
    return () => {
      controller.abort()
      setRows([])
      setErrorMessage(null)
      setIsTesting(false)
    }
  }, [open])

  const sortedLatencies = useMemo(
    () =>
      [...rows].sort((a, b) => {
        if (a.alive !== b.alive) return a.alive ? -1 : 1
        return (a.delay < 0 ? Number.MAX_SAFE_INTEGER : a.delay) - (b.delay < 0 ? Number.MAX_SAFE_INTEGER : b.delay)
      }),
    [rows],
  )

  const aliveCount = sortedLatencies.filter(item => item.alive).length
  const averageDelay = useMemo(() => {
    const aliveItems = sortedLatencies.filter(item => item.alive && item.delay >= 0)
    if (!aliveItems.length) return null
    return Math.round(aliveItems.reduce((sum, item) => sum + item.delay, 0) / aliveItems.length)
  }, [sortedLatencies])

  const runLiveTest = async (nodeId: number, timeout: number | undefined, signal: AbortSignal | undefined) => {
    if (!profile || !isLive) return
    setRows([])
    const tags = isSingleMode ? [outboundTag] : collectOutboundSelectors(profile)
    if (tags.length === 0) {
      setErrorMessage(t('coreEditor.outbound.latency.nothingToTest', { defaultValue: 'None of these outbounds connects to a server, so there is nothing to test.' }))
    }
    for (const request of liveTestRequests(profile, tags, { mode: testType, url: requestsUrl ? testUrl : undefined, timeout })) {
      const { results } = await testNodeOutbounds(nodeId, request, { signal })
      setRows(current => [...current, ...results.map(test => ({ name: test.tag, alive: test.success, delay: test.delay, test }))])
    }
  }

  const runTest = async () => {
    const nodeId = Number(selectedNodeId)
    const signal = abortRef.current?.signal
    if (!Number.isFinite(nodeId) || nodeId <= 0) return

    setIsTesting(true)
    setErrorMessage(null)
    try {
      const parsedTimeout = Number(timeoutInput)
      const timeout = Number.isFinite(parsedTimeout) && parsedTimeout > 0 ? parsedTimeout : undefined
      if (isLive) {
        await runLiveTest(nodeId, timeout, signal)
        return
      }
      const response = await nodeOutboundsLatency(nodeId, { ...(isSingleMode ? { name: outboundTag } : {}), timeout }, { signal })
      setRows((response.latencies ?? []).map(latency => ({ name: latency.name, alive: latency.alive, delay: latency.delay, latency })))
    } catch (error) {
      if (signal?.aborted) return
      // The results of earlier requests of a live test stay.
      if (!isLive) setRows([])
      setErrorMessage(
        getErrorMessage(
          error,
          t('coreEditor.outbound.latency.errorDescription', {
            defaultValue: 'Unable to retrieve outbound latency for this node.',
          }),
        ),
      )
    } finally {
      if (!signal?.aborted) setIsTesting(false)
    }
  }

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    runTest()
  }

  const changeTestType = (value: string) => {
    setTestType(value as TestType)
    setRows([])
    setErrorMessage(null)
  }

  const noConnectedNodes = !isLoadingNodes && nodes.length === 0
  const canTest = !isLoadingNodes && !noConnectedNodes && !!selectedNodeId && !isTesting

  const testTypes: Record<TestType, { label: string; hint: string }> = {
    background: {
      label: t('coreEditor.outbound.latency.background', { defaultValue: 'Background check' }),
      hint: t('coreEditor.outbound.latency.backgroundHint', { defaultValue: 'Shows what the observatory of the node measured last. Nothing new is tested.' }),
    },
    tcp: {
      label: 'TCP',
      hint: t('coreEditor.outbound.latency.tcpHint', {
        defaultValue: 'Only connects to the server, which does not prove that the proxy works. Outbounds without a TCP port get the HTTP test.',
      }),
    },
    http: {
      label: 'HTTP',
      hint: t('coreEditor.outbound.latency.httpHint', { defaultValue: 'Times a request over an open connection, and asks cloudflare.com for the exit address.' }),
    },
    real: {
      label: t('coreEditor.outbound.latency.real', { defaultValue: 'Real delay' }),
      hint: t('coreEditor.outbound.latency.realHint', { defaultValue: 'Times the first request, including everything it takes to connect.' }),
    },
  }

  return (
    <CoreEditorFormDialog
      isDialogOpen={open}
      onOpenChange={onOpenChange}
      title={t('coreEditor.outbound.latency.title', { defaultValue: 'Test outbound latency' })}
      leadingIcon={<Gauge className="h-5 w-5 shrink-0" />}
      size="lg"
      inlinePersistValidation={false}
      footerExtra={
        <Button type="submit" form="outbound-latency-test-form" disabled={!canTest}>
          {isTesting ? <Loader2 className="h-4 w-4 animate-spin" /> : <Gauge className="h-4 w-4" />}
          <span>{isSingleMode ? t('coreEditor.outbound.latency.test', { defaultValue: 'Test' }) : t('coreEditor.outbound.latency.testAll', { defaultValue: 'Test all' })}</span>
        </Button>
      }
    >
      <div className="space-y-4">
        {!isSingleMode ? (
          <div className="bg-muted/20 rounded-md border px-3 py-2 text-sm">
            <span className="text-muted-foreground">{t('coreEditor.outbound.latency.outbound', { defaultValue: 'Outbound' })}</span>
            <span className="text-muted-foreground mx-2">/</span>
            <span dir="ltr">{scopeLabel}</span>
          </div>
        ) : null}

        <form id="outbound-latency-test-form" onSubmit={handleSubmit} className="grid gap-4 sm:grid-cols-[minmax(0,1fr)_160px]">
          <div className="flex min-w-0 flex-col gap-2 sm:col-span-2">
            <Label htmlFor="outbound-latency-test-type">{t('coreEditor.outbound.latency.testType', { defaultValue: 'Test type' })}</Label>
            <Select value={testType} onValueChange={changeTestType} disabled={isTesting}>
              <SelectTrigger id="outbound-latency-test-type" className="h-10 min-w-0">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {Object.entries(testTypes).map(([value, { label }]) => (
                  <SelectItem key={value} value={value}>
                    {label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <p className="text-muted-foreground text-xs">
              {testTypes[testType].hint}
              {isLive ? ` ${t('coreEditor.outbound.latency.liveHint', { defaultValue: 'The outbounds are tested as they are in this editor, saved or not.' })}` : null}
            </p>
          </div>
          <div className="flex min-w-0 flex-col gap-2">
            <Label>{t('coreEditor.outbound.latency.node', { defaultValue: 'Connected node' })}</Label>
            <Select value={selectedNodeId} onValueChange={setSelectedNodeId} disabled={isLoadingNodes || noConnectedNodes || isTesting}>
              <SelectTrigger className="h-10 min-w-0" dir="ltr">
                <SelectValue placeholder={isLoadingNodes ? t('loading') : t('coreEditor.outbound.latency.selectNode', { defaultValue: 'Select a connected node' })} />
              </SelectTrigger>
              <SelectContent>
                {nodes.map(node => (
                  <SelectItem key={node.id} value={String(node.id)}>
                    <span dir="ltr">{node.name}</span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="flex min-w-0 flex-col gap-2">
            <Label>{t('coreEditor.outbound.latency.timeout', { defaultValue: 'Timeout' })}</Label>
            <Input
              className="h-10"
              value={timeoutInput}
              onChange={event => setTimeoutInput(event.target.value)}
              inputMode="numeric"
              type="number"
              min={1}
              max={isLive ? 30 : undefined}
              disabled={isTesting}
              dir="ltr"
            />
          </div>
          {requestsUrl ? (
            <div className="flex min-w-0 flex-col gap-2 sm:col-span-2">
              <Label htmlFor="outbound-latency-test-url">{t('coreEditor.outbound.latency.url', { defaultValue: 'Test URL' })}</Label>
              <Input
                id="outbound-latency-test-url"
                className="h-10"
                value={testUrl}
                onChange={event => setTestUrl(event.target.value)}
                type="url"
                pattern="https?://.+"
                required
                disabled={isTesting}
                dir="ltr"
              />
            </div>
          ) : null}
        </form>

        {noConnectedNodes && (
          <Alert>
            <AlertDescription>
              {isLive
                ? t('coreEditor.outbound.latency.noConnectedNodes', { defaultValue: 'No connected nodes are available.' })
                : coreId
                  ? t('coreEditor.outbound.latency.noConnectedNodesForCore', { defaultValue: 'No connected nodes are using this core.' })
                  : t('coreEditor.outbound.latency.saveCoreFirst', { defaultValue: 'Save this core and connect a node to it before testing outbound latency.' })}
            </AlertDescription>
          </Alert>
        )}

        {!isSingleMode ? (
          <div className="grid overflow-hidden rounded-md border sm:grid-cols-3">
            <div className="border-b p-3 sm:border-e sm:border-b-0">
              <div className="text-muted-foreground text-[11px] font-medium tracking-wide uppercase">{t('coreEditor.outbound.latency.total', { defaultValue: 'Total' })}</div>
              <div className="mt-1 text-lg font-semibold tabular-nums">{sortedLatencies.length}</div>
            </div>
            <div className="border-b p-3 sm:border-e sm:border-b-0">
              <div className="text-muted-foreground text-[11px] font-medium tracking-wide uppercase">{t('coreEditor.outbound.latency.alive', { defaultValue: 'Alive' })}</div>
              <div className="mt-1 text-lg font-semibold tabular-nums">
                {aliveCount}/{sortedLatencies.length || 0}
              </div>
            </div>
            <div className="p-3">
              <div className="text-muted-foreground text-[11px] font-medium tracking-wide uppercase">{t('coreEditor.outbound.latency.average', { defaultValue: 'Average delay' })}</div>
              <div dir="ltr" className="mt-1 text-lg font-semibold tabular-nums">
                {averageDelay === null ? '-' : `${averageDelay} ms`}
              </div>
            </div>
          </div>
        ) : null}

        {errorMessage && (
          <Alert variant="destructive">
            <AlertDescription>{errorMessage}</AlertDescription>
          </Alert>
        )}

        <div>
          {isTesting && !sortedLatencies.length ? (
            <div className="flex min-h-48 items-center justify-center rounded-md border border-dashed">
              <div className="text-muted-foreground flex items-center gap-2 text-sm">
                <Loader2 className="h-4 w-4 animate-spin" />
                {isSingleMode
                  ? t('coreEditor.outbound.latency.loading', { defaultValue: 'Testing outbound...' })
                  : t('coreEditor.outbound.latency.loadingAll', { defaultValue: 'Testing outbounds...' })}
              </div>
            </div>
          ) : sortedLatencies.length ? (
            <div className="overflow-hidden rounded-md border">
              {sortedLatencies.map(item => {
                const health = getLatencyHealth(item)
                return (
                  <div key={`${item.name}-${item.latency?.source}-${item.latency?.link}`} className="border-b p-3 last:border-b-0">
                    <div className="flex min-w-0 flex-col gap-3 md:flex-row md:items-start md:justify-between">
                      <div className="min-w-0 space-y-2">
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          {item.alive ? <CircleCheck className="h-4 w-4 shrink-0 text-green-500" /> : <CircleX className="text-destructive h-4 w-4 shrink-0" />}
                          <span className="min-w-0 truncate text-sm font-semibold" dir="ltr">
                            {item.name}
                          </span>
                        </div>
                        {item.latency?.link && item.latency.link !== item.name ? (
                          <div className="text-muted-foreground line-clamp-2 font-mono text-xs break-all" dir="ltr">
                            {item.latency.link}
                          </div>
                        ) : null}
                      </div>
                      <Badge dir="ltr" variant="outline" className={cn('w-fit shrink-0 font-mono text-xs', getLatencyClassName(health))}>
                        {health === 'ok'
                          ? `${item.delay} ms`
                          : item.test
                            ? t('coreEditor.outbound.latency.failed', { defaultValue: 'Failed' })
                            : t('coreEditor.outbound.latency.unreachable', { defaultValue: 'Unreachable' })}
                      </Badge>
                    </div>

                    <Separator className="my-3" />

                    {item.test ? <LiveTestDetails result={item.test} testTypeLabel={testTypes[item.test.mode as TestType]?.label ?? item.test.mode} /> : null}
                    {item.latency ? (
                      <div className="text-muted-foreground grid gap-2 text-xs sm:grid-cols-2">
                        <div className="min-w-0">
                          <span>{t('coreEditor.outbound.latency.lastTry', { defaultValue: 'Last try' })}: </span>
                          <span className="text-foreground" dir="ltr">
                            {formatTimestamp(item.latency.last_try_time, t)}
                          </span>
                        </div>
                        <div className="min-w-0">
                          <span>{t('coreEditor.outbound.latency.lastSeen', { defaultValue: 'Last seen' })}: </span>
                          <span className="text-foreground" dir="ltr">
                            {formatTimestamp(item.latency.last_seen_time, t)}
                          </span>
                        </div>
                      </div>
                    ) : null}
                  </div>
                )
              })}
            </div>
          ) : (
            <div className="text-muted-foreground flex min-h-48 items-center justify-center rounded-md border border-dashed px-4 text-center text-sm">
              {isSingleMode
                ? t('coreEditor.outbound.latency.empty', { defaultValue: 'Select a connected node and run the test.' })
                : t('coreEditor.outbound.latency.emptyAll', { defaultValue: 'Select a connected node and test all outbounds.' })}
            </div>
          )}
        </div>
      </div>
    </CoreEditorFormDialog>
  )
}
