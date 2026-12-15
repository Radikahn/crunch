import { useState } from 'react'
import { Link } from '@tanstack/react-router'
import { createColumnHelper } from '@tanstack/react-table'
import { useAdminOverview, useMe, useReport, useThreads } from '../api/queries'
import type { UserUsage } from '../api/types'
import { DayBarChart, TokensAreaChart, usdAxis } from '../components/Charts'
import { DataTable } from '../components/DataTable'
import { Avatar, Badge, Card, ErrorBanner, KpiCard, Page, SegmentedControl, Skeleton } from '../components/ui'
import { compactNumber, percent, usd } from '../lib/format'
import { SavingsBreakdown, ThreadList, UsageKpis } from './shared'

const RANGES = [
  { value: 7, label: '7 days' },
  { value: 30, label: '30 days' },
  { value: 90, label: '90 days' },
]

const col = createColumnHelper<UserUsage>()
const topUserColumns = [
  col.accessor('user', {
    header: 'User',
    cell: (c) => (
      <span className="flex items-center gap-2">
        <Avatar name={c.getValue()} size={22} />
        {c.getValue()}
      </span>
    ),
  }),
  col.accessor('total_tokens', { header: 'Tokens', cell: (c) => compactNumber(c.getValue()), meta: { align: 'right' } }),
  col.accessor('net_usd', { header: 'Net savings', cell: (c) => usd(c.getValue()), meta: { align: 'right' } }),
]

export function HomePage() {
  const { data: me } = useMe()
  const admin = !!me?.admin
  const [days, setDays] = useState(30)
  const report = useReport(admin, days)
  const overview = useAdminOverview(admin)
  const threads = useThreads(admin)
  const live = (threads.data ?? []).filter((t) => t.state !== 'idle')
  const active = live.filter((t) => ['planning', 'coding', 'awaiting_approval'].includes(t.state))
  const totals = report.data?.totals

  return (
    <Page
      title={admin ? 'Overview' : `Welcome back, ${me?.user ?? ''}`}
      subtitle={admin ? 'Everything the local model has done for the team' : 'What the local model has done for you'}
      badges={overview.data && <Badge tone={overview.data.vllm === 'ok' ? 'success' : 'critical'}>{overview.data.vllm === 'ok' ? 'Model online' : 'Model offline'}</Badge>}
      actions={<SegmentedControl label="Date range" value={days} options={RANGES} onChange={setDays} />}
    >
      <div className="flex flex-col gap-4">
        <ErrorBanner error={report.error} />
        <UsageKpis
          usage={totals}
          net={report.data?.net}
          loading={report.isPending}
          extra={
            admin ? (
              <KpiCard
                label="Active now"
                value={overview.data ? `${active.length} threads` : ''}
                loading={overview.isPending}
                detail={overview.data ? `${overview.data.users_active} of ${overview.data.users.length} engineers online` : undefined}
              />
            ) : undefined
          }
        />

        <div className="grid gap-4 lg:grid-cols-3">
          <Card title="Tokens per day" className="lg:col-span-2">
            {report.data ? <TokensAreaChart data={report.data.by_day} /> : <Skeleton className="h-[260px]" />}
          </Card>
          <Card
            title={admin ? 'Live threads' : 'My threads'}
            actions={<Link to="/threads" className="text-[13px] text-accent-strong hover:underline">View all</Link>}
            flush
          >
            {threads.isPending ? (
              <div className="space-y-2 p-4">
                {[0, 1, 2].map((i) => <Skeleton key={i} className="h-10" />)}
              </div>
            ) : (
              <ThreadList threads={live.slice(0, 6)} showOwner={admin} />
            )}
          </Card>
        </div>

        <div className="grid gap-4 lg:grid-cols-3">
          <Card title="Net savings per day" className={admin ? 'lg:col-span-2' : 'lg:col-span-3'}>
            {report.data ? (
              <DayBarChart data={report.data.by_day} dataKey="net_usd" label="Net savings" format={usd} axisFormat={usdAxis} />
            ) : (
              <Skeleton className="h-[240px]" />
            )}
          </Card>
          {admin && (
            <Card
              title="Top users"
              actions={<Link to="/users" className="text-[13px] text-accent-strong hover:underline">All users</Link>}
              flush
            >
              {report.data ? (
                <DataTable data={report.data.by_user.slice(0, 5)} columns={topUserColumns} rowKey={(r) => r.user} />
              ) : (
                <Skeleton className="m-4 h-40" />
              )}
            </Card>
          )}
        </div>
        <Card title="Where the savings come from">
          {report.data ? <SavingsBreakdown net={report.data.net} /> : <Skeleton className="h-[320px]" />}
        </Card>
        {totals && (
          <p className="text-xs text-subdued">
            Gross savings price the local model's {compactNumber(totals.prompt_tokens)} input and{' '}
            {compactNumber(totals.completion_tokens)} output tokens at the Claude list price configured on the gateway.{' '}
            {percent(totals.cached_tokens, totals.prompt_tokens)} of input was served from the prefix cache and is priced
            at the Claude cache-read rate.
          </p>
        )}
      </div>
    </Page>
  )
}
