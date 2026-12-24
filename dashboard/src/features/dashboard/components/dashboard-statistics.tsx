import { SystemResourceCards, SystemTrafficCard, SystemUptimeCard } from '@/features/statistics/components/system-metric-cards'
import { Skeleton } from '@/components/ui/skeleton'
import useDirDetection from '@/hooks/use-dir-detection'
import { cn } from '@/lib/utils'
import { SystemResourceStats, SystemUsersStats } from '@/service/api'
import { UserCheck, Users, Wifi } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { Card, CardContent } from '@/components/ui/card'

const DashboardStatistics = ({ resourceData, usersData }: { resourceData: SystemResourceStats | undefined; usersData: SystemUsersStats | undefined }) => {
  const { t } = useTranslation()
  const dir = useDirDetection()

  // Show skeleton loader while data is being fetched
  if (!resourceData && !usersData) {
    return (
      <div className={cn('grid h-full w-full gap-3 sm:gap-4 lg:gap-6', 'grid-cols-1 sm:grid-cols-2', dir === 'rtl' && 'lg:grid-flow-col-reverse')}>
        {[...Array(6)].map((_, i) => (
          <Card key={i} className={cn('h-full overflow-hidden border', (i === 4 || i === 5) && 'sm:col-span-2')}>
            <CardContent className="flex h-full flex-col justify-between p-4 sm:p-5 lg:p-6">
              <div className="mb-2 flex items-start justify-between sm:mb-3">
                <div className="flex items-center gap-2 sm:gap-3">
                  <Skeleton className="h-7 w-7 rounded-lg sm:h-9 sm:w-9" />
                  <Skeleton className="h-4 w-24 sm:h-5" />
                </div>
              </div>
              {i === 5 ? (
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 sm:gap-3 lg:grid-cols-3">
                  {[...Array(3)].map((_, metricIndex) => (
                    <div key={metricIndex} className="bg-background/60 rounded-lg border p-3 sm:p-4">
                      <Skeleton className="mb-2 h-4 w-24 sm:h-5 sm:w-28" />
                      <Skeleton className="h-8 w-20 sm:h-10 sm:w-24" />
                    </div>
                  ))}
                </div>
              ) : (
                <div className="flex items-end justify-between gap-2">
                  <Skeleton className="h-8 w-20 sm:h-10 sm:w-32 lg:h-12 lg:w-40" />
                  <Skeleton className="h-6 w-16 sm:h-7 sm:w-20" />
                </div>
              )}
            </CardContent>
          </Card>
        ))}
      </div>
    )
  }

  const totalUsers = Number(usersData?.total_user) || 0
  const activeUsers = Number(usersData?.active_users) || 0
  const onlineUsers = Number(usersData?.online_users) || 0
  const activeUsersPercent = totalUsers > 0 ? Math.min(Math.max((activeUsers / totalUsers) * 100, 0), 100) : 0
  const onlineUsersPercent = activeUsers > 0 ? Math.min(Math.max((onlineUsers / activeUsers) * 100, 0), 100) : 0

  return (
    <div
      className={cn(
        'grid h-full w-full gap-3 sm:gap-4 lg:gap-6',
        // Responsive grid: 1 column on mobile, 2 on tablet, 4 on desktop
        'grid-cols-1 sm:grid-cols-2',
        dir === 'rtl' && 'lg:grid-flow-col-reverse',
      )}
    >
      <SystemResourceCards stats={resourceData} overview />
      {usersData && <SystemTrafficCard incoming={usersData.incoming_bandwidth} outgoing={usersData.outgoing_bandwidth} overview />}
      <SystemUptimeCard seconds={resourceData?.uptime_seconds ?? null} overview />

      {usersData && (
        <>
          {/* Users Overview */}
          <div className={cn('animate-fade-in h-full w-full', 'sm:col-span-2')} style={{ animationDuration: '600ms', animationDelay: '550ms' }}>
            <Card dir={dir} className="group relative h-full w-full overflow-hidden rounded-lg border transition-all duration-300 hover:shadow-lg">
              <div
                className={cn(
                  'from-primary/10 absolute inset-0 bg-gradient-to-r to-transparent opacity-0 transition-opacity duration-500',
                  'dark:from-primary/5 dark:to-transparent',
                  'group-hover:opacity-100',
                )}
              />
              <CardContent className="relative z-10 flex h-full flex-col justify-between p-4 sm:p-5 lg:p-6">
                <div className="mb-2 flex items-start justify-between sm:mb-3">
                  <div className="flex items-center gap-2 sm:gap-3">
                    <div className="bg-primary/10 rounded-lg p-1.5 sm:p-2">
                      <Users className="text-primary h-4 w-4 sm:h-5 sm:w-5" />
                    </div>
                    <div className="min-w-0 flex-1">
                      <p className="text-muted-foreground truncate text-xs font-medium sm:text-sm">{t('statistics.users')}</p>
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 sm:gap-3 lg:grid-cols-3">
                  <div className="bg-background/60 rounded-lg border p-3 sm:p-4">
                    <div className="text-muted-foreground mb-1 flex items-center gap-1.5 text-xs font-medium sm:gap-2 sm:text-sm">
                      <Users className="text-primary h-3.5 w-3.5 sm:h-4 sm:w-4" />
                      <span>{t('statistics.users')}</span>
                    </div>
                    <span dir="ltr" className="text-xl font-bold transition-all duration-300 sm:text-2xl lg:text-3xl">
                      {totalUsers}
                    </span>
                  </div>

                  <div className="bg-background/60 rounded-lg border p-3 sm:p-4">
                    <div className="text-muted-foreground mb-1 flex items-center gap-1.5 text-xs font-medium sm:gap-2 sm:text-sm">
                      <UserCheck className="text-primary h-3.5 w-3.5 sm:h-4 sm:w-4" />
                      <span>{t('statistics.activeUsers')}</span>
                    </div>
                    <div className="flex items-end justify-between gap-2">
                      <span dir="ltr" className="text-xl font-bold transition-all duration-300 sm:text-2xl lg:text-3xl">
                        {activeUsers}
                      </span>
                      {totalUsers > 0 && (
                        <span dir="ltr" className="bg-muted/60 text-muted-foreground rounded-md px-1.5 py-1 text-xs font-medium whitespace-nowrap sm:px-2">
                          {activeUsersPercent.toFixed(1)}%
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="bg-background/60 rounded-lg border p-3 sm:col-span-2 sm:p-4 lg:col-span-1">
                    <div className="text-muted-foreground mb-1 flex items-center gap-1.5 text-xs font-medium sm:gap-2 sm:text-sm">
                      <Wifi className="text-primary h-3.5 w-3.5 sm:h-4 sm:w-4" />
                      <span>{t('statistics.onlineUsers')}</span>
                    </div>
                    <div className="flex items-end justify-between gap-2">
                      <span dir="ltr" className="text-xl font-bold transition-all duration-300 sm:text-2xl lg:text-3xl">
                        {onlineUsers}
                      </span>
                      {activeUsers > 0 && (
                        <span dir="ltr" className="bg-muted/60 text-muted-foreground rounded-md px-1.5 py-1 text-xs font-medium whitespace-nowrap sm:px-2">
                          {onlineUsersPercent.toFixed(1)}%
                        </span>
                      )}
                    </div>
                  </div>
                </div>
              </CardContent>
            </Card>
          </div>
        </>
      )}
    </div>
  )
}

export default DashboardStatistics
