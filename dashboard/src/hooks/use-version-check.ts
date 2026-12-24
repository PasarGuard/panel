import { useQuery } from '@tanstack/react-query'
import { compareReleaseVersions, fetchLatestGitHubRelease, githubReleaseQueryOptions } from './github-releases'

interface VersionCheckResult {
  hasUpdate: boolean
  latestVersion: string | null
  currentVersion: string | null
  releaseUrl: string | null
  isLoading: boolean
}

interface UseVersionCheckOptions {
  enabled?: boolean
}

const GITHUB_API_URL = 'https://api.github.com/repos/PasarGuard/panel/releases/latest'
const CACHE_KEY = 'pg_release'
function normalizePanelVersion(version: string) {
  return version.replace(/^v/, '')
}

export function useVersionCheck(currentVersion: string | null, options: UseVersionCheckOptions = {}): VersionCheckResult {
  const enabled = options.enabled ?? true
  const { data, isLoading } = useQuery({
    queryKey: ['github-release-check'],
    queryFn: () => fetchLatestGitHubRelease(GITHUB_API_URL, CACHE_KEY, normalizePanelVersion),
    enabled,
    ...githubReleaseQueryOptions,
  })

  const latestVersion = data?.version || null
  const cleanCurrentVersion = (currentVersion && normalizePanelVersion(currentVersion)) || null

  const hasUpdate =
    enabled && !!(cleanCurrentVersion && latestVersion && compareReleaseVersions(cleanCurrentVersion, latestVersion, version => normalizePanelVersion(version).split('.').map(Number)) < 0)

  return {
    hasUpdate,
    latestVersion: enabled ? latestVersion : null,
    currentVersion: cleanCurrentVersion,
    releaseUrl: enabled ? data?.url || null : null,
    isLoading: enabled ? isLoading : false,
  }
}
