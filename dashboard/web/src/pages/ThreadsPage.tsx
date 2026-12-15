import { useMemo } from 'react'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { createColumnHelper } from '@tanstack/react-table'
import { Inbox, Search } from 'lucide-react'
import { useMe, useThreads } from '../api/queries'
import type { Thread } from '../api/types'
import { DataTable } from '../components/DataTable'
import { Avatar, Card, EmptyState, ErrorBanner, Page, Skeleton, StateBadge, Switch, Tabs, TextField } from '../components/ui'
import { basename, compactNumber, relativeTime, usd } from '../lib/format'
import type { ThreadsSearch } from '../router'

const ACTIVE = new Set(['planning', 'coding', 'awaiting_approval'])
const lastActivity = (t: Thread) => Math.max(t.last_used, ...t.jobs.map((j) => j.updated))
const col = createColumnHelper<Thread>()

export function ThreadsPage() {
  const { data: me } = useMe()
  const search = useSearch({ strict: false }) as ThreadsSearch
  const navigate = useNavigate()
  const everyone = !!(me?.admin && search.everyone)
  const tab = search.tab ?? (search.q ? 'all' : 'active')
  const q = search.q ?? ''
  const threads = useThreads(everyone)
  const set = (patch: Partial<ThreadsSearch>) =>
    navigate({ to: '/threads', search: { ...search, ...patch }, replace: true })

  const rows = useMemo(() => {
    const needle = q.toLowerCase()
    return (threads.data ?? [])
      .filter((t) => tab === 'all' || ACTIVE.has(t.state))
      .filter((t) => !needle || t.label.toLowerCase().includes(needle) || t.owner.toLowerCase().includes(needle))
  }, [threads.data, tab, q])

  const columns = useMemo(
    () => [
      col.accessor('label', {
        header: 'Worktree',
        cell: (c) => (
          <div className="min-w-0 max-w-[340px]">
            <div className="truncate font-semibold">{basename(c.getValue())}</div>
            <div className="truncate text-xs text-subdued">{c.getValue()}</div>
          </div>
        ),
      }),
      ...(everyone
        ? [
            col.accessor('owner', {
              header: 'Owner',
              cell: (c) => (
                <span className="flex items-center gap-2">
                  <Avatar name={c.getValue()} size={22} />
                  {c.getValue()}
                </span>
              ),
            }),
          ]
        : []),
      col.accessor('state', { header: 'State', cell: (c) => <StateBadge state={c.getValue()} /> }),
      col.accessor((t) => t.jobs.length, { id: 'jobs', header: 'Jobs', meta: { align: 'right' } }),
      col.accessor((t) => t.usage.total_tokens, {
        id: 'tokens',
        header: 'Tokens',
        cell: (c) => compactNumber(c.getValue()),
        meta: { align: 'right' },
      }),
      col.accessor((t) => t.usage.est_savings_usd, {
        id: 'savings',
        header: 'At Claude prices',
        cell: (c) => usd(c.getValue()),
        meta: { align: 'right' },
      }),
      col.accessor(lastActivity, {
        id: 'activity',
        header: 'Last activity',
        cell: (c) => <span className="whitespace-nowrap text-subdued">{relativeTime(c.getValue())}</span>,
        meta: { align: 'right' },
      }),
    ],
    [everyone],
  )

  return (
    <Page title="Threads" subtitle="One thread per worktree Claude delegated to the local model">
      <Card flush>
        <Tabs
          value={tab}
          onChange={(id) => set({ tab: id })}
          tabs={[
            { id: 'active', label: 'Active' },
            { id: 'all', label: 'All' },
          ]}
        />
        <div className="flex flex-wrap items-center gap-3 px-4 py-3">
          <TextField
            label="Filter threads"
            value={q}
            onChange={(v) => set({ q: v || undefined })}
            placeholder="Filter by worktree or owner"
            icon={<Search size={15} />}
            className="min-w-[220px] flex-1"
          />
          {me?.admin && (
            <Switch checked={everyone} onChange={(v) => set({ everyone: v || undefined })} label="All users" />
          )}
        </div>
        <ErrorBanner error={threads.error} />
        {threads.isPending ? (
          <div className="space-y-2 px-4 pb-4">
            {[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-12" />)}
          </div>
        ) : (
          <DataTable
            data={rows}
            columns={columns}
            rowKey={(t) => t.session_id}
            initialSort={[{ id: 'activity', desc: true }]}
            onRowClick={(t) => navigate({ to: '/threads/$sessionId', params: { sessionId: t.session_id } })}
            empty={
              <EmptyState icon={<Inbox size={22} />} title={q ? 'No threads match' : tab === 'active' ? 'Nothing running right now' : 'No threads yet'}>
                {q
                  ? 'Try a different worktree name or owner.'
                  : 'Threads appear here when Claude hands work to crunch with crunch_delegate.'}
              </EmptyState>
            }
          />
        )}
      </Card>
    </Page>
  )
}
