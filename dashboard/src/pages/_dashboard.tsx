import { Footer } from '@/components/layout/footer'
import { AppSidebar } from '@/components/layout/sidebar'
import PageTransition from '@/components/layout/page-transition'
import RouteGuard from '@/components/layout/route-guard'
import { TopLoadingBar } from '@/components/layout/top-loading-bar'
import { VersionUpdateBanner } from '@/components/layout/version-update-banner'
import DonationPopup from '@/components/common/donation-popup'
import TopbarAd from '@/components/common/topbar-ad'
import { SidebarInset, SidebarProvider } from '@/components/ui/sidebar'
import { getCurrentAdmin } from '@/service/api'
import { isAuthenticationError } from '@/utils/error-utils'
import { Outlet } from 'react-router'
import { CommandPalette } from '@/components/layout/command-palette'
import { useTheme } from '@/app/providers/theme-provider'
import { cn } from '@/lib/utils'

export const clientLoader = async (): Promise<any> => {
  try {
    const response = await getCurrentAdmin()
    return response
  } catch (error) {
    if (isAuthenticationError(error)) {
      throw Response.redirect('/login')
    }

    throw error
  }
}

export default function DashboardLayout() {
  const { customization: { navigation } } = useTheme()

  return (
    <SidebarProvider>
      <RouteGuard>
        <TopLoadingBar />
        <DonationPopup />
        <CommandPalette />
        <div className="flex w-full flex-col lg:flex-row">
          <AppSidebar />
          <SidebarInset className={cn('dashboard-scroll scroll-smooth', navigation !== 'classic' && 'max-lg:pb-[calc(5rem+env(safe-area-inset-bottom))]')}>
            <TopbarAd />
            <VersionUpdateBanner />
            <div className="flex min-h-0 w-full flex-1 flex-col justify-between gap-y-4">
              <PageTransition duration={250} className="flex min-h-0 flex-1 flex-col">
                <Outlet />
              </PageTransition>
              <Footer />
            </div>
          </SidebarInset>
        </div>
      </RouteGuard>
    </SidebarProvider>
  )
}
