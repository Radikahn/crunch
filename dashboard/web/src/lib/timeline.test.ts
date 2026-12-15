import { describe, expect, it } from 'vitest'
import type { TraceEntry } from '../api/types'
import { buildTimeline, callSummary, filterTimeline } from './timeline'

const usage = { prompt_tokens: 10, completion_tokens: 5, cached_tokens: 2 }
const ENTRIES: TraceEntry[] = [
  { seq: 3, ts: 3, phase: 'plan', kind: 'tool_result', tool_call_id: 'c1', name: 'read_file', output: 'x', truncated: false, duration_ms: 4 },
  { seq: 0, ts: 0, phase: 'plan', kind: 'task', text: 'do it' },
  { seq: 1, ts: 1, phase: 'plan', kind: 'state', state: 'planning' },
  {
    seq: 2, ts: 2, phase: 'plan', kind: 'assistant', text: 'looking', usage, latency_ms: 9, finish_reason: 'tool_calls',
    tool_calls: [
      { id: 'c1', name: 'read_file', arguments: '{"path":"a.py"}' },
      { id: 'c2', name: 'search', arguments: '{"pattern":"foo","path":"src"}' },
    ],
  },
  { seq: 4, ts: 4, phase: 'plan', kind: 'tool_result', tool_call_id: 'c2', name: 'search', output: 'y', truncated: true, duration_ms: 1 },
  { seq: 5, ts: 5, phase: 'plan', kind: 'planner', action: 'approve', text: 'ok' },
  { seq: 6, ts: 6, phase: 'plan', kind: 'mystery' } as unknown as TraceEntry,
]

describe('buildTimeline', () => {
  const items = buildTimeline(ENTRIES)
  it('orders by seq, nests tool results under calls, drops unknown kinds', () => {
    expect(items.map((i) => i.kind)).toEqual(['task', 'state', 'assistant', 'planner'])
    const a = items[2]
    if (a.kind !== 'assistant') throw new Error('expected assistant')
    expect(a.calls.map((c) => c.result?.output)).toEqual(['x', 'y'])
  })
  it('filters', () => {
    expect(filterTimeline(items, 'claude').map((i) => i.kind)).toEqual(['task', 'planner'])
    expect(filterTimeline(items, 'tools').map((i) => i.kind)).toEqual(['assistant'])
  })
  it('summarises calls', () => {
    expect(callSummary({ id: '', name: 'search', arguments: '{"pattern":"foo","path":"src"}' })).toBe('foo  in src')
    expect(callSummary({ id: '', name: 'run', arguments: '{"command":"pytest -q"}' })).toBe('pytest -q')
    expect(callSummary({ id: '', name: 'read_file', arguments: 'not json' })).toBe('')
  })
})
