import { Card, CardContent } from '@/components/ui/card'
import { SystemResourceStats, SystemUsersStats, NodeRealtimeStats } from '@/service/api'
import { useTranslation } from 'react-i18next'
import { Upload, Download } from 'lucide-react'
import { cn } from '@/lib/utils'
import useDirDetection from '@/hooks/use-dir-detection'
import { isNodeResourceStats, SystemResourceCards, SystemTrafficCard, SystemUptimeCard } from './system-metric-cards'

interface SystemStatisticsSectionProps {
  currentStats?: SystemResourceStats | NodeRealtimeStats | null
  usersStats?: SystemUsersStats
}

export default function SystemStatisticsSection({ currentStats, usersStats }: SystemStatisticsSectionProps) {
  const { t } = useTranslation()
  const dir = useDirDetection()

  const formatMbpsPair = (bytesPerSecond: number, decimals = 1) => {
    const mbps = (bytesPerSecond * 8) / (1024 * 1024)
    const mbpsText = mbps.toFixed(decimals).replace(/\.0$/, '')
    const mbPerSec = bytesPerSecond / (1024 * 1024)
    const mbPerSecText = mbPerSec.toFixed(decimals).replace(/\.0$/, '')

    return { mbpsText, mbPerSecText }
  }

  const isNode = isNodeResourceStats(currentStats)
  const incomingSpeed = formatMbpsPair(Number(isNode ? currentStats.incoming_bandwidth_speed : 0) || 0)
  const outgoingSpeed = formatMbpsPair(Number(isNode ? currentStats.outgoing_bandwidth_speed : 0) || 0)

  return (
    <div
      className={cn(
        'grid h-full w-full gap-3 sm:gap-4 lg:gap-6',
        // Responsive grid: 1 column on mobile, 2 columns on tablet/desktop
        'grid-cols-1 sm:grid-cols-2',
        // Ensure equal height for all cards
        'auto-rows-fr',
      )}
    >
      <SystemResourceCards stats={currentStats} />

      {isNode ? (
        <>
          {/* Uplink */}
          <div className="h-full w-full">
            <Card dir={dir} className="group relative h-full w-full overflow-hidden transition-colors hover:bg-accent/40">
              <CardContent className="flex h-full flex-col justify-between p-4 sm:p-5 lg:p-6">
                <div className="mb-2 flex items-start justify-between sm:mb-3">
                  <div className="flex items-center gap-2 sm:gap-3">
                    <div className="bg-primary/10 rounded-lg p-1.5 sm:p-2">
                      <Upload className="text-primary h-4 w-4 sm:h-5 sm:w-5" />
                    </div>
                    <div className="min-w-0 flex-1">
                      <p className="text-muted-foreground text-xs leading-tight font-medium sm:truncate sm:text-sm">{t('statistics.uplink')}</p>
                    </div>
                  </div>
                </div>

                <div className="flex items-end justify-between gap-2">
                  <span dir="ltr" className="truncate text-lg font-bold tabular-nums transition-all duration-300 sm:text-xl lg:text-2xl">
                    <span className="whitespace-nowrap">{outgoingSpeed.mbPerSecText} MB/s</span>
                  </span>
                  <span dir="ltr" className="bg-muted/60 text-muted-foreground rounded-md px-1.5 py-1 text-xs font-medium whitespace-nowrap sm:px-2">
                    {outgoingSpeed.mbpsText} Mb/s
                  </span>
                </div>
              </CardContent>
            </Card>
          </div>

          {/* Downlink */}
          <div className="h-full w-full">
            <Card dir={dir} className="group relative h-full w-full overflow-hidden transition-colors hover:bg-accent/40">
              <CardContent className="flex h-full flex-col justify-between p-4 sm:p-5 lg:p-6">
                <div className="mb-2 flex items-start justify-between sm:mb-3">
                  <div className="flex items-center gap-2 sm:gap-3">
                    <div className="bg-primary/10 rounded-lg p-1.5 sm:p-2">
                      <Download className="text-primary h-4 w-4 sm:h-5 sm:w-5" />
                    </div>
                    <div className="min-w-0 flex-1">
                      <p className="text-muted-foreground text-xs leading-tight font-medium sm:truncate sm:text-sm">{t('statistics.downlink')}</p>
                    </div>
                  </div>
                </div>

                <div className="flex items-end justify-between gap-2">
                  <span dir="ltr" className="truncate text-lg font-bold tabular-nums transition-all duration-300 sm:text-xl lg:text-2xl">
                    <span className="whitespace-nowrap">{incomingSpeed.mbPerSecText} MB/s</span>
                  </span>
                  <span dir="ltr" className="bg-muted/60 text-muted-foreground rounded-md px-1.5 py-1 text-xs font-medium whitespace-nowrap sm:px-2">
                    {incomingSpeed.mbpsText} Mb/s
                  </span>
                </div>
              </CardContent>
            </Card>
          </div>

          <SystemUptimeCard seconds={currentStats.uptime} />
        </>
      ) : (
        <>
          {usersStats && (
            <SystemTrafficCard incoming={currentStats ? usersStats.incoming_bandwidth : undefined} outgoing={currentStats ? usersStats.outgoing_bandwidth : undefined} />
          )}
          <SystemUptimeCard seconds={currentStats?.uptime_seconds ?? null} />
        </>
      )}
    </div>
  )
}
