import { fetchCommunityContent } from '@/utils/community-content'
import { useQuery } from '@tanstack/react-query'

type GoalType = 'donation' | 'github_stars' | (string & {})

interface Goal {
  id: number
  name: string
  detail: string
  price: number
  paid_amount: number
  status: 'pending' | 'completed' | 'cancelled'
  type: GoalType
  repo_owner?: string
  repo_name?: string
  created_at: string
  updated_at: string
}

interface GoalsResponse {
  next_pending: Goal[]
  last_completed: Goal[]
  last_cancelled: Goal[]
  pending_count: number
  completed_count: number
  cancelled_count: number
}

export function useAllGoals() {
  return useQuery({
    queryKey: ['all-goals'],
    queryFn: async ({ signal }) => {
      try {
        const goals = await fetchCommunityContent<GoalsResponse>('goal.json', signal)
        return Array.isArray(goals?.next_pending) ? goals : null
      } catch {
        return null
      }
    },
    staleTime: 5 * 60 * 1000,
    refetchInterval: 5 * 60 * 1000,
  })
}
