import type { EntryOf, ToolCall, TraceEntry } from '../api/types'

export interface CallItem {
  call: ToolCall
  result?: EntryOf<'tool_result'>
}

export type TimelineItem =
  | { kind: 'assistant'; key: number; entry: EntryOf<'assistant'>; calls: CallItem[] }
  | { kind: Exclude<TraceEntry['kind'], 'assistant' | 'tool_result'>; key: number; entry: TraceEntry }

const KNOWN = new Set(['task', 'state', 'planner', 'assistant', 'tool_result', 'nudge', 'plan', 'result', 'error', 'compaction'])

/** Orders entries by seq, nests each tool_result under its call, and drops unknown kinds. */
export function buildTimeline(entries: TraceEntry[]): TimelineItem[] {
  const items: TimelineItem[] = []
  const byCallId = new Map<string, CallItem>()
  for (const entry of [...entries].sort((a, b) => a.seq - b.seq)) {
    if (!KNOWN.has(entry.kind)) continue
    if (entry.kind === 'assistant') {
      const calls = (entry.tool_calls ?? []).map((call) => ({ call }))
      for (const c of calls) byCallId.set(c.call.id, c)
      items.push({ kind: 'assistant', key: entry.seq, entry, calls })
    } else if (entry.kind === 'tool_result') {
      const owner = byCallId.get(entry.tool_call_id)
      if (owner) owner.result = entry
    } else {
      items.push({ kind: entry.kind, key: entry.seq, entry } as TimelineItem)
    }
  }
  return items
}

export type TimelineFilter = 'all' | 'model' | 'tools' | 'claude'

export function filterTimeline(items: TimelineItem[], filter: TimelineFilter): TimelineItem[] {
  switch (filter) {
    case 'all':
      return items
    case 'model':
      return items.filter((i) => i.kind === 'assistant' || i.kind === 'plan' || i.kind === 'result' || i.kind === 'error')
    case 'tools':
      return items.filter((i) => i.kind === 'assistant' && i.calls.length > 0)
    case 'claude':
      return items.filter((i) => i.kind === 'task' || i.kind === 'planner')
  }
}

export function parseArgs(raw: string): Record<string, unknown> {
  try {
    const v = JSON.parse(raw)
    return v && typeof v === 'object' ? (v as Record<string, unknown>) : { value: v }
  } catch {
    return { raw }
  }
}

/** One-line description of a tool call: the path, pattern or command it acts on. */
export function callSummary(call: ToolCall): string {
  const a = parseArgs(call.arguments)
  const pick = (k: string) => (typeof a[k] === 'string' || typeof a[k] === 'number' ? String(a[k]) : '')
  let s = ''
  switch (call.name) {
    case 'run':
      s = pick('command')
      break
    case 'search':
      s = `${pick('pattern')}${a.path && a.path !== '.' ? `  in ${pick('path')}` : ''}${a.glob ? `  (${pick('glob')})` : ''}`
      break
    case 'install_runtime':
      s = a.project ? 'project runtimes' : `${pick('tool')} ${pick('version')}`.trim()
      break
    case 'read_file':
      s = pick('path') + (a.start_line ? `:${pick('start_line')}-${pick('end_line')}` : '')
      break
    case 'submit_plan':
    case 'finish':
      s = ''
      break
    default:
      s = pick('path')
  }
  return s.length > 120 ? `${s.slice(0, 117)}…` : s
}

export function languageFor(path: string): string {
  const ext = path.split('.').pop()?.toLowerCase() ?? ''
  const map: Record<string, string> = {
    py: 'python', ts: 'tsx', tsx: 'tsx', js: 'jsx', jsx: 'jsx', mjs: 'jsx', json: 'json', md: 'markdown',
    yml: 'yaml', yaml: 'yaml', sh: 'bash', bash: 'bash', go: 'go', rs: 'rust', css: 'css', html: 'markup',
    sql: 'sql', toml: 'toml', java: 'java', kt: 'kotlin', swift: 'swift', c: 'c', h: 'c', cpp: 'cpp',
  }
  return map[ext] ?? 'text'
}
