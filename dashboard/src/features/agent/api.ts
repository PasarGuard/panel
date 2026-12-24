import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import i18n from '@/locales/i18n'
import { orvalFetcher } from '@/service/http'
import { getErrorMessage } from '@/utils/error-utils'

export type AgentProvider = 'offline' | 'openai'

export interface AgentRemoteSource {
  name: string
  url: string
  language: string
  enabled: boolean
}

export interface AgentKnowledgeSettings {
  include_curated: boolean
  include_builtin_docs: boolean
  include_openapi: boolean
  include_panel_snapshot: boolean
  auto_sync_minutes: number
  remote_sources: AgentRemoteSource[]
  max_documents: number
  chunk_chars: number
  top_k: number
  max_source_bytes: number
}

export interface AgentLimitSettings {
  max_message_chars: number
  max_tool_calls: number
  messages_per_hour: number
  conversations_per_day: number
}

export interface SmartConnectionSettings {
  enabled: boolean
  require_token: boolean
  min_score: number
  uniqueness_salt: string
  recipe_ttl_hours: number
  max_tests_per_day: number
  apply_to_subscription: boolean
}

export interface AgentLandingSettings {
  enabled: boolean
  slug: string
  title: string
  subtitle: string
  support_url: string
  theme_color: string
  show_plans: boolean
  show_wallet: boolean
  show_shared_subs: boolean
  show_smart_test: boolean
}

export interface AgentSettings {
  enable: boolean
  provider: AgentProvider
  base_url: string
  api_key: string | null
  model: string
  temperature: number
  max_tokens: number
  timeout_seconds: number
  language: string
  telegram_enable: boolean
  telegram_allow_clients: boolean
  require_confirmation_for_writes: boolean
  allow_tools: string[]
  system_prompt_extra: string
  instructions: string
  knowledge: AgentKnowledgeSettings
  limits: AgentLimitSettings
  smart_connection: SmartConnectionSettings
  landing: AgentLandingSettings
}

/** Every field is optional: the API merges a partial payload onto the stored settings. */
export type AgentSettingsUpdate = Partial<AgentSettings>

export interface AgentStatus {
  enabled: boolean
  provider: string
  model: string
  documents: number
  sources: number
  last_sync_at: string | null
  last_sync_error: string | null
  stale: boolean
  telegram_enabled: boolean
  smart_connection_enabled: boolean
  shared_sub_configs: number
  shared_sub_healthy: number
  landing_slug: string
  instructions_custom: boolean
  instructions_chars: number
}

export interface AgentInstructions {
  content: string
  is_default: boolean
  default_content: string
  max_chars: number
  prompt_chars: number
}

export interface AgentTool {
  name: string
  description: string
  write: boolean
  min_tier: string
}

const AGENT_BASE = '/api/agent'

const getJson = <T>(url: string) => orvalFetcher<T>(url, { method: 'GET' })

const sendJson = <T>(url: string, method: 'PUT' | 'POST' | 'PATCH' | 'DELETE', body?: unknown) =>
  orvalFetcher<T>(url, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })

export const agentKeys = {
  status: ['agent', 'status'] as const,
  settings: ['agent', 'settings'] as const,
  instructions: ['agent', 'instructions'] as const,
  tools: ['agent', 'tools'] as const,
}

export const getAgentStatus = () => getJson<AgentStatus>(`${AGENT_BASE}/status`)
export const getAgentSettings = () => getJson<AgentSettings>(`${AGENT_BASE}/settings`)
export const getAgentInstructions = () => getJson<AgentInstructions>(`${AGENT_BASE}/instructions`)
export const getAgentTools = () => getJson<AgentTool[]>(`${AGENT_BASE}/tools`)

export const updateAgentSettings = (payload: AgentSettingsUpdate) => sendJson<AgentSettings>(`${AGENT_BASE}/settings`, 'PUT', payload)

export const updateAgentInstructions = (content: string) => sendJson<AgentInstructions>(`${AGENT_BASE}/instructions`, 'PUT', { content })

export const resetAgentInstructions = () => sendJson<AgentInstructions>(`${AGENT_BASE}/instructions/reset`, 'POST')

export const useAgentStatus = (enabled = true) =>
  useQuery({
    queryKey: agentKeys.status,
    queryFn: getAgentStatus,
    enabled,
    staleTime: 30_000,
  })

export const useAgentSettings = (enabled = true) =>
  useQuery({
    queryKey: agentKeys.settings,
    queryFn: getAgentSettings,
    enabled,
  })

export const useAgentInstructions = (enabled = true) =>
  useQuery({
    queryKey: agentKeys.instructions,
    queryFn: getAgentInstructions,
    enabled,
  })

export const useAgentTools = (enabled = true) =>
  useQuery({
    queryKey: agentKeys.tools,
    queryFn: getAgentTools,
    enabled,
    staleTime: 60_000,
  })

export const useUpdateAgentSettings = () => {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: updateAgentSettings,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: agentKeys.settings })
      queryClient.invalidateQueries({ queryKey: agentKeys.status })
      toast.success(i18n.t('agent.toast.settingsSaved'))
    },
    onError: error => toast.error(getErrorMessage(error)),
  })
}

export const useUpdateAgentInstructions = () => {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: updateAgentInstructions,
    onSuccess: data => {
      queryClient.setQueryData(agentKeys.instructions, data)
      queryClient.invalidateQueries({ queryKey: agentKeys.status })
      toast.success(i18n.t('agent.toast.instructionsSaved'))
    },
    onError: error => toast.error(getErrorMessage(error)),
  })
}

export const useResetAgentInstructions = () => {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: resetAgentInstructions,
    onSuccess: data => {
      queryClient.setQueryData(agentKeys.instructions, data)
      queryClient.invalidateQueries({ queryKey: agentKeys.status })
      toast.success(i18n.t('agent.toast.instructionsReset'))
    },
    onError: error => toast.error(getErrorMessage(error)),
  })
}

/**
 * Turn the edited draft into a minimal partial payload: only the fields that really changed are
 * sent, so the API never overwrites a secret the dashboard cannot read back (the provider key is
 * masked as `***`) and two admins cannot clobber each other's untouched sections.
 */
export function buildSettingsPatch(draft: AgentSettings, original: AgentSettings): AgentSettingsUpdate {
  const patch: Record<string, unknown> = {}
  const keys = Object.keys(draft) as (keyof AgentSettings)[]

  for (const key of keys) {
    if (key === 'api_key') continue
    if (JSON.stringify(draft[key]) !== JSON.stringify(original[key])) {
      patch[key] = draft[key]
    }
  }

  return patch as AgentSettingsUpdate
}

/** `***` means "keep the stored key": an empty field keeps it as well, only a real value replaces it. */
export function apiKeyForPatch(editedKey: string, originalKey: string | null): string | undefined | null {
  const value = editedKey.trim()
  if (value === '' || value === '***') return undefined
  if (originalKey && value === originalKey) return undefined
  return value
}

// ---------------------------------------------------------------------------
// Knowledge base
// ---------------------------------------------------------------------------

export type KnowledgeSourceKind = 'curated' | 'builtin_docs' | 'openapi' | 'panel_snapshot' | 'remote_url'

export interface KnowledgeSource {
  id: number
  name: string
  kind: string
  url: string | null
  language: string
  enabled: boolean
  priority: number
  builtin: boolean
  last_sync_at: string | null
  last_sync_status: string | null
  last_sync_error: string | null
  last_sync_documents: number
  documents: number
}

export interface KnowledgeSourceCreate {
  name: string
  kind: KnowledgeSourceKind
  url?: string | null
  language: string
  enabled: boolean
  priority: number
}

export interface KnowledgeSourceModify {
  name?: string
  url?: string | null
  language?: string
  enabled?: boolean
  priority?: number
}

export interface KnowledgeDocument {
  id: number
  source_id: number
  doc_key: string
  title: string
  kind: string
  language: string
  tokens: number
  updated_at: string
}

export interface KnowledgeHit {
  doc_key: string
  title: string
  source: string
  score: number
  snippet: string
}

export interface KnowledgeSearchResult {
  query: string
  hits: KnowledgeHit[]
  took_ms: number
}

export interface KnowledgeSyncItem {
  source: string
  status: string
  documents: number
  removed: number
  error: string | null
}

export interface KnowledgeSyncResult {
  triggered_by: string
  documents: number
  sources: KnowledgeSyncItem[]
}

export const knowledgeKeys = {
  sources: ['agent', 'knowledge', 'sources'] as const,
  documents: ['agent', 'knowledge', 'documents'] as const,
  search: (query: string) => ['agent', 'knowledge', 'search', query] as const,
}

export const getKnowledgeSources = () => getJson<KnowledgeSource[]>(`${AGENT_BASE}/knowledge/sources`)
export const createKnowledgeSource = (payload: KnowledgeSourceCreate) => sendJson<KnowledgeSource>(`${AGENT_BASE}/knowledge/sources`, 'POST', payload)
export const modifyKnowledgeSource = (id: number, payload: KnowledgeSourceModify) => sendJson<KnowledgeSource>(`${AGENT_BASE}/knowledge/sources/${id}`, 'PATCH', payload)
export const deleteKnowledgeSource = (id: number) => orvalFetcher<void>(`${AGENT_BASE}/knowledge/sources/${id}`, { method: 'DELETE' })
export const syncKnowledge = () => sendJson<KnowledgeSyncResult>(`${AGENT_BASE}/knowledge/sync`, 'POST')
export const searchKnowledge = (query: string) => getJson<KnowledgeSearchResult>(`${AGENT_BASE}/knowledge/search?q=${encodeURIComponent(query)}`)
export const getKnowledgeDocuments = (limit = 50, offset = 0) => getJson<KnowledgeDocument[]>(`${AGENT_BASE}/knowledge/documents?limit=${limit}&offset=${offset}`)

export const useKnowledgeSources = (enabled = true) =>
  useQuery({
    queryKey: knowledgeKeys.sources,
    queryFn: getKnowledgeSources,
    enabled,
  })

export const useKnowledgeDocuments = (enabled = true) =>
  useQuery({
    queryKey: knowledgeKeys.documents,
    queryFn: () => getKnowledgeDocuments(),
    enabled,
  })

export const useKnowledgeSearch = (query: string) =>
  useQuery({
    queryKey: knowledgeKeys.search(query),
    queryFn: () => searchKnowledge(query),
    enabled: query.trim().length >= 2,
    retry: false,
    staleTime: 60_000,
  })

const invalidateKnowledge = (queryClient: ReturnType<typeof useQueryClient>) => {
  queryClient.invalidateQueries({ queryKey: knowledgeKeys.sources })
  queryClient.invalidateQueries({ queryKey: knowledgeKeys.documents })
  queryClient.invalidateQueries({ queryKey: agentKeys.status })
}

export const useCreateKnowledgeSource = () => {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: createKnowledgeSource,
    onSuccess: () => {
      invalidateKnowledge(queryClient)
      toast.success(i18n.t('agent.toast.sourceCreated'))
    },
    onError: error => toast.error(getErrorMessage(error)),
  })
}

export const useModifyKnowledgeSource = () => {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ id, payload }: { id: number; payload: KnowledgeSourceModify }) => modifyKnowledgeSource(id, payload),
    onSuccess: () => {
      invalidateKnowledge(queryClient)
      toast.success(i18n.t('agent.toast.sourceUpdated'))
    },
    onError: error => toast.error(getErrorMessage(error)),
  })
}

export const useDeleteKnowledgeSource = () => {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: deleteKnowledgeSource,
    onSuccess: () => {
      invalidateKnowledge(queryClient)
      toast.success(i18n.t('agent.toast.sourceDeleted'))
    },
    onError: error => toast.error(getErrorMessage(error)),
  })
}

export const useSyncKnowledge = () => {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: syncKnowledge,
    onSuccess: result => {
      invalidateKnowledge(queryClient)
      queryClient.invalidateQueries({ queryKey: agentKeys.instructions })
      toast.success(i18n.t('agent.toast.synced', { documents: result.documents, sources: result.sources.length }))
    },
    onError: error => toast.error(getErrorMessage(error)),
  })
}

// ---------------------------------------------------------------------------
// Chat
// ---------------------------------------------------------------------------

export interface PendingAction {
  id: number
  tool: string
  summary: string
  arguments: Record<string, unknown>
}

export interface AgentAction {
  id: number
  tool: string
  status: string
  summary: string
  arguments: Record<string, unknown>
  error: string | null
  created_at: string
  executed_at: string | null
}

export interface AgentChatResponse {
  session_key: string
  reply: string
  intent: string
  provider: string
  citations: KnowledgeHit[]
  pending_action: PendingAction | null
  executed: AgentAction[]
  suggestions: string[]
}

export interface AgentChatPayload {
  text: string
  session_key?: string | null
  locale?: string
  confirm_action_id?: number | null
}

export const sendAgentMessage = (payload: AgentChatPayload) => sendJson<AgentChatResponse>(`${AGENT_BASE}/chat`, 'POST', payload)

export const useAgentChat = () =>
  useMutation({
    mutationFn: sendAgentMessage,
    onError: error => toast.error(getErrorMessage(error)),
  })
