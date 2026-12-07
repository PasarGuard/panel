import { Card, CardContent } from '@/components/ui/card'
import { CircularProgress } from '@/components/ui/circular-progress'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import type { NodeRealtimeStats, SystemResourceStats, SystemUsersStats } from '@/service/api'
import { formatBytes } from '@/utils/formatByte'
import { formatDuration } from '@/utils/formatDuration'
import { Clock3, Cpu, Database, Download, HardDrive, MemoryStick, Upload, type LucideIcon } from 'lucide-react'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

type MetricCardProps = {
  icon: LucideIcon
  label: string
  overviewDelay?: number
  percentage?: number
  wide?: boolean
  children: ReactNode
}

function MetricCard({ icon: Icon, label, overviewDelay, percentage, wide, children }: MetricCardProps) {
  const dir = useDirDetection()
  const isOverview = overviewDelay !== undefined

  return (
    <div
      className={cn('h-full w-full', isOverview && 'animate-fade-in', wide && 'sm:col-span-2')}
      style={isOverview ? { animationDuration: '600ms', animationDelay: `${overviewDelay}ms` } : undefined}
    >
      <Card
        dir={dir}
        className={cn('group relative h-full w-full overflow-hidden', isOverview ? 'rounded-lg border transition-all duration-300 hover:shadow-lg' : 'hover:bg-accent/40 transition-colors')}
      >
        {isOverview && <div className="from-primary/10 dark:from-primary/5 absolute inset-0 bg-gradient-to-r to-transparent opacity-0 transition-opacity duration-500 group-hover:opacity-100" />}
        <CardContent className={cn('flex h-full flex-col justify-between p-4 sm:p-5 lg:p-6', isOverview && 'relative z-10')}>
          <div className="mb-2 flex items-start justify-between sm:mb-3">
            <div className="flex items-center gap-2 sm:gap-3">
              <div className="bg-primary/10 rounded-lg p-1.5 sm:p-2">
                <Icon className="text-primary h-4 w-4 sm:h-5 sm:w-5" />
              </div>
              <div className="min-w-0 flex-1">
                <p className={cn('text-muted-foreground text-xs font-medium sm:text-sm', isOverview ? 'truncate' : 'leading-tight sm:truncate')}>{label}</p>
              </div>
            </div>
            {percentage !== undefined && <CircularProgress value={percentage} size={38} strokeWidth={4} showValue={false} className="shrink-0 opacity-90" />}
          </div>
          <div className="flex items-end justify-between gap-2">{children}</div>
        </CardContent>
      </Card>
    </div>
  )
}

export function isNodeResourceStats(stats: SystemResourceStats | NodeRealtimeStats | null | undefined): stats is NodeRealtimeStats {
  return !!stats && 'incoming_bandwidth_speed' in stats
}

function clampPercentage(value: number) {
  return Math.min(Math.max(value, 0), 100)
}

function StorageCard({ used, total, ...card }: Omit<MetricCardProps, 'children' | 'percentage'> & { used: number; total: number }) {
  const percentage = total > 0 ? clampPercentage((used / total) * 100) : 0
  return (
    <MetricCard {...card} percentage={percentage}>
      <span dir="ltr" className={cn('truncate text-lg font-bold transition-all duration-300 sm:text-xl lg:text-2xl', card.overviewDelay === undefined && 'leading-tight tabular-nums')}>
        <span className="whitespace-nowrap">
          {formatBytes(used, 1, false, false, 'GB')}/{formatBytes(total, 1, true, false, 'GB')}
        </span>
      </span>
      <span dir="ltr" className="bg-muted/60 text-muted-foreground rounded-md px-1.5 py-1 text-xs font-medium whitespace-nowrap sm:px-2">
        {percentage.toFixed(1)}%
      </span>
    </MetricCard>
  )
}

export function SystemResourceCards({ stats, overview = false }: { stats?: SystemResourceStats | NodeRealtimeStats | null; overview?: boolean }) {
  const { t } = useTranslation()
  const cpu = Math.round(clampPercentage(Number(stats?.cpu_usage) || 0) * 10) / 10
  const cores = Number(stats?.cpu_cores) || 0
  const nodeStats = isNodeResourceStats(stats)

  return (
    <>
      <MetricCard icon={Cpu} label={t('statistics.cpuUsage')} percentage={cpu} overviewDelay={overview ? 50 : undefined}>
        <div className="flex min-w-0 flex-1 items-center gap-1 sm:gap-2">
          <span dir="ltr" className={cn('text-xl font-bold transition-all duration-300 sm:text-2xl lg:text-3xl', overview ? 'truncate' : 'leading-tight tabular-nums')}>
            {cpu}%
          </span>
        </div>
        {cores > 0 && (
          <div className="bg-muted/50 text-muted-foreground flex shrink-0 items-center gap-1 rounded-md px-1.5 py-1 text-xs sm:px-2 sm:text-sm">
            <Cpu className={cn('h-3 w-3', overview && 'text-primary')} />
            <span className={cn('font-medium', overview ? 'whitespace-nowrap' : 'sm:whitespace-nowrap')}>
              {cores} {t('statistics.cores')}
            </span>
          </div>
        )}
      </MetricCard>
      <StorageCard icon={MemoryStick} label={t('statistics.ramUsage')} used={Number(stats?.mem_used) || 0} total={Number(stats?.mem_total) || 0} overviewDelay={overview ? 150 : undefined} />
      {!nodeStats && (
        <StorageCard icon={HardDrive} label={t('statistics.diskUsage')} used={Number(stats?.disk_used) || 0} total={Number(stats?.disk_total) || 0} overviewDelay={overview ? 250 : undefined} />
      )}
    </>
  )
}

export function SystemTrafficCard({
  incoming,
  outgoing,
  overview = false,
}: {
  incoming?: SystemUsersStats['incoming_bandwidth']
  outgoing?: SystemUsersStats['outgoing_bandwidth']
  overview?: boolean
}) {
  const { t } = useTranslation()
  const dir = useDirDetection()
  const incomingBytes = Number(incoming)
  const outgoingBytes = Number(outgoing)
  return (
    <MetricCard icon={Database} label={t('statistics.totalTraffic')} overviewDelay={overview ? 350 : undefined}>
      <div dir={overview ? undefined : 'ltr'} className={cn('min-w-0 flex-1', overview ? 'flex items-center gap-1 sm:gap-2' : dir === 'rtl' && 'text-right')}>
        <span dir={overview ? 'ltr' : undefined} className={cn('text-lg font-bold sm:text-xl lg:text-2xl', overview ? 'truncate transition-all duration-300' : 'leading-tight tabular-nums')}>
          {formatBytes(incomingBytes + outgoingBytes || 0, 1)}
        </span>
      </div>
      <div className={cn('flex shrink-0 items-center text-xs', overview ? 'gap-2' : 'flex-wrap gap-1.5 sm:gap-2')}>
        <div className={cn('bg-muted/50 items-center gap-1 rounded-md px-1.5 py-1 text-green-600 dark:text-green-400', overview ? 'flex' : 'inline-flex')}>
          <Download className="h-3 w-3" />
          <span dir="ltr" className={overview ? 'font-medium' : 'font-semibold whitespace-nowrap'}>
            {formatBytes(incomingBytes || 0, 1)}
          </span>
        </div>
        <div className={cn('bg-muted/50 items-center gap-1 rounded-md px-1.5 py-1 text-blue-600 dark:text-blue-400', overview ? 'flex' : 'inline-flex')}>
          <Upload className="h-3 w-3" />
          <span dir="ltr" className={overview ? 'font-medium' : 'font-semibold whitespace-nowrap'}>
            {formatBytes(outgoingBytes || 0, 1)}
          </span>
        </div>
      </div>
    </MetricCard>
  )
}

export function SystemUptimeCard({ seconds, overview = false }: { seconds: number | null; overview?: boolean }) {
  const { t } = useTranslation()
  return (
    <MetricCard icon={Clock3} label={t('statistics.uptime')} wide overviewDelay={overview ? 450 : undefined}>
      <span className={cn('truncate text-lg leading-tight font-bold transition-all duration-300 sm:text-xl lg:text-2xl', !overview && 'tabular-nums')}>
        {seconds !== null ? formatDuration(seconds, t) : null}
      </span>
    </MetricCard>
  )
}
