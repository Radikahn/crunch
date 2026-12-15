import { useMemo, useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { createColumnHelper } from '@tanstack/react-table'
import { useAdminUsage, useThreads } from '../api/queries'
import type { UserUsage } from '../api/types'
import { DataTable } from '../components/DataTable'
import { Avatar, Card, ErrorBanner, Page, SegmentedControl, Skeleton } from '../components/ui'
import { compactNumber, percent, usd } from '../lib/format'

type Row = UserUsage & { share: number; active: number }
const col = createColumnHelper<Row>()

export function UsersPage() {
  const [days, setDays] = useState(30)
  const report = useAdminUsage(days)
  const threads = useThreads(true)
  const navigate = useNavigate()

  const rows: Row[] = useMemo(() => {
    const total = report.data?.totals.total_tokens || 1
    const active = new Map<string, number>()
    for (const t of threads.data ?? [])
      if (['planning', 'coding', 'awaiting_approval'].includes(t.state)) active.set(t.owner, (active.get(t.owner) ?? 0) + 1)
    return (report.data?.by_user ?? []).map((u) => ({ ...u, share: u.total_tokens / total, active: active.get(u.user) ?? 0 }))
  }, [report.data, threads.data])

  const columns = [
    col.accessor('user', {
      header: 'User',
      cell: (c) => (
        <span className="flex items-center gap-2.5">
          <Avatar name={c.getValue()} />
          <span className="font-[550]">{c.getValue()}</span>
        </span>
      ),
    }),
    col.accessor('active', {
      header: 'Active threads',
      meta: { align: 'right' },
      cell: (c) => (c.getValue() ? <span className="font-[550] text-accent-strong">{c.getValue()}</span> : <span className="text-subdued">0</span>),
    }),
    col.accessor('jobs', { header: 'Jobs', meta: { align: 'right' } }),
    col.accessor('prompt_tokens', { header: 'Input', cell: (c) => compactNumber(c.getValue()), meta: { align: 'right' } }),
    col.accessor('completion_tokens', { header: 'Output', cell: (c) => compactNumber(c.getValue()), meta: { align: 'right' } }),
    col.accessor((r) => (r.prompt_tokens ? r.cached_tokens / r.prompt_tokens : 0), {
      id: 'cache',
      header: 'Cache hit',
      cell: (c) => percent(c.row.original.cached_tokens, c.row.original.prompt_tokens),
      meta: { align: 'right' },
    }),
    col.accessor('llm_calls', { header: 'Model calls', cell: (c) => compactNumber(c.getValue()), meta: { align: 'right' } }),
    col.accessor('est_savings_usd', { header: 'Gross', cell: (c) => usd(c.getValue()), meta: { align: 'right' } }),
    col.accessor('orchestrator_usd', { header: 'Claude cost', cell: (c) => usd(c.getValue()), meta: { align: 'right' } }),
    col.accessor('net_usd', {
      header: 'Net (before infra)',
      cell: (c) => <span className="font-[550]">{usd(c.getValue())}</span>,
      meta: { align: 'right' },
    }),
    col.accessor('share', {
      header: 'Share of tokens',
      cell: (c) => (
        <div className="flex items-center gap-2">
          <div className="h-1.5 w-24 overflow-hidden rounded-full bg-surface-pressed">
            <div className="h-full rounded-full bg-accent-strong" style={{ width: `${Math.max(2, c.getValue() * 100)}%` }} />
          </div>
          <span className="tabular w-9 text-right text-xs text-subdued">{Math.round(c.getValue() * 100)}%</span>
        </div>
      ),
    }),
  ]

  return (
    <Page
      title="Users"
      subtitle="Usage and savings per engineer"
      actions={
        <SegmentedControl
          label="Date range"
          value={days}
          onChange={setDays}
          options={[
            { value: 7, label: '7 days' },
            { value: 30, label: '30 days' },
            { value: 90, label: '90 days' },
          ]}
        />
      }
    >
      <ErrorBanner error={report.error} />
      <Card flush>
        {report.data ? (
          <DataTable
            data={rows}
            columns={columns}
            rowKey={(r) => r.user}
            initialSort={[{ id: 'est_savings_usd', desc: true }]}
            onRowClick={(r) => navigate({ to: '/usage', search: { user: r.user, days } })}
            empty={<div className="p-4 text-subdued">No usage in this period.</div>}
          />
        ) : (
          <Skeleton className="m-4 h-48" />
        )}
      </Card>
    </Page>
  )
}
