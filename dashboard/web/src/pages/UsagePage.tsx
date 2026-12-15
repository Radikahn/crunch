import { useMemo } from 'react'
import { useNavigate, useSearch } from '@tanstack/react-router'
import { createColumnHelper } from '@tanstack/react-table'
import { useAdminOverview, useMe, useReport } from '../api/queries'
import type { LedgerJob } from '../api/types'
import { CumulativeSavingsChart, StackedBarChart, TimeSplitChart, TokensAreaChart } from '../components/Charts'
import { DataTable } from '../components/DataTable'
import { Card, ErrorBanner, KpiCard, Page, SegmentedControl, Select, Skeleton, StateBadge } from '../components/ui'
import { basename, compactNumber, duration, percent, relativeTime, usd } from '../lib/format'
import { OutcomeBadge, SavingsBreakdown } from './shared'
import type { UsageSearch } from '../router'

const col = createColumnHelper<LedgerJob>()

export function UsagePage() {
  const { data: me } = useMe()
  const admin = !!me?.admin
  const search = useSearch({ strict: false }) as UsageSearch
  const navigate = useNavigate()
  const days = search.days ?? 30
  const user = admin ? search.user : undefined
  const report = useReport(admin, days, user)
  const overview = useAdminOverview(admin)
  const set = (patch: Partial<UsageSearch>) => navigate({ to: '/usage', search: { ...search, ...patch }, replace: true })
  const t = report.data?.totals
  const n = report.data?.net
  const chart = (node: React.ReactNode) => (report.data ? node : <Skeleton className="h-[240px]" />)

  const columns = useMemo(
    () => [
      col.accessor('label', {
        header: 'Worktree',
        cell: (c) => <span className="block max-w-[260px] truncate font-[550]">{basename(c.getValue())}</span>,
      }),
      ...(admin && !user ? [col.accessor('user', { header: 'Owner' })] : []),
      col.accessor('state', { header: 'State', cell: (c) => <StateBadge state={c.getValue()} /> }),
      col.accessor('outcome', { header: 'Outcome', cell: (c) => <OutcomeBadge outcome={c.getValue()} /> }),
      col.accessor('revisions', { header: 'Revisions', meta: { align: 'right' } }),
      col.accessor('total_tokens', { header: 'Local tokens', cell: (c) => compactNumber(c.getValue()), meta: { align: 'right' } }),
      col.accessor((j) => (j.lines_added ?? 0) + (j.lines_deleted ?? 0), {
        id: 'lines',
        header: 'Lines kept',
        cell: (c) => (c.row.original.lines_added == null ? <span className="text-subdued">—</span> : compactNumber(c.getValue())),
        meta: { align: 'right' },
      }),
      col.accessor('avoided_usd', { header: 'Avoided', cell: (c) => usd(c.getValue()), meta: { align: 'right' } }),
      col.accessor('overhead_usd', { header: 'Claude overhead', cell: (c) => usd(c.getValue()), meta: { align: 'right' } }),
      col.accessor('process_usd', { header: 'Claude spec + review', cell: (c) => usd(c.getValue()), meta: { align: 'right' } }),
      col.accessor('net_usd', { header: 'Net', cell: (c) => <span className="font-[550]">{usd(c.getValue())}</span>, meta: { align: 'right' } }),
      col.accessor((j) => j.finished ?? j.created, {
        id: 'when',
        header: 'Finished',
        cell: (c) => (
          <span className="whitespace-nowrap text-subdued">
            {c.row.original.finished ? relativeTime(c.getValue()) : 'Running'}
          </span>
        ),
        meta: { align: 'right' },
      }),
    ],
    [admin, user],
  )

  return (
    <Page
      title="Usage"
      subtitle={admin ? (user ? `Tokens and savings for ${user}` : 'Tokens and savings across all engineers') : 'Your tokens and savings'}
      actions={
        <>
          {admin && (
            <Select
              label="User"
              value={user ?? ''}
              onChange={(v) => set({ user: v || undefined })}
              options={[{ value: '', label: 'All users' }, ...(overview.data?.users ?? []).map((u) => ({ value: u, label: u }))]}
            />
          )}
          <SegmentedControl
            label="Date range"
            value={days}
            onChange={(d) => set({ days: d })}
            options={[
              { value: 7, label: '7 days' },
              { value: 30, label: '30 days' },
              { value: 90, label: '90 days' },
            ]}
          />
        </>
      }
    >
      <div className="flex flex-col gap-4">
        <ErrorBanner error={report.error} />
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
          <KpiCard
            label="Net savings"
            value={n ? usd(n.net_usd) : ''}
            emphasis
            loading={!n}
            detail={n ? `${usd(n.gross_usd)} gross` : undefined}
          />
          <KpiCard label="Input tokens" value={t ? compactNumber(t.prompt_tokens) : ''} loading={!t} />
          <KpiCard label="Output tokens" value={t ? compactNumber(t.completion_tokens) : ''} loading={!t} />
          <KpiCard label="Cache hit rate" value={t ? percent(t.cached_tokens, t.prompt_tokens) : ''} loading={!t} />
          <KpiCard
            label="Model calls"
            value={t ? compactNumber(t.llm_calls) : ''}
            loading={!t}
            detail={t ? `${duration(t.llm_seconds)} of model time` : undefined}
          />
        </div>
        <div className="grid gap-4 lg:grid-cols-2">
          <Card title="Tokens per day">{chart(<TokensAreaChart data={report.data?.by_day ?? []} />)}</Card>
          <Card title="Cumulative net savings">{chart(<CumulativeSavingsChart data={report.data?.by_day ?? []} />)}</Card>
          <Card title="Prefix cache">{chart(<StackedBarChart data={report.data?.by_day ?? []} />)}</Card>
          <Card title="Model time vs tool time">{chart(<TimeSplitChart data={report.data?.by_day ?? []} />)}</Card>
        </div>
        <Card title="Where the savings come from">
          {report.data ? <SavingsBreakdown net={report.data.net} /> : <Skeleton className="h-[320px]" />}
        </Card>
        <Card title="Recent jobs" flush>
          {report.data ? (
            <DataTable
              data={report.data.recent_jobs}
              columns={columns}
              rowKey={(j) => j.job_id}
              initialSort={[{ id: 'when', desc: true }]}
              empty={<div className="px-4 pb-4 text-subdued">No jobs in this period.</div>}
            />
          ) : (
            <Skeleton className="m-4 h-40" />
          )}
        </Card>
      </div>
    </Page>
  )
}
