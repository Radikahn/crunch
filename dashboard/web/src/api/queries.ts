import { queryOptions, useQuery, type Query } from '@tanstack/react-query'
import { ApiError, AuthError, api, apiText } from './client'
import type { FileView, Me, Overview, Thread, UsageReport } from './types'

export const meQuery = queryOptions({
  queryKey: ['me'],
  queryFn: () => api<Me>('/api/me'),
  staleTime: 60_000,
  retry: false,
})

/** A 404 on a thread means it was closed or reaped: final, so don't retry or keep polling. */
export const isGone = (err: unknown) => err instanceof ApiError && err.status === 404

const retryUnlessGone = (count: number, err: unknown) => !(err instanceof AuthError) && !isGone(err) && count < 2

const pollUntilGone =
  (ms: number) =>
  (query: Query<any, any, any, any>) => // eslint-disable-line @typescript-eslint/no-explicit-any
    isGone(query.state.error) ? false : ms

export const useMe = () => useQuery(meQuery)

export const useThreads = (all: boolean) =>
  useQuery({
    queryKey: ['threads', all],
    queryFn: () => api<{ threads: Thread[] }>(`/api/threads${all ? '?all=true' : ''}`).then((r) => r.threads),
    refetchInterval: 5_000,
  })

export const useThread = (sid: string) =>
  useQuery({
    queryKey: ['thread', sid],
    queryFn: () => api<Thread>(`/api/threads/${encodeURIComponent(sid)}`),
    refetchInterval: pollUntilGone(5_000),
    retry: retryUnlessGone,
  })

export const useDiff = (sid: string, enabled = true) =>
  useQuery({
    queryKey: ['diff', sid],
    queryFn: () => apiText(`/api/threads/${encodeURIComponent(sid)}/diff`),
    refetchInterval: pollUntilGone(10_000),
    retry: retryUnlessGone,
    enabled,
  })

export const useFile = (sid: string, path: string | null) =>
  useQuery({
    queryKey: ['file', sid, path],
    queryFn: () => api<FileView>(`/api/threads/${encodeURIComponent(sid)}/file?path=${encodeURIComponent(path!)}`),
    enabled: !!path,
  })

export const useUsage = (days: number) =>
  useQuery({
    queryKey: ['usage', days],
    queryFn: () => api<UsageReport>(`/api/usage?days=${days}`),
    refetchInterval: 30_000,
  })

export const useAdminUsage = (days: number, user?: string, enabled = true) =>
  useQuery({
    queryKey: ['admin-usage', days, user ?? ''],
    queryFn: () =>
      api<UsageReport>(`/api/admin/usage?days=${days}${user ? `&user=${encodeURIComponent(user)}` : ''}`),
    refetchInterval: 30_000,
    enabled,
  })

export const useAdminOverview = (enabled = true) =>
  useQuery({
    queryKey: ['admin-overview'],
    queryFn: () => api<Overview>('/api/admin/overview'),
    refetchInterval: 10_000,
    enabled,
  })

/** Engineers get their own report; admins can ask for everyone or one user. */
export function useReport(admin: boolean, days: number, user?: string) {
  const mine = useUsage(days)
  const org = useAdminUsage(days, user, admin)
  return admin ? org : mine
}
