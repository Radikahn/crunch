import { QueryClient } from '@tanstack/react-query'
import { AuthError } from './api/client'

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 3_000,
      retry: (count, err) => !(err instanceof AuthError) && count < 2,
      refetchOnWindowFocus: true,
    },
  },
})
