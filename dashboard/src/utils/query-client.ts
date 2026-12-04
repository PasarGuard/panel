import { QueryClient } from '@tanstack/react-query'
import { isAuthenticationError } from './error-utils'

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: (failureCount, error) => failureCount < 3 && !isAuthenticationError(error),
    },
  },
})
