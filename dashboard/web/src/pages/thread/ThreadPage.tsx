import { useEffect } from 'react'
import { useNavigate, useParams, useSearch } from '@tanstack/react-router'
import { useQueryClient } from '@tanstack/react-query'
import { MessageSquareDashed } from 'lucide-react'
import { isGone, useMe, useThread } from '../../api/queries'
import { useJobStream } from '../../api/useJobStream'
import { Badge, Banner, Card, EmptyState, ErrorBanner, Page, SegmentedControl, Skeleton, StateBadge, Tabs, stateLabel } from '../../components/ui'
import { basename } from '../../lib/format'
import type { ThreadSearch } from '../../router'
import { Changes } from './Changes'
import { DetailsCard, PhaseCard, TokensCard } from './Metrics'
import { PlanView, ResultView, Timeline } from './Timeline'

const ACTIVE = new Set(['planning', 'coding'])

export function ThreadPage() {
  const { sessionId } = useParams({ strict: false }) as { sessionId: string }
  const search = useSearch({ strict: false }) as ThreadSearch
  const navigate = useNavigate()
  const qc = useQueryClient()
  const { data: me } = useMe()
  const thread = useThread(sessionId)
  // Closed or reaped while we were watching: keep the last snapshot on screen, but stop talking to it.
  const gone = isGone(thread.error)
  const jobs = thread.data?.jobs ?? []
  const jobId = search.job && jobs.some((j) => j.job_id === search.job) ? search.job : jobs[jobs.length - 1]?.job_id
  const stream = useJobStream(jobId, !gone)
  const job = stream.job?.job_id === jobId ? stream.job : (jobs.find((j) => j.job_id === jobId) ?? null)
  const tab = search.tab ?? 'timeline'
  const set = (patch: Partial<ThreadSearch>) =>
    navigate({ to: '/threads/$sessionId', params: { sessionId }, search: { ...search, ...patch }, replace: true })

  // State changes on the stream: refresh the thread (job list, diff) right away instead of waiting for the poll.
  useEffect(() => {
    if (!stream.job) return
    qc.invalidateQueries({ queryKey: ['thread', sessionId] })
    qc.invalidateQueries({ queryKey: ['diff', sessionId] })
  }, [stream.job?.state, stream.job?.next_seq, qc, sessionId]) // eslint-disable-line react-hooks/exhaustive-deps

  // The stream says the job is gone: check the thread now rather than on the next poll.
  useEffect(() => {
    if (stream.ended) qc.invalidateQueries({ queryKey: ['thread', sessionId] })
  }, [stream.ended, qc, sessionId])

  if (thread.isPending)
    return (
      <Page title={<Skeleton className="h-7 w-64" />} back={{ to: '/threads', label: 'Back to threads' }}>
        <Skeleton className="h-[480px]" />
      </Page>
    )
  if (!thread.data)
    return (
      <Page title="Thread" back={{ to: '/threads', label: 'Back to threads' }}>
        {gone ? (
          <Banner tone="warning" title="This thread is gone">
            Its sandbox was closed or reaped after going idle, or it belongs to someone else.
          </Banner>
        ) : (
          <ErrorBanner error={thread.error} />
        )}
      </Page>
    )

  const t = thread.data
  const state = gone ? 'closed' : (job?.state ?? t.state)
  const active = ACTIVE.has(state)
  const notice = gone ? (
    <Banner tone="warning" title="This thread has closed">
      Its sandbox was closed or reaped after going idle. What it showed last is kept below; it no longer updates.
    </Banner>
  ) : (
    thread.error ? <ErrorBanner error={thread.error} /> : null
  )
  return (
    <Page
      title={basename(t.label)}
      subtitle={<span className="font-mono text-xs">{t.label}</span>}
      back={{ to: '/threads', label: 'Back to threads' }}
      badges={
        <>
          <StateBadge state={state} />
          {me?.admin && t.owner !== me.user && <Badge>{t.owner}</Badge>}
          {stream.live && active && <Badge tone="accent" dot>Live</Badge>}
        </>
      }
      actions={
        jobs.length > 1 && (
          <SegmentedControl
            label="Job"
            value={jobId ?? ''}
            onChange={(id) => set({ job: id })}
            options={jobs.map((j, i) => ({ value: j.job_id, label: `Job ${i + 1} · ${stateLabel(j.state)}` }))}
          />
        )
      }
    >
      {notice && <div className="mb-4">{notice}</div>}
      {!job ? (
        <Card>
          {gone ? (
            <EmptyState icon={<MessageSquareDashed size={22} />} title="No jobs ran in this thread" />
          ) : (
            <EmptyState icon={<MessageSquareDashed size={22} />} title="No jobs in this thread yet">
              The sandbox is open. A job appears here as soon as Claude delegates work to it.
            </EmptyState>
          )}
        </Card>
      ) : (
        <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_320px]">
          <Card flush className="min-w-0">
            <Tabs
              value={tab}
              onChange={(id) => set({ tab: id })}
              tabs={[
                { id: 'timeline', label: 'Timeline' },
                { id: 'changes', label: 'Changes' },
                { id: 'plan', label: 'Plan and result' },
                { id: 'task', label: 'Task' },
              ]}
            />
            {tab === 'timeline' && <Timeline entries={stream.entries} live={stream.live} active={active} />}
            {tab === 'changes' && <Changes sessionId={sessionId} closed={gone} />}
            {tab === 'plan' && (
              <div className="space-y-5 p-4">
                {job.error && <Banner tone="critical" title="The job failed">{job.error}</Banner>}
                <section>
                  <h3 className="mb-2 text-sm font-semibold">Plan</h3>
                  {job.plan ? <PlanView plan={job.plan} /> : <p className="text-subdued">No plan yet.</p>}
                </section>
                <section>
                  <h3 className="mb-2 text-sm font-semibold">Result</h3>
                  {job.result ? <ResultView result={job.result} /> : <p className="text-subdued">Not finished yet.</p>}
                </section>
              </div>
            )}
            {tab === 'task' && (
              <div className="whitespace-pre-wrap break-words p-4 text-[13px] leading-5">{job.task}</div>
            )}
          </Card>
          <div className="flex min-w-0 flex-col gap-4">
            <TokensCard usage={job.usage.total} entries={stream.entries} />
            <PhaseCard job={job} />
            <DetailsCard thread={t} job={job} />
          </div>
        </div>
      )}
    </Page>
  )
}
