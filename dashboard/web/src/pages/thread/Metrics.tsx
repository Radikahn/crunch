import { useMemo, useState } from 'react'
import { Check, Copy } from 'lucide-react'
import type { JobSummary, Thread, TraceEntry, Usage } from '../../api/types'
import { Sparkline } from '../../components/Charts'
import { Avatar, Card } from '../../components/ui'
import { compactNumber, dateTime, duration, percent, relativeTime, tokensPerSecond, usd } from '../../lib/format'

function Row({ label, value, sub }: { label: string; value: React.ReactNode; sub?: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-1.5">
      <span className="text-subdued">{label}</span>
      <span className="tabular text-right font-[550]">
        {value}
        {sub && <span className="ml-1 font-normal text-subdued">{sub}</span>}
      </span>
    </div>
  )
}

export function TokensCard({ usage, entries }: { usage: Usage; entries: TraceEntry[] }) {
  const perTurn = useMemo(
    () => entries.flatMap((e) => (e.kind === 'assistant' ? [e.usage.completion_tokens] : [])),
    [entries],
  )
  return (
    <Card title="Tokens">
      <div className="mb-3">
        <div className="text-[13px] text-subdued">Local work at Claude prices</div>
        <div className="tabular text-2xl font-semibold tracking-[-0.02em] text-accent-strong">{usd(usage.est_savings_usd)}</div>
      </div>
      <div className="divide-y divide-border">
        <Row label="Input" value={compactNumber(usage.prompt_tokens)} />
        <Row label="Cached input" value={compactNumber(usage.cached_tokens)} sub={percent(usage.cached_tokens, usage.prompt_tokens)} />
        <Row label="Output" value={compactNumber(usage.completion_tokens)} />
        <Row label="Total" value={compactNumber(usage.total_tokens)} />
        <Row label="Model calls" value={usage.llm_calls} />
        <Row label="Tool calls" value={usage.tool_calls} />
        <Row label="Speed" value={`${Math.round(tokensPerSecond(usage))} tok/s`} />
        <Row label="Model time" value={duration(usage.llm_seconds)} />
        <Row label="Tool time" value={duration(usage.tool_seconds)} />
      </div>
      {perTurn.length > 1 && (
        <div className="mt-3">
          <div className="mb-1 text-xs text-subdued">Output tokens per turn</div>
          <Sparkline values={perTurn} />
        </div>
      )}
    </Card>
  )
}

export function PhaseCard({ job }: { job: JobSummary }) {
  const rows: [string, (u: Usage) => string][] = [
    ['Input', (u) => compactNumber(u.prompt_tokens)],
    ['Output', (u) => compactNumber(u.completion_tokens)],
    ['Model calls', (u) => String(u.llm_calls)],
    ['Tool calls', (u) => String(u.tool_calls)],
    ['At Claude prices', (u) => usd(u.est_savings_usd)],
  ]
  return (
    <Card title="By phase" flush>
      <table className="w-full text-[13px]">
        <thead>
          <tr className="border-b border-border text-xs text-subdued">
            <th className="px-4 py-2 text-left font-[550]" scope="col"><span className="sr-only">Metric</span></th>
            <th className="px-4 py-2 text-right font-[550]" scope="col">Plan</th>
            <th className="px-4 py-2 text-right font-[550]" scope="col">Code</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([label, f]) => (
            <tr key={label} className="border-b border-border last:border-0">
              <th scope="row" className="px-4 py-1.5 text-left font-normal text-subdued">{label}</th>
              <td className="tabular px-4 py-1.5 text-right">{f(job.usage.plan)}</td>
              <td className="tabular px-4 py-1.5 text-right">{f(job.usage.code)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  )
}

function CopyId({ value }: { value: string }) {
  const [done, setDone] = useState(false)
  return (
    <button
      type="button"
      onClick={() => {
        navigator.clipboard?.writeText(value).then(() => {
          setDone(true)
          setTimeout(() => setDone(false), 1200)
        })
      }}
      className="inline-flex min-w-0 items-center gap-1 rounded-md font-mono text-xs text-subdued hover:text-text"
      title="Copy"
    >
      <span className="truncate">{value.slice(0, 12)}…</span>
      {done ? <Check size={12} /> : <Copy size={12} />}
    </button>
  )
}

export function DetailsCard({ thread, job }: { thread: Thread; job: JobSummary | null }) {
  return (
    <Card title="Details">
      <div className="divide-y divide-border">
        <Row label="Owner" value={<span className="inline-flex items-center gap-1.5"><Avatar name={thread.owner} size={20} />{thread.owner}</span>} />
        {job && <Row label="Started" value={<span title={dateTime(job.created)}>{relativeTime(job.created)}</span>} />}
        {job && <Row label="Updated" value={<span title={dateTime(job.updated)}>{relativeTime(job.updated)}</span>} />}
        <Row label="Sandbox idle" value={duration(thread.idle_seconds)} />
        {job && <Row label="Job" value={<CopyId value={job.job_id} />} />}
        <Row label="Session" value={<CopyId value={thread.session_id} />} />
      </div>
    </Card>
  )
}
