import { SidebarTrigger } from '@/components/ui/sidebar'
import { useVersionCheck } from '@/hooks/use-version-check'
import { useSystemVersion } from '@/hooks/use-system-version'
import { cn } from '@/lib/utils'
import type { Ref } from 'react'

interface SidebarTriggerWithBadgeProps {
  showUpdateBadge?: boolean
  triggerRef?: Ref<HTMLButtonElement>
  menuId?: string
  open?: boolean
}

export function SidebarTriggerWithBadge({ showUpdateBadge = true, triggerRef, menuId, open }: SidebarTriggerWithBadgeProps) {
  const { currentVersion } = useSystemVersion({ enabled: showUpdateBadge })
  const normalizedVersion = currentVersion ? currentVersion.replace(/[^0-9.]/g, '') : null
  const { hasUpdate, isLoading } = useVersionCheck(normalizedVersion, { enabled: showUpdateBadge })

  // Show badge when there's an update available
  // The badge is especially important when sidebar is closed/collapsed, but we show it always for visibility
  const showBadge = showUpdateBadge && !isLoading && hasUpdate

  return (
    <div className="relative inline-block">
      <SidebarTrigger ref={triggerRef} aria-haspopup={menuId ? 'dialog' : undefined} aria-expanded={open} aria-controls={open ? menuId : undefined} />
      {showBadge && <span className={cn('absolute -top-1 -right-1 h-3 w-3 rounded-full', 'bg-amber-500 dark:bg-amber-400', 'border-background border-2')} aria-label="Update available" />}
    </div>
  )
}
