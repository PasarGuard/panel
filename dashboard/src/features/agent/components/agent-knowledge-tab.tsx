import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { BookOpen, FileText, Loader2, Plus, RefreshCw, Search, Trash2 } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import {
  useCreateKnowledgeSource,
  useDeleteKnowledgeSource,
  useKnowledgeDocuments,
  useKnowledgeSearch,
  useKnowledgeSources,
  useModifyKnowledgeSource,
  useSyncKnowledge,
  type KnowledgeSource,
} from '../api'

function SourceRow({ source, canUpdate }: { source: KnowledgeSource; canUpdate: boolean }) {
  const { t } = useTranslation()
  const modifyMutation = useModifyKnowledgeSource()
  const deleteMutation = useDeleteKnowledgeSource()
  const [confirmDelete, setConfirmDelete] = useState(false)

  const failing = source.last_sync_status === 'error' || Boolean(source.last_sync_error)

  return (
    <div className="border-border/60 flex flex-col gap-2 rounded-lg border p-3 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="truncate text-sm font-medium">{source.name}</span>
          <Badge variant={source.builtin ? 'blue' : 'blank'}>{source.kind}</Badge>
          <Badge variant="blank" dir="ltr">
            {source.language}
          </Badge>
          {failing && <Badge variant="red">{t('agent.knowledge.failed')}</Badge>}
        </div>
        {source.url && (
          <p className="text-muted-foreground mt-0.5 truncate font-mono text-[11px]" dir="ltr">
            {source.url}
          </p>
        )}
        <p className="text-muted-foreground mt-0.5 text-[11px]">
          {t('agent.knowledge.sourceMeta', { documents: source.documents, priority: source.priority })}
          {source.last_sync_at ? ` · ${t('agent.knowledge.lastSync', { at: source.last_sync_at })}` : ''}
        </p>
        {source.last_sync_error && <p className="mt-1 line-clamp-2 text-[11px] text-red-600 dark:text-red-400">{source.last_sync_error}</p>}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <Switch checked={source.enabled} disabled={!canUpdate || modifyMutation.isPending} onCheckedChange={value => modifyMutation.mutate({ id: source.id, payload: { enabled: value } })} />
        {!source.builtin && canUpdate && (
          <>
            <Button type="button" size="icon" variant="ghost" className="text-destructive" onClick={() => setConfirmDelete(true)} disabled={deleteMutation.isPending}>
              <Trash2 className="h-4 w-4" />
            </Button>
            <AlertDialog open={confirmDelete} onOpenChange={setConfirmDelete}>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>{t('agent.knowledge.deleteTitle')}</AlertDialogTitle>
                  <AlertDialogDescription>{t('agent.knowledge.deleteDescription', { name: source.name })}</AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>{t('agent.knowledge.cancel')}</AlertDialogCancel>
                  <AlertDialogAction variant="destructive" onClick={() => deleteMutation.mutate(source.id, { onSuccess: () => setConfirmDelete(false) })}>
                    {t('agent.knowledge.delete')}
                  </AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
          </>
        )}
      </div>
    </div>
  )
}

function AddSourceDialog({ open, onOpenChange, canUpdate }: { open: boolean; onOpenChange: (value: boolean) => void; canUpdate: boolean }) {
  const { t } = useTranslation()
  const createMutation = useCreateKnowledgeSource()
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [language, setLanguage] = useState('fa')
  const [priority, setPriority] = useState(100)
  const [enabled, setEnabled] = useState(true)

  const reset = () => {
    setName('')
    setUrl('')
    setLanguage('fa')
    setPriority(100)
    setEnabled(true)
  }

  const submit = () => {
    createMutation.mutate(
      { name: name.trim(), kind: 'remote_url', url: url.trim(), language, enabled, priority },
      {
        onSuccess: () => {
          reset()
          onOpenChange(false)
        },
      },
    )
  }

  const valid = name.trim().length > 0 && /^https?:\/\//i.test(url.trim())

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{t('agent.knowledge.addTitle')}</DialogTitle>
          <DialogDescription>{t('agent.knowledge.addDescription')}</DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label className="text-xs">{t('agent.knowledge.name')}</Label>
            <Input value={name} onChange={event => setName(event.target.value)} placeholder={t('agent.knowledge.namePlaceholder')} maxLength={128} disabled={!canUpdate} />
          </div>
          <div className="space-y-1.5">
            <Label className="text-xs">{t('agent.knowledge.url')}</Label>
            <Input value={url} onChange={event => setUrl(event.target.value)} placeholder="https://example.com/guide.md" dir="ltr" maxLength={1024} disabled={!canUpdate} />
            <p className="text-muted-foreground text-[11px]">{t('agent.knowledge.urlHint')}</p>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label className="text-xs">{t('agent.knowledge.language')}</Label>
              <Select value={language} onValueChange={setLanguage} disabled={!canUpdate}>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="fa">فارسی</SelectItem>
                  <SelectItem value="en">English</SelectItem>
                  <SelectItem value="ru">Русский</SelectItem>
                  <SelectItem value="zh">中文</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs">{t('agent.knowledge.priority')}</Label>
              <Input type="number" min={0} max={10000} value={priority} onChange={event => setPriority(Number(event.target.value))} dir="ltr" disabled={!canUpdate} />
              <p className="text-muted-foreground text-[11px]">{t('agent.knowledge.priorityHint')}</p>
            </div>
          </div>
          <div className="border-border/50 flex items-center justify-between rounded-lg border p-3">
            <span className="text-sm">{t('agent.knowledge.enabled')}</span>
            <Switch checked={enabled} onCheckedChange={setEnabled} disabled={!canUpdate} />
          </div>
        </div>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
            {t('agent.knowledge.cancel')}
          </Button>
          <Button type="button" onClick={submit} disabled={!valid || !canUpdate || createMutation.isPending}>
            {createMutation.isPending ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Plus className="mr-1 h-4 w-4" />}
            {t('agent.knowledge.add')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

export function AgentKnowledgeTab({ canUpdate }: { canUpdate: boolean }) {
  const { t } = useTranslation()
  const sourcesQuery = useKnowledgeSources()
  const documentsQuery = useKnowledgeDocuments()
  const syncMutation = useSyncKnowledge()
  const [addOpen, setAddOpen] = useState(false)
  const [searchInput, setSearchInput] = useState('')
  const [submittedQuery, setSubmittedQuery] = useState('')
  const searchQuery = useKnowledgeSearch(submittedQuery)

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <CardTitle className="flex items-center gap-2 text-base">
                <BookOpen className="text-primary h-4 w-4" />
                {t('agent.knowledge.sourcesTitle')}
              </CardTitle>
              <CardDescription className="text-xs">{t('agent.knowledge.sourcesDescription')}</CardDescription>
            </div>
            <div className="flex items-center gap-2">
              <Button type="button" variant="outline" size="sm" onClick={() => syncMutation.mutate()} disabled={!canUpdate || syncMutation.isPending}>
                {syncMutation.isPending ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="mr-1 h-3.5 w-3.5" />}
                {t('agent.knowledge.sync')}
              </Button>
              <Button type="button" size="sm" onClick={() => setAddOpen(true)} disabled={!canUpdate}>
                <Plus className="mr-1 h-3.5 w-3.5" />
                {t('agent.knowledge.add')}
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-2">
          {sourcesQuery.isLoading && Array.from({ length: 3 }).map((_, index) => <Skeleton key={index} className="h-16 rounded-lg" />)}
          {sourcesQuery.data?.length === 0 && <p className="text-muted-foreground text-xs">{t('agent.knowledge.noSources')}</p>}
          {sourcesQuery.data?.map(source => (
            <SourceRow key={source.id} source={source} canUpdate={canUpdate} />
          ))}
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 text-base">
              <Search className="text-primary h-4 w-4" />
              {t('agent.knowledge.searchTitle')}
            </CardTitle>
            <CardDescription className="text-xs">{t('agent.knowledge.searchDescription')}</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <form
              className="flex gap-2"
              onSubmit={event => {
                event.preventDefault()
                setSubmittedQuery(searchInput.trim())
              }}
            >
              <Input value={searchInput} onChange={event => setSearchInput(event.target.value)} placeholder={t('agent.knowledge.searchPlaceholder')} />
              <Button type="submit" size="sm" disabled={searchInput.trim().length < 2 || searchQuery.isFetching}>
                {searchQuery.isFetching ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Search className="h-3.5 w-3.5" />}
              </Button>
            </form>

            {submittedQuery.length >= 2 && searchQuery.data && (
              <div className="space-y-2">
                <p className="text-muted-foreground text-[11px]">{t('agent.knowledge.searchMeta', { hits: searchQuery.data.hits.length, ms: Math.round(searchQuery.data.took_ms) })}</p>
                {searchQuery.data.hits.length === 0 && <p className="text-muted-foreground text-xs">{t('agent.knowledge.noHits')}</p>}
                {searchQuery.data.hits.map(hit => (
                  <div key={`${hit.doc_key}-${hit.score}`} className="border-border/60 rounded-lg border p-2.5">
                    <div className="flex items-start justify-between gap-2">
                      <span className="truncate text-xs font-medium">{hit.title}</span>
                      <Badge variant="green" dir="ltr">
                        {hit.score.toFixed(2)}
                      </Badge>
                    </div>
                    <p className="text-muted-foreground mt-1 line-clamp-3 text-[11px] leading-relaxed">{hit.snippet}</p>
                    <p className="text-muted-foreground mt-1 font-mono text-[10px]" dir="ltr">
                      {hit.source} · {hit.doc_key}
                    </p>
                  </div>
                ))}
              </div>
            )}

            {searchQuery.isError && <p className="text-[11px] text-red-600 dark:text-red-400">{t('agent.knowledge.searchFailed')}</p>}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="flex items-center gap-2 text-base">
              <FileText className="text-primary h-4 w-4" />
              {t('agent.knowledge.documentsTitle')}
            </CardTitle>
            <CardDescription className="text-xs">{t('agent.knowledge.documentsDescription')}</CardDescription>
          </CardHeader>
          <CardContent className="space-y-1.5">
            {documentsQuery.isLoading && Array.from({ length: 5 }).map((_, index) => <Skeleton key={index} className="h-8 rounded-md" />)}
            {documentsQuery.data?.length === 0 && <p className="text-muted-foreground text-xs">{t('agent.knowledge.noDocuments')}</p>}
            {documentsQuery.data?.slice(0, 25).map(document => (
              <div key={document.id} className="border-border/40 flex items-center justify-between gap-2 rounded-md border px-2.5 py-1.5">
                <div className="min-w-0">
                  <p className="truncate text-xs">{document.title}</p>
                  <p className="text-muted-foreground truncate font-mono text-[10px]" dir="ltr">
                    {document.kind} · {document.language} · {document.tokens} tok
                  </p>
                </div>
                <span className="text-muted-foreground shrink-0 text-[10px]" dir="ltr">
                  #{document.id}
                </span>
              </div>
            ))}
            {documentsQuery.data && documentsQuery.data.length > 25 && (
              <p className="text-muted-foreground pt-1 text-[11px]">{t('agent.knowledge.moreDocuments', { n: documentsQuery.data.length - 25 })}</p>
            )}
          </CardContent>
        </Card>
      </div>

      <AddSourceDialog open={addOpen} onOpenChange={setAddOpen} canUpdate={canUpdate} />
    </div>
  )
}
