# Observability: traces, token metrics, `crunch watch`, dashboard

Goal: let engineers watch what the local model is doing in their threads (live), and let admins see every
thread, token usage, cost and estimated savings across all users.

Terms: a **thread** is a gateway session (one per git worktree, `label` = worktree path) plus its jobs.

## Decisions
- Engineers see only their own threads. **Admins** (listed under `admins:` in `keys.yaml`) can see every
  user's threads. Every admin view of another user's job is logged by the gateway (`admin X viewed job Y of Z`).
- Full model conversation (assistant text, tool calls, tool output truncated to 4000 chars) is exposed
  live, **in memory only**. It is gone when the session closes or the gateway restarts.
- Only **counts** are persisted: a SQLite ledger (`CRUNCH_METRICS_DB`, docker volume `crunch-metrics`).
  No prompt, task or output text is ever written to it.
- Local work at Claude prices (`est_savings_usd`) = `((prompt_tokens - cached_tokens) * CRUNCH_PRICE_IN_PER_MTOK +
  cached_tokens * CRUNCH_PRICE_CACHE_READ_PER_MTOK + completion_tokens * CRUNCH_PRICE_OUT_PER_MTOK) / 1e6`: what the
  local model's tokens would cost on Claude. It is a live volume measure, **not savings**: an inefficient local
  model would score higher. The dashboard labels it "At Claude prices".
- Net savings: see [Net savings](#net-savings) below. This is the number to report.

## Net savings

Crunch does not try to replace Claude: Claude still plans with the engineer and reviews the result. The question is
how much Claude spend each change no longer needs. So Claude's tokens are split by what they were for, and only the
parts that exist *because* of delegating are subtracted:

```
avoided  = CRUNCH_AVOIDED_BASE_USD + CRUNCH_AVOIDED_USD_PER_LINE * lines changed      (accepted jobs only)
overhead = Claude's mechanics + rework on the job
net      = avoided - overhead - infra
```

| Term | What | Source |
|---|---|---|
| `avoided` | What Claude alone would have spent implementing the change that was **kept**: a calibrated cost per change plus per changed line (added + deleted, from the diff at `crunch_finish`). Jobs that were redone, abandoned or never finished avoid nothing | `crunch benchmark` fits the two numbers; line counts from the bridge |
| `mechanics` | Claude turns that only operate crunch: delegate, wait/poll, respond to plan questions, finish, git and worktree housekeeping, starting the driver subagent | bridge, from Claude Code transcripts |
| `rework` | Claude turns spent on code after delegating: revision rounds, edits Claude made itself, anything after a revise until finish | same |
| `review` (`process_usd`) | Claude's look at the plan, the tests and the result: the turn that reads each one, anything it reads or runs to judge it, and its answer. Claude would review its own code too, so it is process cost: **reported, not subtracted** | same |
| `spec` (`process_usd`) | The output tokens of the turn that hands the job over (the `crunch_delegate` call, or the prompt of a `crunch-driver` subagent): the spec, which is the design written down once. Process, **not subtracted**. The rest of that turn (re-reading the context, the call itself) is mechanics, and a driver passing the spec on by reference costs almost nothing | same |
| `unsplit` | Claude cost recorded by older bridges without the split. Counted as overhead (the conservative choice) | same |
| `infra` | `CRUNCH_INFRA_MONTHLY_USD` prorated over the window; one user's report gets their share by model time | gateway setting |

Planning with the engineer before delegating is not counted at all: Claude does it either way, and it is the work
crunch wants Claude spending on.

**Why lines of the accepted change, not local tokens.** Avoided cost has to describe the outcome, not the effort.
Local tokens × factor rewards a model that loops, re-reads files or needs three check rounds; the size of the change
that was kept does not. It also makes `redone` jobs worth zero without a separate "wasted" term.

**Calibration.** `crunch benchmark tasks.json` runs each task in an isolated repo (only the base commit's history,
so the answer can't leak) for each arm: Claude alone (`claude -p` with crunch disallowed) and one or more crunch
arms. Every transcript is split at the planning boundary: the first edit for Claude alone, the first
`crunch_delegate` or driver hand-off for crunch arms. Planning is compared separately (it should be about equal),
and the post-planning spend is what delegating replaces. Over the tasks Claude alone passed, a non-negative
least-squares fit of `post-planning cost ≈ base + per_line × lines changed` gives `CRUNCH_AVOIDED_BASE_USD` and
`CRUNCH_AVOIDED_USD_PER_LINE`. Per crunch arm it reports:
- `direct_savings_usd` = Claude-alone post-planning cost − the crunch arm's post-planning cost. The most direct
  evidence; no model involved.
- `net_savings_usd` = Claude-alone implementation − crunch overhead (mechanics + rework), the same formula the
  gateway uses, so the two can be compared.
- the planning delta, the calibration error, and pass rate per arm.

`--arms-config arms.json` sets per-arm environment and `claude` arguments (plugin dir, MCP config, gateway URL), so
two crunch versions can be compared side by side. See `scripts/benchmark/tasks.example.json`. Use 20–30 tasks that
look like the team's real work, `--repeat 2` or more, and pin `--model` to the model engineers use.

While uncalibrated (both settings 0) the gateway falls back to the legacy estimate: `(gross − wasted) ×
CRUNCH_COUNTERFACTUAL_FACTOR`, with `wasted` = gross of jobs whose outcome is `redone`/`abandoned` or that
failed/were cancelled with no outcome. The report says which `method` it used.

**Orchestrator tokens.** On every `crunch_wait`, `crunch_respond`, `crunch_revise` and `crunch_finish`, the bridge
reads the Claude Code transcripts (`~/.claude/projects/*/<session>.jsonl` and the session's
`subagents/*.jsonl`) and classifies each turn attributed to the job, from `crunch_delegate` to `crunch_finish`.
Turns while several jobs are open go to the job referenced most recently, so no turn counts twice. In the main
session, the turn that starts a `crunch-driver` subagent is mechanics and the turn that reads its report is review;
the driver's own turns are classified like any other. Only counts are sent (`PUT /v1/jobs/{id}/orchestrator-usage`
with `parts`: mechanics, review, rework and spec; it replaces the job's totals, so retries are safe). Jobs without `crunch_finish` stop accruing at
the last crunch call.

**What keeps overhead low.** Every Claude turn re-reads the whole context, so overhead is mostly turns × context
size. The crunch-driver subagent runs mechanics and review in a small fresh context instead of the planning
session's. The gateway runs the job's checks before accepting `finish` and sends failures back to the local model
itself (up to `max_check_rounds`), restores the tests Claude approved before every check run, and auto-approves
plans with no questions that stay inside the job's scope. The bridge creates and removes worktrees and commits
accepted work, and caps the diff and command output it returns to Claude.

**Caveats to state in a report.** Orchestrator coverage is shown as "on N of M jobs": older jobs and jobs run from
other clients have none. Accepted jobs from older bridges have no line counts and avoid only the base
(`accepted_without_stats`). Outcomes depend on the driver calling `crunch_finish` honestly; the dashboard shows how
many are "not recorded". The calibration is only as good as the benchmark tasks: re-run it when the team's work, the
Claude model or the local model changes.

## Components
| Path | What |
|---|---|
| `server/gateway` | records trace + usage per job, admin role, observability endpoints, SQLite ledger |
| `bridge` | `crunch watch`: Textual TUI (threads list, live timeline, metrics) |
| `dashboard/api` | FastAPI BFF: login with a crunch key, cookie session, proxies the gateway; serves the built web app |
| `dashboard/web` | Vite + React + TanStack Router/Query/Table web app (Polaris-like look, pink accent, light/dark) |
| `dashboard/docker-compose.yml` | runs the dashboard next to the gateway on the GPU host; `demo` profile adds a demo gateway |
| `server/gateway/crunch_gateway/demo.py` | demo gateway: the real app with a scripted model, in-memory sandboxes and 30 days of seeded usage |

## Gateway API additions (contract)

All routes take `Authorization: Bearer <crunch key>`. Resources of other users return `404` unless the
caller is an admin (then allowed, and logged). Admin-only routes return `403` for non-admins.

### Shapes

`Usage`
```json
{"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "total_tokens": 0,
 "llm_calls": 0, "tool_calls": 0, "llm_seconds": 0.0, "tool_seconds": 0.0, "est_savings_usd": 0.0}
```
`cached_tokens` comes from vLLM `usage.prompt_tokens_details.cached_tokens` (0 when absent).

`JobUsage` = `{"total": Usage, "plan": Usage, "code": Usage}`

`JobSummary`
```json
{"job_id": "…", "session_id": "…", "owner": "alice", "label": "/path/to/worktree",
 "state": "planning|awaiting_approval|coding|done|failed|cancelled", "phase": "plan|code",
 "task": "<full task text>", "plan": {…}|null, "result": {…}|null, "error": "…"|null,
 "created": 1765700000.0, "updated": 1765700000.0, "next_seq": 42, "usage": JobUsage}
```

`Thread`
```json
{"session_id": "…", "owner": "alice", "label": "/path/to/worktree", "created": 0.0, "last_used": 0.0,
 "idle_seconds": 12, "state": "<latest job state or 'idle'>", "active_job_id": "…"|null,
 "jobs": [JobSummary, …] /* oldest first */, "usage": Usage /* sum over jobs */}
```

`TraceEntry` (common fields + kind-specific fields)
```json
{"seq": 0, "ts": 1765700000.0, "phase": "plan|code", "kind": "…", …}
```
| kind | extra fields |
|---|---|
| `task` | `text` |
| `state` | `state` |
| `planner` | `action` (`approve` \| `replan` \| `revise`), `text` (Claude's message to the model) |
| `assistant` | `text` (may be empty), `tool_calls`: `[{"id","name","arguments"}]` (`arguments` = raw JSON string), `usage`: `{"prompt_tokens","completion_tokens","cached_tokens"}`, `latency_ms`, `finish_reason` |
| `tool_result` | `tool_call_id`, `name`, `output` (≤4000 chars), `truncated` (bool), `duration_ms` |
| `nudge` | `text` (the "continue using tools" message) |
| `plan` | `plan` (the submitted plan object) |
| `result` | `result` (the finish payload) |
| `error` | `text` |
| `compaction` | `elided` (number of tool outputs elided) |

`Orchestrator` (Claude's own usage, Anthropic's shape)
```json
{"input_tokens": 0, "cache_write_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "turns": 0, "jobs": 0,
 "cost_usd": 0.0}
```

`UsageReport`
```json
{"days": 30, "totals": Usage,
 "net": {"method": "calibrated|legacy", "avoided_base_usd", "avoided_usd_per_line", "counterfactual_factor",
         "gross_usd", "wasted_usd", "avoided_usd", "overhead_usd", "process_usd", "mechanics_usd", "rework_usd",
         "unsplit_usd", "orchestrator": Orchestrator, "orchestrator_usd", "infra_monthly_usd", "infra_share",
         "infra_usd", "net_usd", "lines_accepted", "accepted_without_stats",
         "outcomes": {"accepted","redone","abandoned","unknown"}, "revisions", "check_rounds", "auto_approved",
         "jobs_settled"},
 "by_day": [{"day": "2026-12-14", …Usage fields, …Money, "infra_usd"}],
 "by_user": [{"user": "alice", "jobs": 3, …Usage fields, …Money}],
 "recent_jobs": [{"job_id","user","session_id","label","created","finished","state","revisions","outcome",
                  …Usage fields, "orchestrator": Orchestrator|null, "parts": {"mechanics","review","rework","spec"}|null,
                  "files_changed", "lines_added", "lines_deleted", "check_rounds", "checks_passed", "auto_approved",
                  "avoided_usd", "overhead_usd", "process_usd", "net_usd"}]}
```
`Money` = `"avoided_usd", "overhead_usd", "process_usd", "mechanics_usd", "rework_usd", "unsplit_usd",
"orchestrator_usd", "net_usd"`. Savings and Claude costs are bucketed by the day the job was created.
Per-user and per-job `net_usd` exclude infra (it is not per job).
`by_day` covers every day in the window (zero-filled), oldest first. `recent_jobs` newest first, max 100.
`llm_seconds`/`tool_seconds` are included; `tool_calls` per day comes from the ledger.

### Routes
| Method + path | Who | Returns |
|---|---|---|
| `GET /v1/me` | any | adds `"admin": bool` to the existing body |
| `GET /v1/threads?all=false` | any; `all=true` admin only | `{"threads": [Thread]}` newest activity first |
| `GET /v1/threads/{session_id}` | owner or admin | `Thread` |
| `GET /v1/threads/{session_id}/diff` | owner or admin | `text/plain` unified diff of the sandbox vs. last sync |
| `GET /v1/threads/{session_id}/file?path=` | owner or admin | `{"path","content"}` (text, ≤1 MB, 400 on binary/invalid path) |
| `GET /v1/jobs/{job_id}/trace?since=0&limit=1000` | owner or admin | `{"job_id","state","next_seq","usage": JobUsage,"entries":[TraceEntry]}` |
| `GET /v1/jobs/{job_id}/stream?since=0` | owner or admin | SSE (below) |
| `GET /v1/usage?days=30` | any | `UsageReport` for the caller only |
| `GET /v1/admin/usage?days=30&user=` | admin | `UsageReport` across all users (optionally one user) |
| `PUT /v1/jobs/{job_id}/orchestrator-usage` | owner | body `{"input_tokens","cache_write_tokens","cache_read_tokens","output_tokens","turns","parts"?: {"mechanics"\|"review"\|"rework"\|"spec": counts}}` replaces the job's totals |
| `PUT /v1/jobs/{job_id}/outcome` | owner | body `{"outcome": "accepted|redone|abandoned","files_changed"?,"lines_added"?,"lines_deleted"?}` |
| `GET /v1/admin/overview` | admin | `{"vllm":"ok|down","users":[names],"users_active":n,"sessions":n,"jobs_by_state":{state:n},"live_usage":Usage}` |

SSE stream (`text/event-stream`): first replays entries with `seq >= since`, then pushes new ones.
```
event: entry
data: <TraceEntry JSON>

event: job
data: <JobSummary JSON>        (sent after every state change and after every assistant turn)

: ping                         (every 15 s)
```
The stream stays open (a finished job can be revised) until the client disconnects or the job is removed
(then `event: end`).

## Dashboard API (`dashboard/api`, browser-facing, same origin as the web app)
Auth: `POST /api/login {"key": "crk-…"}` validates the key against gateway `/v1/me`, keeps the key
server-side, sets an httpOnly `SameSite=Lax` cookie `crunch_dash`. The key never reaches browser JS.

| Route | Proxies |
|---|---|
| `POST /api/login`, `POST /api/logout`, `GET /api/me` | `/v1/me` → `{"user","admin"}` |
| `GET /api/health` | `/health` |
| `GET /api/threads?all=` | `/v1/threads` |
| `GET /api/threads/{sid}`, `/diff`, `/file?path=` | same under `/v1/threads` |
| `GET /api/jobs/{id}/trace`, `GET /api/jobs/{id}/stream` | same under `/v1/jobs` (SSE passthrough) |
| `GET /api/usage?days=` | `/v1/usage` |
| `GET /api/admin/usage?days=&user=`, `GET /api/admin/overview` | `/v1/admin/*` |
