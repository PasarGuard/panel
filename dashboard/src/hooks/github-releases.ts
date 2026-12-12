export const GITHUB_RELEASE_CACHE_DURATION = 10 * 60 * 1000

export const githubReleaseQueryOptions = {
  staleTime: GITHUB_RELEASE_CACHE_DURATION,
  gcTime: GITHUB_RELEASE_CACHE_DURATION * 2,
  refetchOnWindowFocus: false,
  refetchOnMount: false,
  refetchInterval: GITHUB_RELEASE_CACHE_DURATION,
  retry: 1,
}

interface GitHubRelease {
  tag_name?: string
  html_url?: string
  draft?: boolean
  prerelease?: boolean
}

function normalizeReleaseVersion(version: string) {
  return version.trim().replace(/^v/i, '')
}

export function compareReleaseVersions(current: string, latest: string, parse: (version: string) => number[] = parseReleaseVersion) {
  const currentParts = parse(current)
  const latestParts = parse(latest)
  for (let index = 0; index < Math.max(currentParts.length, latestParts.length); index++) {
    const currentPart = currentParts[index] || 0
    const latestPart = latestParts[index] || 0
    if (currentPart < latestPart) return -1
    if (currentPart > latestPart) return 1
  }
  return 0
}

export function hasNewerRelease(current: string | null, latest: string | null | undefined) {
  return !!(current && latest && compareReleaseVersions(normalizeReleaseVersion(current), normalizeReleaseVersion(latest)) < 0)
}

function parseReleaseVersion(version: string) {
  return normalizeReleaseVersion(version)
    .split(/[.-]/)
    .map(Number)
    .filter(part => !Number.isNaN(part))
}

async function fetchGitHubReleases<Response, Result extends object>(
  url: string,
  cacheKey: string,
  parse: (data: Response) => Result,
  shouldCache: (result: Result) => boolean,
): Promise<Result | null> {
  let cached: (Result & { timestamp: number }) | null = null
  try {
    const stored = localStorage.getItem(cacheKey)
    if (stored) cached = JSON.parse(stored)
  } catch {
    // The release check can still run when local storage is unavailable.
  }

  if (cached && Date.now() - cached.timestamp < GITHUB_RELEASE_CACHE_DURATION) return cached

  try {
    const response = await fetch(url, {
      referrerPolicy: 'no-referrer',
      credentials: 'omit',
      headers: { Accept: 'application/vnd.github.v3+json' },
    })
    if (!response.ok) return cached

    const result = parse(await response.json())
    if (shouldCache(result)) {
      try {
        localStorage.setItem(cacheKey, JSON.stringify({ ...result, timestamp: Date.now() }))
      } catch {
        // Fresh results remain available if the cache cannot be written.
      }
    }
    return result
  } catch {
    return cached
  }
}

export function fetchLatestGitHubRelease(url: string, cacheKey: string, normalizeVersion = normalizeReleaseVersion) {
  return fetchGitHubReleases(
    url,
    cacheKey,
    (release: GitHubRelease) => ({
      version: release.tag_name ? normalizeVersion(release.tag_name) : '',
      url: release.html_url || '',
    }),
    result => Boolean(result.version),
  )
}

export async function fetchGitHubReleaseList(url: string, cacheKey: string) {
  const result = await fetchGitHubReleases(
    url,
    cacheKey,
    (data: GitHubRelease[]) => ({
      releases: data
        .filter(release => !release.draft)
        .map(release => ({
          version: normalizeReleaseVersion(release.tag_name ?? ''),
          url: release.html_url || '',
          isPrerelease: Boolean(release.prerelease),
        }))
        .filter(release => release.version),
    }),
    result => result.releases.length > 0,
  )
  return result?.releases || []
}
