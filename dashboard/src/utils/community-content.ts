const CONTENT_URL = 'https://raw.githubusercontent.com/PasarGuard/ads/refs/heads/main'

export async function fetchCommunityContent<T>(file: 'config.json' | 'goal.json', signal: AbortSignal): Promise<T | null> {
  const response = await fetch(`${CONTENT_URL}/${file}`, {
    credentials: 'omit',
    referrerPolicy: 'no-referrer',
    signal,
  })

  if (response.status === 404) return null
  if (!response.ok) throw new Error(`Community content request returned ${response.status}`)

  return response.json()
}
