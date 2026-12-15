// Shapes from docs/observability.md. Keep in sync with the gateway.

export type JobState = 'planning' | 'awaiting_approval' | 'coding' | 'done' | 'failed' | 'cancelled'
export type ThreadState = JobState | 'idle'
export type Phase = 'plan' | 'code'

export interface Usage {
  prompt_tokens: number
  completion_tokens: number
  cached_tokens: number
  total_tokens: number
  llm_calls: number
  tool_calls: number
  llm_seconds: number
  tool_seconds: number
  est_savings_usd: number
}

export interface JobUsage {
  total: Usage
  plan: Usage
  code: Usage
}

/** The model sometimes sends list fields as a single string. */
export type ListField = string | string[] | null | undefined

export interface Plan {
  understanding?: string
  approach?: string
  files_to_change?: ListField
  questions?: ListField
  risks?: ListField
  [key: string]: unknown
}

export interface Result {
  summary?: string
  files_changed?: ListField
  commands_run?: ListField
  open_issues?: ListField
  [key: string]: unknown
}

export interface JobSummary {
  job_id: string
  session_id: string
  owner: string
  label: string
  state: JobState
  phase: Phase
  task: string
  plan: Plan | null
  result: Result | null
  error: string | null
  created: number
  updated: number
  next_seq: number
  usage: JobUsage
}

export interface Thread {
  session_id: string
  owner: string
  label: string
  created: number
  last_used: number
  idle_seconds: number
  state: ThreadState
  active_job_id: string | null
  jobs: JobSummary[]
  usage: Usage
}

export interface ToolCall {
  id: string
  name: string
  arguments: string
}

interface EntryBase {
  seq: number
  ts: number
  phase: Phase
}

export type TraceEntry =
  | (EntryBase & { kind: 'task'; text: string })
  | (EntryBase & { kind: 'state'; state: JobState })
  | (EntryBase & { kind: 'planner'; action: 'approve' | 'replan' | 'revise'; text: string })
  | (EntryBase & {
      kind: 'assistant'
      text: string
      tool_calls: ToolCall[]
      usage: { prompt_tokens: number; completion_tokens: number; cached_tokens: number }
      latency_ms: number
      finish_reason: string | null
    })
  | (EntryBase & {
      kind: 'tool_result'
      tool_call_id: string
      name: string
      output: string
      truncated: boolean
      duration_ms: number
    })
  | (EntryBase & { kind: 'nudge'; text: string })
  | (EntryBase & { kind: 'plan'; plan: Plan })
  | (EntryBase & { kind: 'result'; result: Result })
  | (EntryBase & { kind: 'error'; text: string })
  | (EntryBase & { kind: 'compaction'; elided: number })

export type EntryOf<K extends TraceEntry['kind']> = Extract<TraceEntry, { kind: K }>

/** Money after the counterfactual factor, failed work, Claude's own tokens and infra. See docs/observability.md. */
export interface NetMoney {
  avoided_usd: number
  orchestrator_usd: number
  net_usd: number
}

export interface DayUsage extends Usage, NetMoney {
  day: string
  infra_usd: number
}

export interface UserUsage extends Usage, NetMoney {
  user: string
  jobs: number
}

export interface OrchestratorUsage {
  input_tokens: number
  cache_write_tokens: number
  cache_read_tokens: number
  output_tokens: number
  turns: number
  jobs: number
  cost_usd: number
}

export type Outcome = 'accepted' | 'redone' | 'abandoned'

export interface LedgerJob extends Usage {
  job_id: string
  user: string
  session_id: string
  label: string
  created: number
  finished: number | null
  state: string
  revisions: number
  outcome: Outcome | null
  orchestrator: OrchestratorUsage | null
  avoided_usd: number
  net_usd: number
}

export interface NetReport {
  gross_usd: number
  wasted_usd: number
  counterfactual_factor: number
  avoided_usd: number
  orchestrator: OrchestratorUsage
  orchestrator_usd: number
  infra_monthly_usd: number
  infra_share: number
  infra_usd: number
  net_usd: number
  outcomes: Record<Outcome | 'unknown', number>
  revisions: number
  jobs_settled: number
}

export interface UsageReport {
  days: number
  totals: Usage
  net: NetReport
  by_day: DayUsage[]
  by_user: UserUsage[]
  recent_jobs: LedgerJob[]
}

export interface Overview {
  vllm: 'ok' | 'down'
  users: string[]
  users_active: number
  sessions: number
  jobs_by_state: Partial<Record<JobState, number>>
  live_usage: Usage
}

export interface Me {
  user: string
  admin: boolean
}

export interface FileView {
  path: string
  content: string
}
