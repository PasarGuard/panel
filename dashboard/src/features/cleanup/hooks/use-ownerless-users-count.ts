import { useAdmin } from '@/hooks/use-admin'
import { useGetUsers } from '@/service/api'
import { hasScopeAll } from '@/utils/rbac'

/** How many users have no admin; undefined while loading or when the current admin may not see all users. */
export function useOwnerlessUsersCount() {
  const { admin } = useAdmin()
  const { data } = useGetUsers({ no_admin: true, limit: 1 }, { query: { enabled: hasScopeAll(admin, 'users', 'read') } })
  return data?.total
}
