import { useQuery } from '@tanstack/react-query'
import { fetchLatestGitHubRelease, githubReleaseQueryOptions, hasNewerRelease } from './github-releases'

interface NodeReleaseResult {
  latestVersion: string | null
  releaseUrl: string | null
  isLoading: boolean
  hasUpdate: (currentVersion: string | null) => boolean
}

const GITHUB_API_URL = 'https://api.github.com/repos/PasarGuard/node/releases/latest'
const CACHE_KEY = 'pg_node_release'
export function useNodeReleases(): NodeReleaseResult {
  const { data, isLoading } = useQuery({
    queryKey: ['github-node-release-check'],
    queryFn: () => fetchLatestGitHubRelease(GITHUB_API_URL, CACHE_KEY),
    ...githubReleaseQueryOptions,
  })

  const hasUpdate = (currentVersion: string | null) => hasNewerRelease(currentVersion, data?.version)

  return {
    latestVersion: data?.version || null,
    releaseUrl: data?.url || null,
    isLoading,
    hasUpdate,
  }
}
