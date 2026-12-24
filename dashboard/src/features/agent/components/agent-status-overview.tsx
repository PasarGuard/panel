import { useTranslation } from 'react-i18next'
import { BookOpen, Bot, Globe2, Sparkles, Workflow } from 'lucide-react'
import { Card, CardContent } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { Skeleton } from '@/components/ui/skeleton'
import { cn } from '@/lib/utils'
import type { AgentStatus } from '../api'

interface TileProps {
  icon: typeof Bot
  label: string
  value: string
  hint?: string
  tone?: 'default' | 'success' | 'warning' | 'danger'
}

function StatTile({ icon: Icon, label, value, hint, tone = 'default' }: TileProps) {
  const toneClass = {
    default: 'text-primary bg-primary/10',
    success: 'text-green-600 bg-green-500/10 dark:text-green-400',
    warning: 'text-amber-600 bg-amber-500/10 dark:text-amber-400',
    danger: 'text-red-600 bg-red-500/10 dark:text-red-400',
  }[tone]

  return (
    <Card className="border-border/60">
      <CardContent className="flex items-start gap-3 p-4">
        <span className={cn('flex h-9 w-9 shrink-0 items-center justify-center rounded-lg', toneClass)}>
          <Icon className="h-[18px] w-[18px]" />
        </span>
        <div className="min-w-0 flex-1">
          <p className="text-muted-foreground truncate text-xs">{label}</p>
          <p className="mt-0.5 truncate text-sm font-semibold">{value}</p>
          {hint && <p className="text-muted-foreground mt-0.5 truncate text-[11px]">{hint}</p>}
        </div>
      </CardContent>
    </Card>
  )
}

export function AgentStatusOverview({ status, isLoading }: { status?: AgentStatus; isLoading?: boolean }) {
  const { t } = useTranslation()

  if (isLoading || !status) {
    return (
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {Array.from({ length: 3 }).map((_, index) => (
          <Skeleton key={index} className="h-[76px] rounded-xl" />
        ))}
      </div>
    )
  }

  const syncHint = status.last_sync_error ? status.last_sync_error : status.last_sync_at ? t('agent.status.lastSyncHint', { at: status.last_sync_at }) : t('agent.status.neverSynced')

  return (
    <div className="space-y-3">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
        <StatTile
          icon={Bot}
          label={t('agent.status.agent')}
          value={status.enabled ? t('agent.status.enabled') : t('agent.status.disabled')}
          hint={`${status.provider} · ${status.model}`}
          tone={status.enabled ? 'success' : 'danger'}
        />
        <StatTile
          icon={BookOpen}
          label={t('agent.status.knowledge')}
          value={t('agent.status.documentsValue', { documents: status.documents, sources: status.sources })}
          hint={syncHint}
          tone={status.last_sync_error || status.stale ? 'warning' : 'default'}
        />
        <StatTile
          icon={Sparkles}
          label={t('agent.status.principles')}
          value={status.instructions_custom ? t('agent.status.principlesCustom') : t('agent.status.principlesDefault')}
          hint={t('agent.status.principlesChars', { chars: status.instructions_chars })}
          tone={status.instructions_custom ? 'warning' : 'success'}
        />
        <StatTile
          icon={Workflow}
          label={t('agent.status.telegram')}
          value={status.telegram_enabled ? t('agent.status.enabled') : t('agent.status.disabled')}
          hint={t('agent.status.smartHint', { state: status.smart_connection_enabled ? t('agent.status.smartOn') : t('agent.status.smartOff') })}
          tone={status.telegram_enabled ? 'success' : 'default'}
        />
        <StatTile
          icon={Workflow}
          label={t('agent.status.sharedPool')}
          value={t('agent.status.sharedPoolValue', { healthy: status.shared_sub_healthy, total: status.shared_sub_configs })}
          tone={status.shared_sub_configs > 0 && status.shared_sub_healthy === 0 ? 'warning' : 'default'}
        />
        <StatTile icon={Globe2} label={t('agent.status.landingSlug')} value={`/${status.landing_slug}`} hint={t('agent.status.landingHint')} />
      </div>
      {(status.stale || status.last_sync_error) && (
        <div className="flex flex-wrap items-center gap-2">
          {status.stale && <Badge variant="yellow">{t('agent.status.stale')}</Badge>}
          {status.last_sync_error && <Badge variant="red">{status.last_sync_error}</Badge>}
        </div>
      )}
    </div>
  )
}
