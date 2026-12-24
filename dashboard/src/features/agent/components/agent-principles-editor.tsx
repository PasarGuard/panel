import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { AlertTriangle, Eye, FileText, Loader2, RotateCcw, Save } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { Textarea } from '@/components/ui/textarea'
import { Progress } from '@/components/ui/progress'
import { cn } from '@/lib/utils'
import { useResetAgentInstructions, useUpdateAgentInstructions, type AgentInstructions } from '../api'

interface Props {
  instructions?: AgentInstructions
  isLoading: boolean
  canUpdate: boolean
}

export function AgentPrinciplesEditor({ instructions, isLoading, canUpdate }: Props) {
  const { t } = useTranslation()
  const [content, setContent] = useState('')
  const [showDefault, setShowDefault] = useState(false)
  const updateMutation = useUpdateAgentInstructions()
  const resetMutation = useResetAgentInstructions()

  useEffect(() => {
    if (instructions) setContent(instructions.content)
  }, [instructions])

  const dirty = Boolean(instructions) && content !== instructions?.content
  const chars = content.length
  const maxChars = instructions?.max_chars ?? 20_000
  const promptChars = instructions?.prompt_chars ?? 6000
  const overLimit = chars > maxChars
  const overPromptBudget = chars > promptChars

  const usagePercent = useMemo(() => Math.min(100, Math.round((chars / Math.max(1, maxChars)) * 100)), [chars, maxChars])

  if (isLoading || !instructions) {
    return (
      <div className="space-y-3">
        <Skeleton className="h-24 rounded-xl" />
        <Skeleton className="h-96 rounded-xl" />
      </div>
    )
  }

  return (
    <div className="space-y-4 pb-24">
      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <CardTitle className="flex items-center gap-2 text-base">
              <FileText className="text-primary h-4 w-4" />
              {t('agent.principles.title')}
            </CardTitle>
            <div className="flex items-center gap-2">
              <Badge variant={instructions.is_default ? 'green' : 'yellow'}>{instructions.is_default ? t('agent.principles.usingDefault') : t('agent.principles.custom')}</Badge>
              <Badge variant="blank">{t('agent.principles.chars', { chars, max: maxChars })}</Badge>
            </div>
          </div>
          <CardDescription className="text-xs leading-relaxed">{t('agent.principles.description')}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="space-y-1">
            <Progress value={usagePercent} className="h-1.5" indicatorClassName={overLimit ? 'bg-red-500' : overPromptBudget ? 'bg-amber-500' : undefined} />
            <div className="text-muted-foreground flex flex-wrap items-center justify-between gap-2 text-[11px]">
              <span>{t('agent.principles.usageHint', { chars, max: maxChars })}</span>
              <span className={cn(overPromptBudget && 'text-amber-600 dark:text-amber-400')}>{t('agent.principles.promptBudget', { max: promptChars })}</span>
            </div>
          </div>

          {overLimit && (
            <div className="flex items-start gap-2 rounded-lg border border-red-300/60 bg-red-500/5 p-2.5 text-[11px] text-red-600 dark:text-red-400">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>{t('agent.principles.overLimit', { max: maxChars })}</span>
            </div>
          )}

          {!overLimit && overPromptBudget && (
            <div className="flex items-start gap-2 rounded-lg border border-amber-300/60 bg-amber-500/5 p-2.5 text-[11px] text-amber-700 dark:text-amber-400">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>{t('agent.principles.overPromptBudget', { max: promptChars })}</span>
            </div>
          )}

          <Textarea
            value={content}
            onChange={event => setContent(event.target.value)}
            disabled={!canUpdate}
            spellCheck={false}
            className="min-h-[420px] resize-y font-mono text-xs leading-relaxed"
            dir="auto"
            placeholder={t('agent.principles.placeholder')}
          />

          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button type="button" variant="ghost" size="sm" onClick={() => setShowDefault(value => !value)}>
              <Eye className="mr-1 h-3.5 w-3.5" />
              {showDefault ? t('agent.principles.hideDefault') : t('agent.principles.viewDefault')}
            </Button>
            <div className="flex items-center gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={!canUpdate || resetMutation.isPending}
                onClick={() => resetMutation.mutate(undefined, { onSuccess: data => setContent(data.content) })}
              >
                {resetMutation.isPending ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <RotateCcw className="mr-1 h-3.5 w-3.5" />}
                {t('agent.principles.reset')}
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={!canUpdate || !dirty || overLimit || updateMutation.isPending}
                onClick={() => updateMutation.mutate(content, { onSuccess: data => setContent(data.content) })}
              >
                {updateMutation.isPending ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Save className="mr-1 h-3.5 w-3.5" />}
                {t('agent.principles.save')}
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>

      {showDefault && (
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="text-sm">{t('agent.principles.defaultTitle')}</CardTitle>
            <CardDescription className="text-xs">{t('agent.principles.defaultDescription')}</CardDescription>
          </CardHeader>
          <CardContent>
            <pre dir="auto" className="bg-muted/40 max-h-[420px] overflow-auto rounded-lg p-3 font-mono text-[11px] leading-relaxed whitespace-pre-wrap">
              {instructions.default_content}
            </pre>
          </CardContent>
        </Card>
      )}
    </div>
  )
}
