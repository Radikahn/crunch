import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  ArrowDown,
  Bot,
  ChevronRight,
  Code,
  FilePen,
  FileText,
  FolderTree,
  Info,
  Package,
  Search,
  Terminal,
  Trash2,
  Wrench,
} from 'lucide-react'
import type { EntryOf, Plan, Result, TraceEntry } from '../../api/types'
import { CodeBlock, Output } from '../../components/CodeBlock'
import { Badge, Banner, Button, cx, EmptyState, SegmentedControl, stateLabel } from '../../components/ui'
import { asList, clock, compactNumber, duration } from '../../lib/format'
import {
  buildTimeline,
  callSummary,
  filterTimeline,
  languageFor,
  parseArgs,
  type CallItem,
  type TimelineFilter,
  type TimelineItem,
} from '../../lib/timeline'

const TOOL_ICON: Record<string, typeof FileText> = {
  read_file: FileText,
  search: Search,
  run: Terminal,
  edit_file: FilePen,
  write_file: FilePen,
  list_files: FolderTree,
  delete_file: Trash2,
  install_runtime: Package,
  check_runtimes: Package,
  symbols: Code,
}

function Who({ name, tone, time, children }: { name: string; tone: 'model' | 'claude'; time: number; children?: ReactNode }) {
  return (
    <div className="mb-1.5 flex flex-wrap items-center gap-2">
      <span
        className={cx(
          'grid size-6 place-items-center rounded-full',
          tone === 'model' ? 'bg-accent-subtle text-accent-strong' : 'bg-info-bg text-info-text',
        )}
      >
        {tone === 'model' ? <Bot size={14} /> : <span className="text-[10px] font-bold">C</span>}
      </span>
      <span className="font-semibold">{name}</span>
      <span className="tabular text-xs text-subdued">{clock(time)}</span>
      {children}
    </div>
  )
}

function Prose({ text, clampLines }: { text: string; clampLines?: number }) {
  const [open, setOpen] = useState(false)
  const long = clampLines !== undefined && text.split('\n').length > clampLines
  return (
    <div>
      <div
        className="whitespace-pre-wrap break-words text-[13px] leading-5"
        style={long && !open ? { maxHeight: clampLines! * 20, overflow: 'hidden', maskImage: 'linear-gradient(#000 70%, transparent)' } : undefined}
      >
        {text}
      </div>
      {long && (
        <Button variant="plain" size="sm" className="mt-1" onClick={() => setOpen((o) => !o)}>
          {open ? 'Show less' : 'Show more'}
        </Button>
      )}
    </div>
  )
}

function EditPreview({ name, args }: { name: string; args: Record<string, unknown> }) {
  const path = typeof args.path === 'string' ? args.path : ''
  if (name === 'write_file' && typeof args.content === 'string')
    return <CodeBlock code={args.content} language={languageFor(path)} lineNumbers maxHeight={360} />
  if (name === 'edit_file' && typeof args.old_string === 'string' && typeof args.new_string === 'string') {
    const lines = [
      ...args.old_string.replace(/\n$/, '').split('\n').map((l) => ['del', l] as const),
      ...args.new_string.replace(/\n$/, '').split('\n').map((l) => ['add', l] as const),
    ]
    return (
      <pre className="max-h-[360px] overflow-auto rounded-lg bg-code py-2 font-mono text-xs leading-5">
        {lines.map(([t, l], i) => (
          <div key={i} className={cx('whitespace-pre px-3', t === 'add' ? 'bg-diff-add' : 'bg-diff-del')}>
            <span className="mr-2 select-none text-subdued">{t === 'add' ? '+' : '-'}</span>
            {l}
          </div>
        ))}
      </pre>
    )
  }
  return null
}

const ToolCallRow = memo(function ToolCallRow({ item, autoOpen }: { item: CallItem; autoOpen: boolean }) {
  const [open, setOpen] = useState(autoOpen)
  useEffect(() => {
    if (autoOpen) setOpen(true)
  }, [autoOpen])
  const { call, result } = item
  const Icon = TOOL_ICON[call.name] ?? Wrench
  const args = useMemo(() => parseArgs(call.arguments), [call.arguments])
  const failed = !!result && (/^\[exit [1-9]\d*\]/.test(result.output) || result.output.startsWith('error'))
  const isEdit = call.name === 'edit_file' || call.name === 'write_file'
  const shownArgs = isEdit ? Object.fromEntries(Object.entries(args).filter(([k]) => !['content', 'old_string', 'new_string'].includes(k))) : args
  return (
    <div className="rounded-lg border border-border">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="flex w-full min-w-0 items-center gap-2 rounded-lg px-2.5 py-1.5 text-left hover:bg-surface-hover"
      >
        <ChevronRight size={14} className={cx('shrink-0 text-subdued transition-transform', open && 'rotate-90')} />
        <Icon size={15} className="shrink-0 text-subdued" />
        <span className="shrink-0 font-mono text-xs font-semibold">{call.name}</span>
        <span className="min-w-0 flex-1 truncate font-mono text-xs text-subdued">{callSummary(call)}</span>
        {failed && <Badge tone="critical">Failed</Badge>}
        {result ? (
          <span className="tabular shrink-0 text-xs text-subdued">{duration(result.duration_ms / 1000)}</span>
        ) : (
          <span className="pulse-dot size-1.5 shrink-0 rounded-full bg-accent-strong" aria-label="Running" />
        )}
      </button>
      {open && (
        <div className="space-y-2 border-t border-border p-2.5">
          {Object.keys(shownArgs).length > 0 && <CodeBlock code={JSON.stringify(shownArgs, null, 2)} language="json" maxHeight={200} />}
          {isEdit && <EditPreview name={call.name} args={args} />}
          {result ? (
            <div>
              <div className="mb-1 text-xs text-subdued">
                Result{result.truncated ? ' (truncated to the first 4,000 characters)' : ''}
              </div>
              <Output text={result.output || '(no output)'} className={failed ? 'ring-1 ring-critical-text/30' : undefined} />
            </div>
          ) : (
            <div className="text-xs text-subdued">Waiting for the result…</div>
          )}
        </div>
      )}
    </div>
  )
})

function TokenChip({ e }: { e: EntryOf<'assistant'> }) {
  return (
    <span className="tabular rounded-md bg-surface-pressed px-1.5 py-0.5 text-[11px] text-subdued">
      in {compactNumber(e.usage.prompt_tokens)} · out {compactNumber(e.usage.completion_tokens)} · cached{' '}
      {compactNumber(e.usage.cached_tokens)} · {duration(e.latency_ms / 1000)}
    </span>
  )
}

function ListBlock({ title, items }: { title: string; items: string[] }) {
  if (!items.length) return null
  return (
    <div>
      <div className="mb-1 text-[13px] font-semibold">{title}</div>
      <ul className="list-disc space-y-0.5 pl-5 text-[13px]">
        {items.map((x, i) => (
          <li key={i} className="break-words">{x}</li>
        ))}
      </ul>
    </div>
  )
}

export function PlanView({ plan }: { plan: Plan }) {
  const files = asList(plan.files_to_change)
  return (
    <div className="space-y-3">
      {plan.understanding && (
        <div>
          <div className="mb-0.5 text-[13px] font-semibold">Understanding</div>
          <Prose text={String(plan.understanding)} />
        </div>
      )}
      {plan.approach && (
        <div>
          <div className="mb-0.5 text-[13px] font-semibold">Approach</div>
          <Prose text={String(plan.approach)} />
        </div>
      )}
      {files.length > 0 && (
        <div>
          <div className="mb-1 text-[13px] font-semibold">Files to change</div>
          <div className="flex flex-wrap gap-1.5">
            {files.map((f) => (
              <span key={f} className="rounded-md bg-surface-pressed px-1.5 py-0.5 font-mono text-xs">{f}</span>
            ))}
          </div>
        </div>
      )}
      <ListBlock title="Questions" items={asList(plan.questions)} />
      <ListBlock title="Risks" items={asList(plan.risks)} />
    </div>
  )
}

export function ResultView({ result }: { result: Result }) {
  const commands = asList(result.commands_run)
  return (
    <div className="space-y-3">
      {result.summary && <Prose text={String(result.summary)} />}
      <ListBlock title="Files changed" items={asList(result.files_changed)} />
      {commands.length > 0 && (
        <div>
          <div className="mb-1 text-[13px] font-semibold">Checks run</div>
          <Output text={commands.join('\n')} maxHeight={200} />
        </div>
      )}
      <ListBlock title="Open issues" items={asList(result.open_issues)} />
    </div>
  )
}

const PLANNER_LABEL = { approve: 'Approved the plan', replan: 'Asked to re-plan', revise: 'Requested a revision' }

const Item = memo(function Item({ item, live, latestCallId }: { item: TimelineItem; live: boolean; latestCallId?: string }) {
  if (item.kind === 'assistant') {
    const e = item.entry
    return (
      <div>
        <Who name="Local model" tone="model" time={e.ts}>
          <TokenChip e={e} />
        </Who>
        <div className="space-y-2 pl-8">
          {e.text && <Prose text={e.text} />}
          {item.calls
            .filter((c) => c.call.name !== 'submit_plan' && c.call.name !== 'finish')
            .map((c) => (
              <ToolCallRow key={c.call.id} item={c} autoOpen={live && c.call.id === latestCallId} />
            ))}
        </div>
      </div>
    )
  }
  const e = item.entry as TraceEntry
  switch (e.kind) {
    case 'task':
      return (
        <div className="rounded-xl bg-info-bg/50 p-3 ring-1 ring-info-text/15">
          <Who name="Task from Claude" tone="claude" time={e.ts} />
          <div className="pl-8">
            <Prose text={e.text} clampLines={8} />
          </div>
        </div>
      )
    case 'state':
      return (
        <div className="flex items-center gap-3 py-0.5 text-xs text-subdued" role="separator">
          <span className="h-px flex-1 bg-border" />
          <span className="tabular">
            {stateLabel(e.state)} · {clock(e.ts)}
          </span>
          <span className="h-px flex-1 bg-border" />
        </div>
      )
    case 'planner':
      return (
        <div>
          <Who name={e.auto ? 'Gateway' : 'Claude'} tone="claude" time={e.ts}>
            <Badge tone={e.action === 'approve' ? 'success' : 'warning'}>
              {e.auto ? 'Approved the plan (no questions, in scope)' : (PLANNER_LABEL[e.action] ?? e.action)}
            </Badge>
          </Who>
          {e.text && (
            <div className="pl-8">
              <Prose text={e.text} clampLines={10} />
            </div>
          )}
        </div>
      )
    case 'plan':
      return (
        <div className="ml-8 rounded-xl border border-border p-3">
          <div className="mb-2 flex items-center gap-2">
            <span className="text-sm font-semibold">Plan submitted</span>
            <Badge tone="warning">Waiting for Claude</Badge>
          </div>
          <PlanView plan={e.plan} />
        </div>
      )
    case 'result':
      return (
        <div className="ml-8 rounded-xl border border-border p-3">
          <div className="mb-2 flex items-center gap-2">
            <span className="text-sm font-semibold">Finished</span>
            <Badge tone="success">Done</Badge>
          </div>
          <ResultView result={e.result} />
        </div>
      )
    case 'error':
      return (
        <div className="ml-8">
          <Banner tone="critical" title="The job failed">{e.text}</Banner>
        </div>
      )
    case 'nudge':
      return (
        <div className="ml-8 flex items-start gap-2 text-xs text-subdued">
          <Info size={14} className="mt-0.5 shrink-0" />
          <span>The model replied without calling a tool, so the gateway nudged it: “{e.text}”</span>
        </div>
      )
    case 'verification':
      return (
        <div className="ml-8">
          <Banner
            tone={e.passed ? 'success' : 'critical'}
            title={`Planner's checks ${e.passed ? 'passed' : 'failed'} (attempt ${e.rounds})`}
          >
            {e.checks
              .filter((c) => c.exit_code !== 0)
              .map((c) => `${c.command} exited ${c.exit_code}`)
              .join('; ')}
            {e.restored_tests.length > 0 && ` Restored approved tests: ${e.restored_tests.join(', ')}.`}
            {e.out_of_scope.length > 0 && ` Outside scope: ${e.out_of_scope.join(', ')}.`}
          </Banner>
        </div>
      )
    case 'compaction':
      return (
        <div className="ml-8 flex items-start gap-2 text-xs text-subdued">
          <Info size={14} className="mt-0.5 shrink-0" />
          <span>Context was getting long: {e.elided} older tool outputs were elided from the model's context.</span>
        </div>
      )
    default:
      return null
  }
})

export function Timeline({ entries, live, active }: { entries: TraceEntry[]; live: boolean; active: boolean }) {
  const [filter, setFilter] = useState<TimelineFilter>('all')
  const items = useMemo(() => buildTimeline(entries), [entries])
  const shown = useMemo(() => filterTimeline(items, filter), [items, filter])
  const scroller = useRef<HTMLDivElement>(null)
  const [pinned, setPinned] = useState(true)

  const latestCallId = useMemo(() => {
    for (let i = items.length - 1; i >= 0; i--) {
      const it = items[i]
      if (it.kind === 'assistant' && it.calls.length) return it.calls[it.calls.length - 1].call.id
    }
    return undefined
  }, [items])

  useLayoutEffect(() => {
    const el = scroller.current
    if (el && pinned) el.scrollTop = el.scrollHeight
  }, [shown, pinned])

  const onScroll = () => {
    const el = scroller.current
    if (el) setPinned(el.scrollHeight - el.scrollTop - el.clientHeight < 48)
  }

  return (
    <div className="relative">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2.5">
        <SegmentedControl
          label="Show"
          value={filter}
          onChange={setFilter}
          options={[
            { value: 'all', label: 'All' },
            { value: 'model', label: 'Model' },
            { value: 'tools', label: 'Tools' },
            { value: 'claude', label: 'Claude' },
          ]}
        />
        <span className="tabular text-xs text-subdued">{entries.length} events</span>
      </div>
      <div
        ref={scroller}
        onScroll={onScroll}
        className="max-h-[calc(100vh-280px)] min-h-[420px] space-y-4 overflow-y-auto px-4 py-4"
        aria-live="polite"
        aria-busy={active}
      >
        {shown.length === 0 ? (
          <EmptyState title={entries.length ? 'Nothing matches this filter' : 'Waiting for the first event'}>
            {entries.length ? 'Pick another filter to see more.' : 'The model has not done anything yet.'}
          </EmptyState>
        ) : (
          shown.map((it) => <Item key={it.key} item={it} live={live && active} latestCallId={latestCallId} />)
        )}
        {live && active && (
          <div className="flex items-center gap-2 pl-8 text-xs text-subdued">
            <span className="pulse-dot size-1.5 rounded-full bg-accent-strong" /> Working…
          </div>
        )}
      </div>
      {!pinned && (
        <div className="pointer-events-none absolute inset-x-0 bottom-4 flex justify-center">
          <Button
            variant="secondary"
            size="sm"
            className="pointer-events-auto shadow-pop"
            onClick={() => {
              setPinned(true)
              scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: 'smooth' })
            }}
          >
            <ArrowDown size={14} /> Jump to latest
          </Button>
        </div>
      )}
    </div>
  )
}
