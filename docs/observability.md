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
- Gross savings (`est_savings_usd`) = `((prompt_tokens - cached_tokens) * CRUNCH_PRICE_IN_PER_MTOK + cached_tokens *
  CRUNCH_PRICE_CACHE_READ_PER_MTOK + completion_tokens * CRUNCH_PRICE_OUT_PER_MTOK) / 1e6`: what the same tokens
  would cost on the Claude model the team would otherwise use, with prefix-cache hits priced as Claude cache reads.
- Net savings: see [Net savings](#net-savings) below. This is the number to report.

## Net savings

Gross savings answer "what would these exact tokens cost on Claude?". Net savings answer "what did delegating
actually save?":

```
avoided = (gross - wasted) * CRUNCH_COUNTERFACTUAL_FACTOR
net     = avoided - infra
```

| Term | What | Source |
|---|---|---|
| `gross` | local tokens at Claude prices | gateway, every model call |
| `wasted` | gross of jobs whose work was thrown away: outcome `redone` or `abandoned`, or `failed`/`cancelled` with no outcome recorded | `crunch_finish` outcome + job state |
| counterfactual factor | Claude-alone cost / local tokens at Claude prices, for the same tasks | `crunch benchmark` (default 1.0 = unmeasured) |
| `orchestrator` | Claude's own tokens briefing, reviewing and revising each job, priced with cache reads and writes. Reported for reference, **not subtracted**: the metric is how much consumption is removed from sessions | bridge, from Claude Code transcripts |
| `infra` | `CRUNCH_INFRA_MONTHLY_USD` prorated over the window; one user's report gets their share by model time | gateway setting |

**Orchestrator tokens.** On every `crunch_wait`, `crunch_respond`, `crunch_revise` and `crunch_finish`, the bridge
reads the Claude Code session transcript (`~/.claude/projects/*/<session>.jsonl`) and sums the usage of the turns
attributed to the job: from the turn that called `crunch_delegate` to `crunch_finish`. Turns while several jobs are
open go to the job referenced most recently, so no turn counts twice. Planning with the user before delegating is
not counted, since Claude does that either way. Only counts are sent (`PUT /v1/jobs/{id}/orchestrator-usage`, which
replaces the job's totals, so retries are safe). Jobs without `crunch_finish` stop accruing at the last crunch call.

**Counterfactual factor.** `crunch benchmark tasks.json` runs each task twice in fresh worktrees: Claude alone
(`claude -p` with the crunch tools disallowed) and Claude + crunch. A check command decides pass/fail. Over the
tasks both arms passed it reports:
- `counterfactual_factor` = Claude-alone cost / the crunch arm's local tokens at Claude prices. Set
  `CRUNCH_COUNTERFACTUAL_FACTOR` to it.
- `direct_savings_usd` = Claude-alone cost − the crunch arm's Claude cost. The most direct evidence; it needs no
  factor at all.
- pass rate per arm, so quality differences are visible too.

See `scripts/benchmark/tasks.example.json`. Use 20–30 tasks that look like the team's real work, `--repeat 2` or
more, and pin `--model` to the model engineers use. Results go to `bench-results/runs.jsonl` and `summary.json`.

**Caveats to state in a report.** Orchestrator coverage is shown as "on N of M jobs": older jobs and jobs run from
other clients have none. Rows recorded before vLLM ran with `--enable-prompt-tokens-details` have
`cached_tokens = 0`, so their gross is overstated. Outcomes depend on Claude calling `crunch_finish` honestly;
the dashboard shows how many are "not recorded".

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
 "net": {"gross_usd", "wasted_usd", "counterfactual_factor", "avoided_usd", "orchestrator": Orchestrator,
         "orchestrator_usd", "infra_monthly_usd", "infra_share", "infra_usd", "net_usd",
         "outcomes": {"accepted","redone","abandoned","unknown"}, "revisions", "jobs_settled"},
 "by_day": [{"day": "2026-12-14", …Usage fields, "avoided_usd", "orchestrator_usd", "infra_usd", "net_usd"}],
 "by_user": [{"user": "alice", "jobs": 3, …Usage fields, "avoided_usd", "orchestrator_usd", "net_usd"}],
 "recent_jobs": [{"job_id","user","session_id","label","created","finished","state","revisions","outcome",
                  …Usage fields, "orchestrator": Orchestrator|null, "avoided_usd", "net_usd"}]}
```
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
| `PUT /v1/jobs/{job_id}/orchestrator-usage` | owner | body `{"input_tokens","cache_write_tokens","cache_read_tokens","output_tokens","turns"}` replaces the job's totals |
| `PUT /v1/jobs/{job_id}/outcome` | owner | body `{"outcome": "accepted|redone|abandoned"}` |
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
