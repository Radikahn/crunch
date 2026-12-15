import { Link } from '@tanstack/react-router'
import { Inbox } from 'lucide-react'
import type { NetReport, Outcome, Thread, Usage } from '../api/types'
import { Avatar, Badge, cx, EmptyState, KpiCard, StateBadge } from '../components/ui'
import { basename, compactNumber, percent, relativeTime, usd } from '../lib/format'

export function UsageKpis({ usage, net, loading, extra }: { usage?: Usage; net?: NetReport; loading: boolean; extra?: React.ReactNode }) {
  const u = usage
  return (
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <KpiCard label="Net savings" value={net ? usd(net.net_usd) : ''} emphasis loading={loading}
        detail={net ? `${usd(net.gross_usd)} gross before Claude and infra costs` : undefined} />
      <KpiCard label="Tokens processed" value={u ? compactNumber(u.total_tokens) : ''} loading={loading}
        detail={u ? `${compactNumber(u.prompt_tokens)} in · ${compactNumber(u.completion_tokens)} out` : undefined} />
      <KpiCard label="Cache hit rate" value={u ? percent(u.cached_tokens, u.prompt_tokens) : ''} loading={loading}
        detail={u ? `${compactNumber(u.cached_tokens)} cached input tokens` : undefined} />
      {extra ?? (
        <KpiCard label="Model calls" value={u ? compactNumber(u.llm_calls) : ''} loading={loading}
          detail={u ? `${compactNumber(u.tool_calls)} tool calls` : undefined} />
      )}
    </div>
  )
}

const OUTCOME: Record<Outcome, { tone: 'success' | 'warning' | 'critical'; label: string }> = {
  accepted: { tone: 'success', label: 'Accepted' },
  redone: { tone: 'warning', label: 'Redone' },
  abandoned: { tone: 'critical', label: 'Abandoned' },
}

export function OutcomeBadge({ outcome }: { outcome: Outcome | null }) {
  if (!outcome) return <span className="text-subdued">Not recorded</span>
  return <Badge tone={OUTCOME[outcome].tone}>{OUTCOME[outcome].label}</Badge>
}

function Line({ label, detail, value, sign, total }: { label: string; detail?: string; value: number; sign?: '−' | '×'; total?: boolean }) {
  return (
    <div className={cx('flex items-baseline justify-between gap-3 py-2', total && 'border-t border-border font-semibold')}>
      <div className="min-w-0">
        <div className={cx(total ? 'text-[15px]' : 'text-[13px]')}>{label}</div>
        {detail && <div className="text-xs text-subdued">{detail}</div>}
      </div>
      <div className={cx('tabular shrink-0', total ? 'text-lg text-accent-strong' : 'text-[13px]')}>
        {sign === '×' ? `× ${value}` : `${sign ? `${sign} ` : ''}${usd(value)}`}
      </div>
    </div>
  )
}

/** How gross "same tokens on Claude" becomes net savings, step by step. */
export function SavingsBreakdown({ net }: { net: NetReport }) {
  const o = net.orchestrator
  const settled = net.jobs_settled
  const known = settled - net.outcomes.unknown
  return (
    <div className="flex flex-col">
      <Line label="Local tokens at Claude prices" detail="Cache hits priced as Claude cache reads" value={net.gross_usd} />
      <Line label="Failed, cancelled, redone or abandoned jobs" detail="Their tokens bought nothing" value={net.wasted_usd} sign="−" />
      <Line
        label="Counterfactual factor"
        detail={net.counterfactual_factor === 1 ? 'Not measured yet: assumes Claude would use the same tokens. Run crunch benchmark.' : 'Claude-alone cost per local token, from the benchmark'}
        value={net.counterfactual_factor}
        sign="×"
      />
      <Line label="Claude work avoided" value={net.avoided_usd} />
      <Line
        label="GPU server"
        detail={net.infra_monthly_usd ? `${usd(net.infra_monthly_usd)}/month${net.infra_share < 1 ? `, ${percent(net.infra_share, 1)} share by model time` : ''}` : 'Not configured (CRUNCH_INFRA_MONTHLY_USD)'}
        value={net.infra_usd}
        sign="−"
      />
      <Line label="Net savings" value={net.net_usd} total />
      <div className="mt-2 text-xs text-subdued">
        Claude orchestration, for reference (not subtracted): {usd(net.orchestrator_usd)} over {compactNumber(o.turns)} turns on {o.jobs} of {settled} jobs
      </div>
      <div className="mt-3 flex flex-wrap gap-2 text-xs text-subdued">
        <Badge tone="success">{net.outcomes.accepted} accepted</Badge>
        <Badge tone="warning">{net.outcomes.redone} redone</Badge>
        <Badge tone="critical">{net.outcomes.abandoned} abandoned</Badge>
        <Badge>{net.outcomes.unknown} not recorded</Badge>
        <span className="self-center">
          {known ? `${percent(net.outcomes.accepted, known)} acceptance · ` : ''}
          {settled ? `${(net.revisions / settled).toFixed(1)} revisions per job` : ''}
        </span>
      </div>
    </div>
  )
}

export function ThreadList({ threads, showOwner, empty }: { threads: Thread[]; showOwner: boolean; empty?: string }) {
  if (!threads.length)
    return (
      <EmptyState icon={<Inbox size={22} />} title={empty ?? 'Nothing running right now'}>
        Threads appear here when Claude hands work to crunch with crunch_delegate.
      </EmptyState>
    )
  return (
    <ul className="divide-y divide-border">
      {threads.map((t) => (
        <li key={t.session_id}>
          <Link
            to="/threads/$sessionId"
            params={{ sessionId: t.session_id }}
            className="flex items-center gap-3 px-4 py-2.5 transition hover:bg-surface-hover"
          >
            {showOwner && <Avatar name={t.owner} size={28} />}
            <div className="min-w-0 flex-1">
              <div className="truncate font-[550]">{basename(t.label)}</div>
              <div className="truncate text-xs text-subdued">
                {showOwner ? `${t.owner} · ` : ''}
                {relativeTime(Math.max(t.last_used, ...t.jobs.map((j) => j.updated)))}
              </div>
            </div>
            <div className="hidden text-right text-xs text-subdued tabular sm:block">
              {compactNumber(t.usage.total_tokens)} tokens
            </div>
            <StateBadge state={t.state} />
          </Link>
        </li>
      ))}
    </ul>
  )
}
