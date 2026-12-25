import { useQuery } from '@tanstack/react-query'
import { fetchGitHubReleaseList, githubReleaseQueryOptions, hasNewerRelease } from './github-releases'

interface Release {
  version: string
  url: string
  isPrerelease?: boolean
}

interface XrayReleaseResult {
  latestVersion: string | null
  releaseUrl: string | null
  versions: Release[]
  isLoading: boolean
  hasUpdate: (currentVersion: string | null) => boolean
}

const GITHUB_API_URL = 'https://api.github.com/repos/XTLS/Xray-core/releases?per_page=15'
const CACHE_KEY = 'pg_xray_releases'
export function useXrayReleases(): XrayReleaseResult {
  const { data, isLoading } = useQuery({
    queryKey: ['github-xray-releases'],
    queryFn: () => fetchGitHubReleaseList(GITHUB_API_URL, CACHE_KEY),
    ...githubReleaseQueryOptions,
  })

  const releases = data || []
  const latestOfficialRelease = releases.find(r => !r.isPrerelease)
  const latestVersion = latestOfficialRelease?.version || null
  const releaseUrl = latestOfficialRelease?.url || null

  const hasUpdate = (currentVersion: string | null) => hasNewerRelease(currentVersion, latestVersion)

  return {
    latestVersion,
    releaseUrl,
    versions: releases,
    isLoading,
    hasUpdate,
  }
}
