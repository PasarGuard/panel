import type { NodeOutboundTestRequest } from '@/service/api'
import type { Profile } from '@pasarguard/xray-config-kit'
import { profileToPersistedConfig } from './xray-adapter'

/** A node tests at most this many outbounds per request. */
const MAX_TAGS_PER_REQUEST = 16

/** The requests that test `tags` with the outbounds of the draft, saved or not. */
export function liveTestRequests(profile: Profile, tags: string[], options: Pick<NodeOutboundTestRequest, 'mode' | 'url' | 'timeout'>): NodeOutboundTestRequest[] {
  const { outbounds, dns } = profileToPersistedConfig(profile) as Pick<NodeOutboundTestRequest, 'outbounds' | 'dns'>
  const requests: NodeOutboundTestRequest[] = []
  for (let start = 0; start < tags.length; start += MAX_TAGS_PER_REQUEST) {
    requests.push({ ...options, outbounds, dns, tags: tags.slice(start, start + MAX_TAGS_PER_REQUEST) })
  }
  return requests
}
