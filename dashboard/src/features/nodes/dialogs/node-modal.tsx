import { Accordion, AccordionContent, AccordionItem, AccordionTrigger } from '@/components/ui/accordion'
import { DecimalInput } from '@/components/common/decimal-input'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogFooter, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Form, FormControl, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import useDirDetection from '@/hooks/use-dir-detection'
import useDynamicErrorHandler from '@/hooks/use-dynamic-errors.ts'
import { cn } from '@/lib/utils'
import { CoresSimpleResponse, DataLimitResetStrategy, getNode, pinExistingNode, NodeConnectionType, NodeResponse, useCreateNode, useGetNode, useModifyNode } from '@/service/api'
import { formatBytes, gbToBytes } from '@/utils/formatByte'
import { queryClient } from '@/utils/query-client'
import { AlertTriangle, Loader2, RefreshCw, Settings, Server, Pencil } from 'lucide-react'
import React, { useEffect, useRef, useState } from 'react'
import { UseFormReturn } from 'react-hook-form'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { v4 as uuidv4 } from 'uuid'
import { LoaderButton } from '@/components/ui/loader-button'
import { inferNodeVerification, nodeVerificationPayload, type NodeFormValues } from '@/features/nodes/forms/node-form'
import type { CoreSimple } from '@/service/api'
import { NodeInstallation } from './node-installation'

// A node without a core runs the default core (id 1, which cannot be deleted).
// Editing must show and send that core, not the first one in the admin's order.
const DEFAULT_CORE_CONFIG_ID = 1

interface NodeModalProps {
  isDialogOpen: boolean
  onOpenChange: (open: boolean) => void
  form: UseFormReturn<NodeFormValues>
  editingNode: boolean
  editingNodeId?: number
  initialNodeData?: NodeResponse
  coresData?: CoresSimpleResponse
  onSuccess?: () => void
}

export default function NodeModal({ isDialogOpen, onOpenChange, form, editingNode, editingNodeId, initialNodeData, coresData, onSuccess }: NodeModalProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const addNodeMutation = useCreateNode()
  const modifyNodeMutation = useModifyNode()
  const handleError = useDynamicErrorHandler()
  const cores = coresData?.cores
  const isLoadingCores = false
  const [statusChecking, setStatusChecking] = useState(false)
  const [errorDetails, setErrorDetails] = useState<string | null>(null)
  const [autoCheck, setAutoCheck] = useState(false)
  const [showErrorDetails, setShowErrorDetails] = useState(false)
  const [debouncedValues, setDebouncedValues] = useState<NodeFormValues | null>(null)
  const [isFetchingNodeData, setIsFetchingNodeData] = useState(false)

  const { data: node, refetch: refetchNode } = useGetNode(
    editingNodeId || 0,
    editingNode && editingNodeId
      ? {
          query: {
            enabled: editingNode && !!editingNodeId && isDialogOpen,
            initialData: initialNodeData,
            refetchInterval: 5000,
            refetchOnMount: false,
            staleTime: 0,
            gcTime: 0,
          },
        }
      : { query: { enabled: false } },
  )

  const currentNode = node || initialNodeData
  const [manual, setManual] = useState(false)
  const [pinning, setPinning] = useState(false)
  useEffect(() => {
    if (!isDialogOpen) setManual(false)
  }, [isDialogOpen])
  const lastSyncedNodeRef = useRef<NodeResponse | null>(null)

  useEffect(() => {
    if (isDialogOpen) {
      setErrorDetails(null)
      setAutoCheck(true)
      setIsFetchingNodeData(false)
      lastSyncedNodeRef.current = null
    }
  }, [isDialogOpen])

  // Update form when node data changes (from auto-refresh or external updates)
  useEffect(() => {
    if (!isDialogOpen || !editingNode || !editingNodeId || !node) return

    // Skip if form is dirty (user has made changes)
    if (form.formState.isDirty) return

    // Skip if this is the same node data we already synced
    // Compare key fields that change externally (status, message, versions, usage)
    const lastSynced = lastSyncedNodeRef.current
    if (
      lastSynced &&
      lastSynced.id === node.id &&
      lastSynced.status === node.status &&
      lastSynced.message === node.message &&
      (lastSynced.core_version ?? lastSynced.xray_version) === (node.core_version ?? node.xray_version) &&
      lastSynced.node_version === node.node_version &&
      lastSynced.uplink === node.uplink &&
      lastSynced.downlink === node.downlink &&
      lastSynced.name === node.name &&
      lastSynced.address === node.address &&
      lastSynced.port === node.port &&
      lastSynced.server_ca === node.server_ca &&
      lastSynced.certificate_sha256 === node.certificate_sha256
    ) {
      return
    }

    // Update form with new node data
    const dataLimitBytes = node.data_limit ?? null
    const dataLimitGB = dataLimitBytes !== null && dataLimitBytes !== undefined && dataLimitBytes > 0 ? dataLimitBytes / (1024 * 1024 * 1024) : 0

    form.reset(
      {
        name: node.name,
        address: node.address,
        port: node.port,
        api_port: node.api_port ?? null,
        usage_coefficient: node.usage_coefficient,
        connection_type: node.connection_type,
        server_ca: node.server_ca,
        certificate_sha256: node.certificate_sha256 ?? null,
        verification: inferNodeVerification(node),
        keep_alive: node.keep_alive,
        keep_alive_unit: 'seconds',
        api_key: (node.api_key as string) || '',
        core_config_id: node.core_config_id ?? DEFAULT_CORE_CONFIG_ID,
        data_limit: dataLimitGB,
        data_limit_reset_strategy: node.data_limit_reset_strategy ?? DataLimitResetStrategy.no_reset,
        reset_time: node.reset_time ?? null,
        default_timeout: node.default_timeout ?? 10,
        internal_timeout: node.internal_timeout ?? 15,
        proxy_url: node.proxy_url ?? '',
      },
      { keepDirty: false, keepValues: false },
    )

    lastSyncedNodeRef.current = node
  }, [node, isDialogOpen, editingNode, editingNodeId, form, cores])

  useEffect(() => {
    const values = form.getValues()
    const timer = setTimeout(() => {
      setDebouncedValues(values)
    }, 1000)

    return () => clearTimeout(timer)
  }, [form.watch('name'), form.watch('address'), form.watch('port'), form.watch('api_key')])

  useEffect(() => {
    if (!isDialogOpen || !autoCheck || editingNode || !debouncedValues) return

    const { name, address, port, api_key } = debouncedValues
    if (name && address && port && api_key) {
      checkNodeStatus()
    }
  }, [debouncedValues])

  useEffect(() => {
    if (editingNode && isDialogOpen && editingNodeId) {
      checkNodeStatus()
    }
  }, [editingNode, isDialogOpen, editingNodeId])
  useEffect(() => {
    if (editingNode && editingNodeId) {
      if (initialNodeData) {
        const nodeData = initialNodeData

        const dataLimitBytes = nodeData.data_limit ?? null
        const dataLimitGB = dataLimitBytes !== null && dataLimitBytes !== undefined && dataLimitBytes > 0 ? dataLimitBytes / (1024 * 1024 * 1024) : 0

        form.reset({
          name: nodeData.name,
          address: nodeData.address,
          port: nodeData.port,
          api_port: nodeData.api_port ?? null,
          usage_coefficient: nodeData.usage_coefficient,
          connection_type: nodeData.connection_type,
          server_ca: nodeData.server_ca,
          certificate_sha256: nodeData.certificate_sha256 ?? null,
          verification: inferNodeVerification(nodeData),
          keep_alive: nodeData.keep_alive,
          keep_alive_unit: 'seconds',
          api_key: (nodeData.api_key as string) || '',
          core_config_id: nodeData.core_config_id ?? DEFAULT_CORE_CONFIG_ID,
          data_limit: dataLimitGB,
          data_limit_reset_strategy: nodeData.data_limit_reset_strategy ?? DataLimitResetStrategy.no_reset,
          reset_time: nodeData.reset_time ?? null,
          default_timeout: nodeData.default_timeout ?? 10,
          internal_timeout: nodeData.internal_timeout ?? 15,
          proxy_url: nodeData.proxy_url ?? '',
        })
        lastSyncedNodeRef.current = nodeData
        setIsFetchingNodeData(false)
      } else {
        const fetchNodeData = async () => {
          setIsFetchingNodeData(true)
          try {
            const nodeData = await getNode(editingNodeId)

            const dataLimitBytes = nodeData.data_limit ?? null
            const dataLimitGB = dataLimitBytes !== null && dataLimitBytes !== undefined && dataLimitBytes > 0 ? dataLimitBytes / (1024 * 1024 * 1024) : 0

            form.reset({
              name: nodeData.name,
              address: nodeData.address,
              port: nodeData.port,
              api_port: nodeData.api_port ?? null,
              usage_coefficient: nodeData.usage_coefficient,
              connection_type: nodeData.connection_type,
              server_ca: nodeData.server_ca,
              certificate_sha256: nodeData.certificate_sha256 ?? null,
              verification: inferNodeVerification(nodeData),
              keep_alive: nodeData.keep_alive,
              keep_alive_unit: 'seconds',
              api_key: (nodeData.api_key as string) || '',
              core_config_id: nodeData.core_config_id ?? DEFAULT_CORE_CONFIG_ID,
              data_limit: dataLimitGB,
              data_limit_reset_strategy: nodeData.data_limit_reset_strategy ?? DataLimitResetStrategy.no_reset,
              reset_time: nodeData.reset_time ?? null,
              default_timeout: nodeData.default_timeout ?? 10,
              internal_timeout: nodeData.internal_timeout ?? 15,
              proxy_url: nodeData.proxy_url ?? '',
            })
            lastSyncedNodeRef.current = nodeData
          } catch (error) {
            console.error('Error fetching node data:', error)
            toast.error(t('nodes.fetchFailed'))
          } finally {
            setIsFetchingNodeData(false)
          }
        }

        fetchNodeData()
      }
    } else {
      form.reset({
        name: '',
        address: '',
        port: 62050,
        api_port: 62051,
        usage_coefficient: 1,
        connection_type: NodeConnectionType.grpc,
        server_ca: '',
        certificate_sha256: null,
        verification: 'trusted',
        keep_alive: 60,
        keep_alive_unit: 'seconds',
        api_key: '',
        core_config_id: cores?.[0]?.id,
        data_limit: 0,
        data_limit_reset_strategy: DataLimitResetStrategy.no_reset,
        reset_time: -1,
        default_timeout: 10,
        internal_timeout: 15,
        proxy_url: '',
      })
    }
  }, [editingNode, editingNodeId, isDialogOpen, cores, initialNodeData, form])

  useEffect(() => {
    if (isDialogOpen && cores?.[0]?.id) {
      const currentValue = form.getValues('core_config_id')
      if (!currentValue || currentValue < 1) {
        form.setValue('core_config_id', cores[0].id, { shouldValidate: true })
      }
    }
  }, [isDialogOpen, cores, form])

  useEffect(() => {
    if (isDialogOpen) {
      const currentValue = form.getValues('data_limit_reset_strategy')
      if (currentValue === undefined || currentValue === null) {
        form.setValue('data_limit_reset_strategy', DataLimitResetStrategy.no_reset, { shouldValidate: true })
      }
    }
  }, [isDialogOpen, form])

  const checkNodeStatus = async () => {
    const values = form.getValues()

    if (!values.name || !values.address || !values.port) {
      return
    }

    setStatusChecking(true)
    setErrorDetails(null)

    try {
      if (editingNode && editingNodeId) {
        await refetchNode()
      } else {
        setErrorDetails(t('nodeModal.statusMessages.checkUnavailableForNew'))
      }
    } catch (error: any) {
      console.error('Node status check failed:', error)
      setErrorDetails(error?.message || 'Failed to connect to node. Please check your connection settings.')
    } finally {
      setStatusChecking(false)
    }
  }
  useEffect(() => {
    if (currentNode?.status === 'error') {
      setErrorDetails(currentNode.message || 'Node has an error')
    } else if (currentNode?.status) {
      setErrorDetails(null)
    }
  }, [currentNode?.status, currentNode?.message])

  const saving = addNodeMutation.isPending || modifyNodeMutation.isPending
  // Saving would restore the old PEM, and a late result would close another node's dialog.
  const changeOpen = (open: boolean) => {
    if (!pinning) onOpenChange(open)
  }

  const onSubmit = async (values: NodeFormValues) => {
    if (pinning) return
    try {
      const keepAliveUnit = values.keep_alive_unit ?? 'seconds'
      const keepAliveInSeconds = keepAliveUnit === 'minutes' ? values.keep_alive * 60 : keepAliveUnit === 'hours' ? values.keep_alive * 3600 : values.keep_alive

      const baseData = {
        ...values,
        ...nodeVerificationPayload(values),
        verification: undefined,
        keep_alive: keepAliveInSeconds,
        keep_alive_unit: undefined,
        data_limit: gbToBytes(values.data_limit),
        reset_time: values.reset_time !== null && values.reset_time !== undefined ? values.reset_time : -1,
        api_port: values.api_port ?? undefined,
        proxy_url: values.proxy_url?.trim() || null,
      }

      let nodeId: number | undefined

      if (editingNode && editingNodeId) {
        const modifyData: typeof baseData & { data_limit_reset_strategy?: DataLimitResetStrategy | null } = {
          ...baseData,
          data_limit_reset_strategy:
            values.data_limit_reset_strategy !== undefined ? (values.data_limit_reset_strategy === null ? DataLimitResetStrategy.no_reset : values.data_limit_reset_strategy) : undefined,
        }
        await modifyNodeMutation.mutateAsync({
          nodeId: editingNodeId,
          data: modifyData,
        })
        nodeId = editingNodeId
        toast.success(
          t('nodes.editSuccess', {
            name: values.name,
            defaultValue: 'Node «{name}» has been updated successfully',
          }),
        )
      } else {
        const createData: typeof baseData & { data_limit_reset_strategy?: DataLimitResetStrategy } = {
          ...baseData,
          data_limit_reset_strategy: values.data_limit_reset_strategy ?? DataLimitResetStrategy.no_reset,
        }
        const result = await addNodeMutation.mutateAsync({
          data: createData,
        })
        nodeId = result?.id
        toast.success(
          t('nodes.createSuccess', {
            name: values.name,
            defaultValue: 'Node «{name}» has been created successfully',
          }),
        )
      }

      if (nodeId && editingNode) {
        queryClient.invalidateQueries({ queryKey: [`/api/node/${nodeId}`] })
        lastSyncedNodeRef.current = null
      }
      queryClient.invalidateQueries({ queryKey: ['/api/nodes'] })
      queryClient.invalidateQueries({ queryKey: ['/api/nodes/simple'] })
      onSuccess?.()
      onOpenChange(false)
      form.reset()
    } catch (error: any) {
      const fields = ['name', 'address', 'port', 'core_config_id', 'api_key', 'keep_alive_unit', 'keep_alive', 'server_ca', 'certificate_sha256', 'connection_type', 'proxy_url', '']
      handleError({ error, fields, form, contextKey: 'nodes' })
    }
  }

  const finishEnrollment = () => {
    for (const path of ['/api/nodes', '/api/nodes/simple']) queryClient.invalidateQueries({ queryKey: [path] })
    if (editingNodeId) queryClient.invalidateQueries({ queryKey: [`/api/node/${editingNodeId}`] })
    onSuccess?.()
    onOpenChange(false)
  }

  if (!editingNode && !manual)
    return (
      <Dialog open={isDialogOpen} onOpenChange={onOpenChange}>
        <DialogContent dir={dir} className="sm:max-w-[520px]" onOpenAutoFocus={e => e.preventDefault()}>
          <DialogHeader>
            <DialogTitle>{t('nodeModal.title')}</DialogTitle>
            <DialogDescription>{t('nodeModal.description')}</DialogDescription>
          </DialogHeader>
          <NodeInstallation cores={cores ?? []} manual={() => setManual(true)} done={finishEnrollment} />
        </DialogContent>
      </Dialog>
    )

  return (
    <Dialog open={isDialogOpen} onOpenChange={changeOpen}>
      <DialogContent className="h-full max-w-full focus:outline-none sm:h-auto sm:max-w-[640px]" onOpenAutoFocus={e => e.preventDefault()}>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            {editingNode ? <Pencil className="h-5 w-5" /> : <Server className="h-5 w-5" />}
            <span>{editingNode ? t('editNode.title') : t('nodeModal.title')}</span>
          </DialogTitle>
          <DialogDescription className="sr-only">{t('nodeModal.description', { defaultValue: 'Configure node settings and connection details.' })}</DialogDescription>
        </DialogHeader>

        {!editingNode && (
          <Button variant="outline" type="button" onClick={() => setManual(false)}>
            {t('enrollment.back')}
          </Button>
        )}
        <div className="flex flex-col gap-4">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <div
                className={`h-2 w-2 rounded-full ${
                  currentNode?.status === 'connecting' || (statusChecking && !currentNode?.status)
                    ? 'bg-yellow-500 dark:bg-yellow-400'
                    : currentNode?.status === 'connected'
                      ? 'bg-green-500 dark:bg-green-400'
                      : currentNode?.status === 'error'
                        ? 'bg-red-500 dark:bg-red-400'
                        : currentNode?.status === 'limited'
                          ? 'bg-orange-500 dark:bg-orange-400'
                          : 'bg-gray-500 dark:bg-gray-400'
                }`}
              />
              <span className="text-foreground text-sm font-medium">
                {currentNode?.status === 'connecting' || (statusChecking && !currentNode?.status)
                  ? t('nodeModal.status.connecting')
                  : currentNode?.status === 'connected'
                    ? t('nodeModal.status.connected')
                    : currentNode?.status === 'error'
                      ? t('nodeModal.status.error')
                      : currentNode?.status === 'limited'
                        ? t('status.limited', { defaultValue: 'Limited' })
                        : t('nodeModal.status.disabled')}
              </span>
              {currentNode?.status === 'error' && (
                <Button variant="ghost" size="sm" onClick={() => setShowErrorDetails(!showErrorDetails)} className="text-muted-foreground hover:text-foreground h-6 px-2 text-xs">
                  {showErrorDetails ? t('nodeModal.hideDetails') : t('nodeModal.showDetails')}
                </Button>
              )}
            </div>
            <Button variant="outline" size="sm" onClick={checkNodeStatus} disabled={statusChecking || !form.formState.isValid} className="flex-shrink-0 px-2 text-xs">
              {statusChecking ? (
                <div className="flex items-center gap-1">
                  <Loader2 className="h-3 w-3 animate-spin" />
                  <span className="text-xs">{t('nodeModal.statusChecking')}</span>
                </div>
              ) : (
                <div className="flex items-center gap-1">
                  <RefreshCw className="h-3 w-3" />
                  <span className="text-xs">{t('nodeModal.statusCheck')}</span>
                </div>
              )}
            </Button>
          </div>
          {showErrorDetails && currentNode?.status === 'error' && (
            <div
              dir="ltr"
              className="max-h-32 overflow-y-auto rounded bg-red-50 p-3 text-xs break-words whitespace-pre-wrap text-red-500 dark:bg-red-900/20 dark:text-red-400"
              style={{ whiteSpace: 'pre-line' }}
            >
              {errorDetails || currentNode?.message}
            </div>
          )}
        </div>

        <Form {...form}>
          <form onSubmit={form.handleSubmit(onSubmit)} className="flex flex-col" inert={pinning}>
            <div
              className={cn(
                '-mr-2 overflow-y-auto px-1 pr-2 sm:-mr-4 sm:px-2 sm:pr-4',
                showErrorDetails && currentNode?.status === 'error' ? 'max-h-[62.3dvh] sm:max-h-[56.8dvh]' : 'max-h-[71dvh] sm:max-h-[70dvh]',
                isFetchingNodeData && 'pointer-events-none blur-sm',
              )}
            >
              <div className="flex flex-col gap-4 pb-4">
                <div className="w-full space-y-4">
                  <FormField
                    control={form.control}
                    name="name"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>{t('nodeModal.name')}</FormLabel>
                        <FormControl>
                          <Input isError={!!form.formState.errors.name} placeholder={t('nodeModal.namePlaceholder')} {...field} />
                        </FormControl>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <FormField
                      control={form.control}
                      name="address"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>{t('nodeModal.address')}</FormLabel>
                          <FormControl>
                            <Input isError={!!form.formState.errors.address} placeholder={t('nodeModal.addressPlaceholder')} {...field} />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />

                    <FormField
                      control={form.control}
                      name="port"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>{t('nodeModal.port')}</FormLabel>
                          <FormControl>
                            <Input
                              isError={!!form.formState.errors.port}
                              type="number"
                              placeholder={t('nodeModal.portPlaceholder')}
                              {...field}
                              onChange={e => field.onChange(parseInt(e.target.value))}
                            />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>

                  <FormField
                    control={form.control}
                    name="core_config_id"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>{t('nodeModal.coreConfig')}</FormLabel>
                        <Select onValueChange={value => field.onChange(parseInt(value))} value={field.value ? field.value.toString() : t('nodeModal.selectCoreConfig')} disabled={isLoadingCores}>
                          <FormControl>
                            <SelectTrigger>
                              <SelectValue placeholder={isLoadingCores ? t('loading', { defaultValue: 'Loading...' }) : t('nodeModal.selectCoreConfig')} />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            {isLoadingCores ? (
                              <SelectItem value="__loading_cores__" disabled>
                                <span className="flex items-center gap-2">
                                  <Loader2 className="h-3 w-3 animate-spin" />
                                  {t('loading', { defaultValue: 'Loading...' })}
                                </span>
                              </SelectItem>
                            ) : (
                              cores?.map((core: CoreSimple) => (
                                <SelectItem key={core.id} value={core.id.toString()}>
                                  {core.name}
                                </SelectItem>
                              ))
                            )}
                          </SelectContent>
                        </Select>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="api_key"
                    render={({ field }) => {
                      const generateUUID = () => {
                        field.onChange(uuidv4())
                      }
                      return (
                        <FormItem>
                          <FormLabel>{t('nodeModal.apiKey')}</FormLabel>
                          <FormControl>
                            <div className={cn('flex w-full min-w-0 items-center gap-2', dir === 'rtl' && 'flex-row-reverse')}>
                              <Input
                                isError={!!form.formState.errors.api_key}
                                type="text"
                                placeholder={t('nodeModal.apiKeyPlaceholder')}
                                autoComplete="off"
                                className="min-w-0"
                                {...field}
                                onChange={e => field.onChange(e.target.value)}
                              />
                              <Button type="button" variant="ghost" size="icon" onClick={generateUUID} className="shrink-0" title={t('nodeModal.generateApiKey', { defaultValue: 'Generate API key' })}>
                                <RefreshCw className="h-3 w-3" aria-hidden />
                              </Button>
                            </div>
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )
                    }}
                  />
                  <FormField
                    control={form.control}
                    name="verification"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>{t('nodeModal.verification')}</FormLabel>
                        <Select value={field.value} onValueChange={field.onChange}>
                          <FormControl>
                            <SelectTrigger>
                              <SelectValue />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            <SelectItem value="trusted">{t('nodeModal.verificationTrusted')}</SelectItem>
                            <SelectItem value="fingerprint">{t('nodeModal.verificationFingerprint')}</SelectItem>
                            <SelectItem value="pem">{t('nodeModal.verificationPem')}</SelectItem>
                          </SelectContent>
                        </Select>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                  {form.watch('verification') === 'trusted' && <p className="text-muted-foreground text-sm">{t('nodeModal.systemTrust')}</p>}
                  {form.watch('verification') === 'pem' && (
                    <div role="alert" className="flex items-start gap-2 rounded-md border border-amber-500/50 bg-amber-500/10 p-3 text-amber-800 dark:text-amber-200">
                      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                      <div>
                        <p className="text-sm font-medium">{t('nodeModal.legacyPemWarning')}</p>
                        {editingNodeId && currentNode?.server_ca && !currentNode.certificate_sha256 && (
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            className="mt-2"
                            disabled={pinning || saving || form.formState.isDirty}
                            onClick={async () => {
                              setPinning(true)
                              try {
                                await pinExistingNode(editingNodeId)
                                toast.success(t('enrollment.pinned'))
                                finishEnrollment()
                              } catch (error) {
                                // Only a rejected verification proves that the PEM is unchanged.
                                const rejected = [400, 409].includes((error as { status?: number }).status ?? 0)
                                toast.error(t(rejected ? 'enrollment.pinError' : 'enrollment.requestError'))
                                // The pin may be saved. Close, so this form cannot write the old PEM back.
                                if (!rejected) finishEnrollment()
                              } finally {
                                setPinning(false)
                              }
                            }}
                          >
                            {t('enrollment.pin')}
                          </Button>
                        )}
                      </div>
                    </div>
                  )}
                  {form.watch('verification') === 'fingerprint' && (
                    <>
                      <FormField
                        control={form.control}
                        name="certificate_sha256"
                        render={({ field }) => (
                          <FormItem>
                            <FormLabel>{t('nodeModal.verificationFingerprint')}</FormLabel>
                            <FormControl>
                              <Input dir="ltr" className="font-mono text-xs" {...field} value={field.value ?? ''} />
                            </FormControl>
                            <FormMessage />
                          </FormItem>
                        )}
                      />
                      <p className="text-muted-foreground text-sm">{t('nodeModal.fingerprintHelp')}</p>
                    </>
                  )}
                  {form.watch('verification') === 'pem' && (
                    <FormField
                      control={form.control}
                      name="server_ca"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>{t('nodeModal.certificate')}</FormLabel>
                          <FormControl>
                            <Textarea
                              dir="ltr"
                              placeholder={t('nodeModal.certificatePlaceholder')}
                              className={cn('h-[200px] font-mono text-xs', !!form.formState.errors.server_ca && 'border-destructive')}
                              {...field}
                            />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  )}
                  <Accordion type="single" collapsible className="!mt-0 mb-2 w-full pb-2">
                    <AccordionItem className="rounded-sm border px-4 [&_[data-state=closed]]:no-underline [&_[data-state=open]]:no-underline" value="advanced-settings">
                      <AccordionTrigger>
                        <div className="flex items-center gap-2">
                          <Settings className="h-4 w-4" />
                          <span>{t('settings.notifications.advanced.title')}</span>
                        </div>
                      </AccordionTrigger>
                      <AccordionContent className="px-2">
                        <div className="flex flex-col gap-4">
                          <div className="flex flex-col gap-4 sm:flex-row">
                            <FormField
                              control={form.control}
                              name="usage_coefficient"
                              render={({ field }) => (
                                <FormItem className="flex-1">
                                  <FormLabel>{t('nodeModal.usageRatio')}</FormLabel>
                                  <FormControl>
                                    <Input
                                      isError={!!form.formState.errors.usage_coefficient}
                                      type="number"
                                      step="0.1"
                                      min="0"
                                      placeholder={t('nodeModal.usageRatioPlaceholder')}
                                      {...field}
                                      onChange={e => field.onChange(parseFloat(e.target.value))}
                                    />
                                  </FormControl>
                                  <FormMessage />
                                </FormItem>
                              )}
                            />
                            <FormField
                              control={form.control}
                              name="api_port"
                              render={({ field }) => (
                                <FormItem className="flex-1">
                                  <FormLabel>
                                    {t('nodeModal.apiPort')} ({t('enrollment.zero')})
                                  </FormLabel>
                                  <FormControl>
                                    <Input
                                      isError={!!form.formState.errors.api_port}
                                      type="number"
                                      placeholder={t('nodeModal.apiPortPlaceholder')}
                                      {...field}
                                      value={field.value ?? ''}
                                      onChange={e => {
                                        const value = e.target.value
                                        if (value === '') {
                                          field.onChange(null)
                                        } else {
                                          const numValue = parseInt(value)
                                          if (!isNaN(numValue) && numValue >= 0) {
                                            field.onChange(numValue)
                                          }
                                        }
                                      }}
                                    />
                                  </FormControl>
                                  <FormMessage />
                                </FormItem>
                              )}
                            />
                          </div>

                          <FormField
                            control={form.control}
                            name="connection_type"
                            render={({ field }) => (
                              <FormItem className="w-full">
                                <FormLabel>{t('nodeModal.connectionType')}</FormLabel>
                                <Select onValueChange={field.onChange} defaultValue={field.value}>
                                  <FormControl>
                                    <SelectTrigger>
                                      <SelectValue placeholder="Rest" />
                                    </SelectTrigger>
                                  </FormControl>
                                  <SelectContent>
                                    <SelectItem value={NodeConnectionType.grpc}>gRPC</SelectItem>
                                    <SelectItem value={NodeConnectionType.rest}>Rest</SelectItem>
                                  </SelectContent>
                                </Select>
                                <FormMessage />
                              </FormItem>
                            )}
                          />

                          <FormField
                            control={form.control}
                            name="keep_alive"
                            render={({ field }) => {
                              const [displayValue, setDisplayValue] = useState<string>(field.value?.toString() || '')
                              const [unit, setUnit] = useState<'seconds' | 'minutes' | 'hours'>('seconds')

                              const convertToSeconds = (value: number, fromUnit: 'seconds' | 'minutes' | 'hours') => {
                                switch (fromUnit) {
                                  case 'minutes':
                                    return value * 60
                                  case 'hours':
                                    return value * 3600
                                  default:
                                    return value
                                }
                              }

                              const convertFromSeconds = (seconds: number, toUnit: 'seconds' | 'minutes' | 'hours') => {
                                switch (toUnit) {
                                  case 'minutes':
                                    return Math.floor(seconds / 60)
                                  case 'hours':
                                    return Math.floor(seconds / 3600)
                                  default:
                                    return seconds
                                }
                              }

                              return (
                                <FormItem>
                                  <FormLabel>{t('nodeModal.keepAlive')}</FormLabel>
                                  <div className="flex flex-col gap-1.5">
                                    <p className="text-muted-foreground text-xs">{t('nodeModal.keepAliveDescription')}</p>
                                    <div className="flex flex-col gap-2 sm:flex-row">
                                      <FormControl>
                                        <Input
                                          isError={!!form.formState.errors.keep_alive}
                                          type="number"
                                          value={displayValue ?? ''}
                                          onChange={e => {
                                            const value = e.target.value
                                            setDisplayValue(value)
                                            const numValue = parseInt(value) || 0
                                            field.onChange(convertToSeconds(numValue, unit))
                                          }}
                                        />
                                      </FormControl>
                                      <Select
                                        value={unit}
                                        onValueChange={(value: 'seconds' | 'minutes' | 'hours') => {
                                          setUnit(value)
                                          const currentSeconds = field.value || 0
                                          const newDisplayValue = convertFromSeconds(currentSeconds, value)
                                          setDisplayValue(newDisplayValue.toString())
                                        }}
                                      >
                                        <SelectTrigger className="flex-1">
                                          <SelectValue />
                                        </SelectTrigger>
                                        <SelectContent>
                                          <SelectItem value="seconds">{t('nodeModal.seconds')}</SelectItem>
                                          <SelectItem value="minutes">{t('nodeModal.minutes')}</SelectItem>
                                          <SelectItem value="hours">{t('nodeModal.hours')}</SelectItem>
                                        </SelectContent>
                                      </Select>
                                    </div>
                                  </div>
                                  <FormMessage />
                                </FormItem>
                              )
                            }}
                          />

                          <div className="flex flex-col gap-4">
                            <FormField
                              control={form.control}
                              name="data_limit"
                              render={({ field }) => (
                                <FormItem className="relative h-full flex-1">
                                  <FormLabel>{t('nodeModal.dataLimit')}</FormLabel>
                                  <FormControl>
                                    <DecimalInput
                                      isError={!!form.formState.errors.data_limit}
                                      placeholder={t('nodeModal.dataLimitPlaceholder', { defaultValue: 'e.g. 1' })}
                                      value={field.value}
                                      emptyValue={0}
                                      zeroValue={0}
                                      formatDisplayValue={value => String(parseFloat(value.toFixed(9)))}
                                      normalizeDisplayValueOnBlur={value => parseFloat(value.toFixed(9))}
                                      onValueChange={value => field.onChange(value ?? 0)}
                                    />
                                  </FormControl>
                                  {field.value !== null && field.value !== undefined && field.value > 0 && field.value < 1 && (
                                    <p dir="ltr" className={cn('text-muted-foreground absolute top-full right-0 mt-1 w-full text-xs', dir === 'rtl' ? 'text-left' : 'text-end')}>
                                      {formatBytes(Math.round(field.value * 1024 * 1024 * 1024))}
                                    </p>
                                  )}
                                  <FormMessage />
                                </FormItem>
                              )}
                            />

                            {form.watch('data_limit') !== null && form.watch('data_limit') !== undefined && Number(form.watch('data_limit')) > 0 && (
                              <FormField
                                control={form.control}
                                name="data_limit_reset_strategy"
                                render={({ field }) => {
                                  const selectValue = (field.value === null || field.value === undefined || field.value === DataLimitResetStrategy.no_reset ? 'none' : field.value) || 'none'

                                  return (
                                    <FormItem>
                                      <FormLabel>{t('nodeModal.dataLimitResetStrategy')}</FormLabel>
                                      <Select
                                        onValueChange={value => {
                                          field.onChange(value === 'none' ? DataLimitResetStrategy.no_reset : value)
                                        }}
                                        value={selectValue}
                                      >
                                        <FormControl>
                                          <SelectTrigger>
                                            <SelectValue placeholder={t('nodeModal.selectDataLimitResetStrategy')} />
                                          </SelectTrigger>
                                        </FormControl>
                                        <SelectContent>
                                          <SelectItem value="none">{t('nodeModal.noReset')}</SelectItem>
                                          <SelectItem value={DataLimitResetStrategy.day}>{t('nodeModal.day')}</SelectItem>
                                          <SelectItem value={DataLimitResetStrategy.week}>{t('nodeModal.week')}</SelectItem>
                                          <SelectItem value={DataLimitResetStrategy.month}>{t('nodeModal.month')}</SelectItem>
                                          <SelectItem value={DataLimitResetStrategy.year}>{t('nodeModal.year')}</SelectItem>
                                        </SelectContent>
                                      </Select>
                                      <FormMessage />
                                    </FormItem>
                                  )
                                }}
                              />
                            )}

                            <FormField
                              control={form.control}
                              name="reset_time"
                              render={({ field }) => {
                                const resetStrategy = form.watch('data_limit_reset_strategy')

                                const decodeResetTime = (value: number | null | undefined, strategy: string | null | undefined): { day?: number; time: Date | null } => {
                                  if (value === null || value === undefined || value === -1 || !strategy || strategy === DataLimitResetStrategy.no_reset) {
                                    return { time: null }
                                  }

                                  const SECONDS_PER_DAY = 86400
                                  let day: number | undefined
                                  let seconds: number

                                  switch (strategy) {
                                    case DataLimitResetStrategy.day:
                                      seconds = value
                                      break
                                    case DataLimitResetStrategy.week:
                                      day = Math.floor(value / SECONDS_PER_DAY)
                                      seconds = value % SECONDS_PER_DAY
                                      break
                                    case DataLimitResetStrategy.month:
                                      day = Math.floor(value / SECONDS_PER_DAY)
                                      seconds = value % SECONDS_PER_DAY
                                      break
                                    case DataLimitResetStrategy.year:
                                      day = Math.floor(value / SECONDS_PER_DAY)
                                      seconds = value % SECONDS_PER_DAY
                                      break
                                    default:
                                      seconds = value
                                  }

                                  const hours = Math.floor(seconds / 3600)
                                  const minutes = Math.floor((seconds % 3600) / 60)
                                  const date = new Date()
                                  date.setHours(hours, minutes, 0, 0)

                                  return { day, time: date }
                                }

                                const encodeResetTime = (day: number | undefined, time: Date | null, strategy: string | null | undefined): number | null => {
                                  if (!time || !strategy || strategy === DataLimitResetStrategy.no_reset) return -1

                                  const SECONDS_PER_DAY = 86400
                                  const hours = time.getHours()
                                  const minutes = time.getMinutes()
                                  const seconds = hours * 3600 + minutes * 60

                                  switch (strategy) {
                                    case DataLimitResetStrategy.day:
                                      return seconds
                                    case DataLimitResetStrategy.week:
                                      return day !== undefined ? day * SECONDS_PER_DAY + seconds : seconds
                                    case DataLimitResetStrategy.month:
                                      return day !== undefined ? day * SECONDS_PER_DAY + seconds : seconds
                                    case DataLimitResetStrategy.year:
                                      return day !== undefined ? day * SECONDS_PER_DAY + seconds : seconds
                                    default:
                                      return seconds
                                  }
                                }

                                const decoded = decodeResetTime(field.value, resetStrategy)
                                const [useIntervalBased, setUseIntervalBased] = useState(field.value === -1 || field.value === null || field.value === undefined)
                                const [selectedDay, setSelectedDay] = useState<number | undefined>(decoded.day)
                                const [selectedTime, setSelectedTime] = useState<Date | null>(decoded.time)
                                const prevFieldValueRef = React.useRef<number | null | undefined>(field.value)
                                const isUpdatingFromFieldRef = React.useRef(false)
                                const prevStateRef = React.useRef<{ useIntervalBased: boolean; selectedDay?: number; selectedTime?: number; resetStrategy?: string | null }>({
                                  useIntervalBased,
                                  selectedDay,
                                  selectedTime: selectedTime?.getTime(),
                                  resetStrategy: resetStrategy ?? undefined,
                                })

                                useEffect(() => {
                                  if (isUpdatingFromFieldRef.current) {
                                    isUpdatingFromFieldRef.current = false
                                    prevFieldValueRef.current = field.value
                                    return
                                  }

                                  if (prevFieldValueRef.current === field.value && prevStateRef.current.resetStrategy === resetStrategy) {
                                    return
                                  }

                                  prevFieldValueRef.current = field.value
                                  const newDecoded = decodeResetTime(field.value, resetStrategy)
                                  const newUseIntervalBased = field.value === -1 || field.value === null || field.value === undefined

                                  setUseIntervalBased(newUseIntervalBased)
                                  setSelectedDay(newDecoded.day)
                                  setSelectedTime(newDecoded.time)
                                  prevStateRef.current = {
                                    useIntervalBased: newUseIntervalBased,
                                    selectedDay: newDecoded.day,
                                    selectedTime: newDecoded.time?.getTime(),
                                    resetStrategy: resetStrategy ?? undefined,
                                  }
                                }, [field.value, resetStrategy])

                                useEffect(() => {
                                  if (!resetStrategy || resetStrategy === DataLimitResetStrategy.no_reset) {
                                    return
                                  }

                                  const stateChanged =
                                    prevStateRef.current.useIntervalBased !== useIntervalBased ||
                                    prevStateRef.current.selectedDay !== selectedDay ||
                                    prevStateRef.current.selectedTime !== selectedTime?.getTime() ||
                                    prevStateRef.current.resetStrategy !== resetStrategy

                                  if (!stateChanged) {
                                    return
                                  }

                                  prevStateRef.current = { useIntervalBased, selectedDay, selectedTime: selectedTime?.getTime(), resetStrategy }

                                  let newValue: number | null

                                  if (useIntervalBased) {
                                    newValue = -1
                                  } else {
                                    newValue = encodeResetTime(selectedDay, selectedTime, resetStrategy)
                                  }

                                  if (newValue !== null && newValue !== field.value) {
                                    isUpdatingFromFieldRef.current = true
                                    field.onChange(newValue)
                                  }
                                }, [useIntervalBased, selectedDay, selectedTime, resetStrategy, field.value])

                                const getDayOptions = () => {
                                  switch (resetStrategy) {
                                    case DataLimitResetStrategy.week:
                                      return [
                                        { value: 0, label: t('nodeModal.monday', { defaultValue: 'Monday' }) },
                                        { value: 1, label: t('nodeModal.tuesday', { defaultValue: 'Tuesday' }) },
                                        { value: 2, label: t('nodeModal.wednesday', { defaultValue: 'Wednesday' }) },
                                        { value: 3, label: t('nodeModal.thursday', { defaultValue: 'Thursday' }) },
                                        { value: 4, label: t('nodeModal.friday', { defaultValue: 'Friday' }) },
                                        { value: 5, label: t('nodeModal.saturday', { defaultValue: 'Saturday' }) },
                                        { value: 6, label: t('nodeModal.sunday', { defaultValue: 'Sunday' }) },
                                      ]
                                    case DataLimitResetStrategy.month:
                                      return Array.from({ length: 28 }, (_, i) => ({
                                        value: i + 1,
                                        label: String(i + 1),
                                      }))
                                    case DataLimitResetStrategy.year:
                                      return Array.from({ length: 365 }, (_, i) => ({
                                        value: i + 1,
                                        label: `${i + 1}`,
                                      }))
                                    default:
                                      return []
                                  }
                                }

                                const dayOptions = getDayOptions()
                                const dataLimit = form.watch('data_limit')

                                if (!dataLimit || dataLimit === null || dataLimit === undefined || Number(dataLimit) <= 0 || !resetStrategy || resetStrategy === DataLimitResetStrategy.no_reset) {
                                  return <></>
                                }

                                return (
                                  <FormItem>
                                    <div className="space-y-3">
                                      <div className="flex items-center justify-between">
                                        <FormLabel>{t('nodeModal.resetTime')}</FormLabel>
                                        <div className="flex items-center gap-2">
                                          <span className="text-muted-foreground text-xs">
                                            {useIntervalBased ? t('nodeModal.intervalBased', { defaultValue: 'Interval-based' }) : t('nodeModal.absoluteTime', { defaultValue: 'Absolute time' })}
                                          </span>
                                          <Switch
                                            checked={!useIntervalBased}
                                            onCheckedChange={checked => {
                                              const newUseIntervalBased = !checked
                                              setUseIntervalBased(newUseIntervalBased)

                                              if (newUseIntervalBased) {
                                                isUpdatingFromFieldRef.current = true
                                                field.onChange(-1)
                                              } else {
                                                const defaultDay =
                                                  resetStrategy === DataLimitResetStrategy.week
                                                    ? 0
                                                    : resetStrategy === DataLimitResetStrategy.month
                                                      ? 1
                                                      : resetStrategy === DataLimitResetStrategy.year
                                                        ? 1
                                                        : undefined
                                                const defaultTime = new Date()
                                                defaultTime.setHours(0, 0, 0, 0)
                                                setSelectedDay(defaultDay)
                                                setSelectedTime(defaultTime)
                                              }
                                            }}
                                          />
                                        </div>
                                      </div>

                                      {!useIntervalBased && (
                                        <div className="space-y-3">
                                          {dayOptions.length > 0 && (
                                            <Select
                                              value={selectedDay?.toString() || ''}
                                              onValueChange={value => {
                                                setSelectedDay(parseInt(value))
                                              }}
                                            >
                                              <SelectTrigger>
                                                <SelectValue
                                                  placeholder={
                                                    resetStrategy === DataLimitResetStrategy.week
                                                      ? t('nodeModal.selectDayOfWeek', { defaultValue: 'Select day of week' })
                                                      : resetStrategy === DataLimitResetStrategy.month
                                                        ? t('nodeModal.selectDayOfMonth', { defaultValue: 'Select day of month' })
                                                        : t('nodeModal.selectDayOfYear', { defaultValue: 'Select day of year' })
                                                  }
                                                />
                                              </SelectTrigger>
                                              <SelectContent>
                                                {dayOptions.map(option => (
                                                  <SelectItem key={option.value} value={option.value.toString()}>
                                                    {option.label}
                                                  </SelectItem>
                                                ))}
                                              </SelectContent>
                                            </Select>
                                          )}

                                          <Input
                                            type="time"
                                            value={selectedTime ? `${String(selectedTime.getHours()).padStart(2, '0')}:${String(selectedTime.getMinutes()).padStart(2, '0')}` : ''}
                                            onChange={e => {
                                              const [hours, minutes] = e.target.value.split(':')
                                              if (hours && minutes) {
                                                const newTime = new Date()
                                                newTime.setHours(parseInt(hours), parseInt(minutes), 0, 0)
                                                setSelectedTime(newTime)
                                              } else {
                                                setSelectedTime(null)
                                              }
                                            }}
                                            placeholder={t('nodeModal.resetTimePlaceholder', { defaultValue: 'Select time' })}
                                            dir="ltr"
                                          />
                                        </div>
                                      )}

                                      {useIntervalBased && (
                                        <p className="text-muted-foreground text-xs">
                                          {t('nodeModal.intervalBasedDescription', {
                                            defaultValue: 'Reset will occur every period from the last reset time',
                                          })}
                                        </p>
                                      )}
                                    </div>
                                    <FormMessage />
                                  </FormItem>
                                )
                              }}
                            />
                            <div className="flex flex-col gap-2 sm:flex-row">
                              <FormField
                                control={form.control}
                                name="default_timeout"
                                render={({ field }) => (
                                  <FormItem className="flex-1">
                                    <FormLabel>{t('nodeModal.defaultTimeout')}</FormLabel>
                                    <FormControl>
                                      <Input
                                        isError={!!form.formState.errors.default_timeout}
                                        type="number"
                                        step="1"
                                        placeholder={t('nodeModal.defaultTimeoutPlaceholder')}
                                        {...field}
                                        onChange={e => field.onChange(parseInt(e.target.value))}
                                      />
                                    </FormControl>
                                    <FormMessage />
                                  </FormItem>
                                )}
                              />
                              <FormField
                                control={form.control}
                                name="internal_timeout"
                                render={({ field }) => (
                                  <FormItem className="flex-1">
                                    <FormLabel>{t('nodeModal.internalTimeout')}</FormLabel>
                                    <FormControl>
                                      <Input
                                        isError={!!form.formState.errors.internal_timeout}
                                        type="number"
                                        step="1"
                                        placeholder={t('nodeModal.internalTimeoutPlaceholder')}
                                        {...field}
                                        onChange={e => field.onChange(parseInt(e.target.value))}
                                      />
                                    </FormControl>
                                    <FormMessage />
                                  </FormItem>
                                )}
                              />
                            </div>
                            <FormField
                              control={form.control}
                              name="proxy_url"
                              render={({ field }) => (
                                <FormItem>
                                  <FormLabel>{t('settings.webhook.general.proxyUrl')}</FormLabel>
                                  <FormControl>
                                    <Input
                                      isError={!!form.formState.errors.proxy_url}
                                      type="url"
                                      placeholder="socks5://127.0.0.1:1080"
                                      {...field}
                                      value={field.value ?? ''}
                                      className="font-mono text-xs sm:text-sm"
                                    />
                                  </FormControl>
                                  <FormMessage />
                                </FormItem>
                              )}
                            />
                          </div>
                        </div>
                      </AccordionContent>
                    </AccordionItem>
                  </Accordion>
                </div>
              </div>
            </div>
            <DialogFooter className="lg:pt-3">
              <Button type="button" variant="outline" onClick={() => changeOpen(false)} disabled={saving || pinning}>
                {t('cancel')}
              </Button>
              <LoaderButton type="submit" disabled={saving || pinning} isLoading={saving} loadingText={editingNode ? t('modifying') : t('creating')}>
                {editingNode ? t('modify') : t('create')}
              </LoaderButton>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  )
}
