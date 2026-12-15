# crunch

Claude plans, reviews and tests; a locally hosted coding model writes the code. The point is to save Claude subscription tokens.

```
Engineer's machine                                   GPU server (LAN, one Blackwell)
┌───────────────────────────────────┐                ┌──────────────────────────────────────────┐
│ Claude Code + crunch skill        │                │ gateway (FastAPI, :8080)                 │
│   │ MCP (stdio)                   │   HTTP +       │  • per-user keys, per-user LLM slots     │
│   ▼                               │   user key     │  • agent loop for the local model        │
│ crunch bridge ── sync worktree ───┼───────────────▶│  • one sandbox container per session ──┐ │
│   ▲            ◀── patch ─────────┼────────────────│                                        │ │
│   └ applies patch to git worktree │                │ vLLM (GPU 0) ◀── cache_salt per user   │ │
└───────────────────────────────────┘                │ sandbox: /workspace + /opt/runtimes ◀──┘ │
                                                     │   (per-user runtime volume)              │
                                                     └──────────────────────────────────────────┘
```

**Flow** (once crunch is enabled, see [Turning crunch on](#turning-crunch-on)): Claude plans with the engineer: the design, the test cases the change must pass, the check commands, and the files it may touch. It then hands the spec to a `crunch-driver` subagent, which runs the job in a small, fresh context so the planning conversation isn't re-read on every poll. The bridge creates a git worktree (under `.crunch/<slug>`, branch `crunch/<slug>`) and uploads it to a private sandbox. The local model writes the tests first; the driver reviews them, and once approved they are locked. The model then writes the code; it can install runtimes and dependencies and run checks in its sandbox. The gateway won't accept the result until the checks pass (it sends failures back to the model itself, a few rounds at most). The bridge applies the result as a patch, the driver reviews the diff, sends feedback with `crunch_revise` if needed, and records the outcome; accepted work is committed on the task branch. Claude spends its tokens on planning and review; the code is written locally.

## Repo layout

| Path | What |
|---|---|
| `server/docker-compose.yml` | vLLM + gateway; `sandbox` image build |
| `server/gateway/` | FastAPI gateway: auth, LLM proxy, sessions, sandboxes, agent loop |
| `server/sandbox/` | Sandbox image (mise, uv, ripgrep, ctags, git, build tools) |
| `server/scripts/` | `deploy.sh`, `add-user.sh`, `logs.sh` |
| `prompts/` | Local model's system and phase prompts (mounted live, so edits take effect without a rebuild) |
| `bridge/` | `crunch` CLI + MCP server for Claude Code |
| `skill/crunch/SKILL.md` | Claude Code skill: the orchestration workflow |
| `skill/agents/crunch-driver.md` | Claude Code subagent that runs one job (delegate, review, revise, finish) in a fresh context |
| `updater/` | Update server container: serves the client files, `install.sh`/`install.ps1` and `crunch upgrade` |
| `scripts/install-client.sh` | One-shot setup for an engineer |
| `scripts/smoke_test.py` | Live end-to-end and isolation checks |
| `dashboard/` | Web dashboard (FastAPI + TanStack): live threads for engineers; org-wide usage, cost and savings for admins |
| `docs/observability.md` | Traces, token accounting, net savings, admin role, and the API the dashboard and `crunch watch` use |
| `scripts/benchmark/` | Example tasks for `crunch benchmark` (paired Claude-alone vs crunch runs that measure real savings) |

## Server setup (once)

Requires Docker with the NVIDIA Container Toolkit (already installed).

```bash
# on the server (its SSH key needs read access to the repo)
git clone git@github.com:Radikahn/crunch.git ~/crunch
cd ~/crunch/server
cp .env.example .env            # set CACHE_SALT_SECRET; GPU_ID picks the card
./scripts/add-user.sh alice     # prints alice's key; repeat per engineer
docker compose --profile build build sandbox
docker compose up -d            # first boot downloads the model (~31 GB); watch with `docker compose logs -f vllm`
```

Later updates: push to `main`, then run `CRUNCH_HOST=you@gpu-box ./server/scripts/deploy.sh` from your laptop. It copies `main` to the server with rsync (the server keeps plain files, no git checkout) and rebuilds the sandbox, gateway and update server, plus the dashboard if `dashboard/.env` exists. Its `.env` files and `keys.yaml` are left alone. If the server is only reachable through another machine, add `CRUNCH_JUMP=you@that-machine`. You can add users without a restart, because the gateway re-reads `keys.yaml`.

Verify with two users' keys:
```bash
uv run --with httpx scripts/smoke_test.py --url http://gpu-box:8080 --key-a crk-... --key-b crk-...
```

### Model and sizing
The default is `Qwen/Qwen4-35B-A3B-FP8`, served with the `vllm/vllm-openai:qwen4` image. It is a thinking model (`REASONING_EFFORT`, default `high`) with native tool calling and multi-token prediction. The weights take about 40 GB. vLLM gets 95% of the card, and the rest goes to an NVFP4 KV cache, which is about 3.6x smaller than BF16. That leaves room for 16 concurrent sequences at 256k context. To swap models, change `MODEL`, plus `TOOL_CALL_PARSER`/`REASONING_PARSER`, in `.env`. Only GPU `GPU_ID` is used; the other card stays free.

**Shared queue.** Every user shares one model. The gateway holds at most `MAX_NUM_SEQS` requests on the GPU and queues the rest. When a slot frees, the waiting user who was served least recently goes next. `MAX_LLM_CONCURRENCY_PER_USER` caps how many slots one user can hold while others are waiting. Idle slots are never reserved. `GET /health` reports `llm_in_flight` and `llm_queued`.

## Engineer setup

Run the update server once (`cd updater && docker compose up -d --build`, see [updater/README.md](updater/README.md); `server/scripts/deploy.sh` also deploys it). Then each engineer installs with one command, using the machine and port the updater listens on (default 8090) and their key.

macOS / Linux (needs `uv`, `git`, `curl`, `claude`):

```bash
curl -fsSL http://gpu-box:8090/install.sh | CRUNCH_KEY=crk-yourkey bash
```

Windows, from PowerShell (needs `uv`, `git`, `claude`):

```powershell
$env:CRUNCH_KEY='crk-yourkey'; irm http://gpu-box:8090/install.ps1 | iex
```

The gateway URL defaults to the same machine on port 8080; override with `CRUNCH_URL=http://other:8080`. Installing from a git checkout still works: `./scripts/install-client.sh http://gpu-box:8080 crk-yourkey` (or `scripts\install-client.ps1`), but then `crunch upgrade` does not apply.

Either script installs the `crunch` CLI with `uv tool`, registers the MCP server in Claude Code (both CLI and desktop) at user scope, links the skill into `~/.claude/skills/crunch` (a directory junction on Windows, so no admin rights are needed), links the `crunch-driver` subagent into `~/.claude/agents/`, and adds a SessionStart hook to `~/.claude/settings.json`. Restart Claude Code afterwards. `crunch doctor` checks your connection and key.

### Updating

Use `crunch upgrade` to check for and install updates from an update server. Set `update_url` in `~/.config/crunch/config.toml` or the environment variable `CRUNCH_UPDATE_URL` to point at the update server. Use `crunch upgrade --check` to see if an update is available without installing.

### Shell completions

The installer adds tab completion for your shell (from `$SHELL`): commands, flags and their values. To add it yourself, or for another shell, run `crunch completions --install` (or `crunch completions zsh|bash|fish --install`). It writes to:

| Shell | File | Notes |
|---|---|---|
| zsh | `~/.zfunc/_crunch` | `~/.zfunc` must be on `$fpath` before `compinit`; the command prints the line to add if your `.zshrc` lacks it |
| bash | `~/.local/share/bash-completion/completions/crunch` | Loaded by bash-completion 2; without it, `source` the file from `~/.bashrc` |
| fish | `~/.config/fish/completions/crunch.fish` | Loaded automatically |

`crunch completions <shell>` prints the script instead, e.g. `crunch completions fish | source` to try it. The scripts are generated from the CLI itself, and `crunch upgrade` rewrites installed ones so they stay current. Run `crunch --help`, or `crunch <command> --help`, for every command with examples.

**Windows notes.** Only the client runs on Windows; the server stays on Linux. Credentials are in `%USERPROFILE%\.config\crunch\config.toml`. If git checks files out with CRLF (`core.autocrlf=true`, the Git for Windows default), the bridge uploads them as LF, so the model sees the repo's real line endings. `git apply` writes CRLF again when the changes come back. File modes come from git's index, so executable scripts stay executable in the sandbox.

### Turning crunch on

Crunch is **off by default**. Claude writes code itself unless you opt in, in either of two ways:

- **Per repo:** run `crunch enable` in the repository. Every new Claude Code session there uses crunch for implementation work, including in its worktrees. The flag is a file in the repo's `.git` dir (`crunch-enabled`), so it stays on your machine and is never committed. `crunch disable` turns it off and `crunch status` shows the current state.
- **Per session:** ask Claude to use crunch, e.g. "use crunch for this". It applies for that session only.

- **Worktrees:** the installer asks whether crunch should always work in a new git worktree. If not, it works in the branch your Claude session is already on. Change it any time: `crunch worktree on|off` for this repo, `crunch worktree default` to fall back to the global setting, `crunch worktree off --all-repos` for the global default, `crunch worktree` to show it. Or tell Claude "don't use a new worktree for this project".

The hook (`crunch hook session-start`) checks the flag when a session starts and, only if the repo is enabled, tells Claude so. If you enable a repo in the middle of a session, ask Claude to use crunch or start a new session.

## Context collection

While a session is **hot**, meaning a job is running or the session was used in the last `CRUNCH_CONTEXT_IDLE_SECONDS` (15 min by default), the bridge copies reference material from your machine into the sandbox's `/context`. This is separate from `/workspace` and never part of the patch. It includes:

- the repo's git history (bundle, cloned to `/context/history/repo.git`)
- gitignored non-dependency files of the worktree
- installed dependencies (`.venv` site-packages, `node_modules`, Go modules)
- optionally, sibling repos and extra roots

The sandbox builds a tree-sitter definitions and references index over `/workspace` and `/context` (`crunch-index`). The model reads it with `search_context`, `read_context`, `find_definition` and `find_references`. It can also call `request_context(paths, symbols, query)`: the gateway relays the request to your bridge, which answers from the allowlisted roots only. Requests need Claude Code to be open; otherwise the tool says the bridge is offline. When the session goes **cold**, `/context` is deleted and collection starts over on the next delegate, revise or exec.

Configure collection in `~/.config/crunch/config.toml`:
```toml
[context]
enabled  = true      # false disables collection and requests
history  = true
ignored  = true
deps     = true
siblings = false     # every git repo next to the main checkout; opt-in
roots    = ["~/code/shared-lib"]   # extra allowlisted roots
deny     = ["*.sql", "fixtures/customers/*"]   # added to the built-in denylist
```
Nothing leaves the machine if it matches the built-in denylist: `.env*`, keys and certificates (`*.pem`, `*.key`, `id_rsa*`…), `*credentials*`, `*secret*`, `.netrc`/`.npmrc`/`.pypirc`, terraform state, and anything under `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.azure`, `gcloud` or `.git`. Binary files and files over 2 MB (10 MB for explicit requests) are skipped.

### Watching the local model: `crunch watch`

```bash
crunch watch                 # pick a thread; preselects the worktree you're in
crunch watch .crunch/shop-api-x   # a worktree path, session id or job id
crunch watch --all           # admins: every user's threads
crunch watch --raw           # JSON lines on stdout, for piping
```

It shows the model's messages, tool calls with their output, edits as diffs, and Claude's approvals and revisions,
live, next to the job's token metrics (input, output, cached, speed, cost at Claude prices) per phase.
Keys: `↑/↓` + `enter` pick a thread, `j` next job, `a` all users (admins), `space` pause, `e` expand output,
`d` diff, `/` filter, `q` quit.

The same view, plus usage charts, is in the web dashboard: see [`dashboard/README.md`](dashboard/README.md).

## Isolation between users

Context must never cross between users. Each layer enforces this:

- **Auth:** every request maps a key to one user. Sessions and jobs belong to their creator, and any other user gets `404`, as if the ID didn't exist.
- **Sandboxes:** each session gets its own container. Its `/workspace` is in the container's own filesystem and is destroyed when the session closes or sits idle past `SESSION_TTL_SECONDS` (2h by default). Installed runtimes live in a per-user volume `crunch-rt-<user>`, never shared. Collected context lives in the container's own `/context`, never in that volume, and is wiped when the session goes cold. Sandboxes sit on a network where container-to-container traffic is disabled, and they have no Docker socket.
- **Model:** the agent loop builds each job's conversation only from that job's own messages. vLLM's prefix cache is salted per user (`cache_salt`, HMAC of the user name), so users can't share cache entries or probe each other through cache timing. The gateway sets the salt and the model name, overriding anything the client sends.
- **Nothing persisted:** sessions, jobs and their traces live only in gateway memory. Prompts are not logged. A gateway restart removes leftover sandbox containers.
- **Usage ledger (counts only):** a SQLite file (`crunch-metrics` volume) records token counts, durations, job state and worktree labels per user, for the usage dashboard. It never contains prompts, tasks, tool output or code.
- **Admins (the one exception):** users listed under `admins:` in `keys.yaml` can *read* every user's live threads, traces, diffs and usage (in `crunch watch --all` and the dashboard). They cannot act on other users' jobs. Every admin view of another user's data is logged by the gateway (`admin X viewed … of Y`, never the content).
- **Tested:** `server/gateway/tests` (unit tests with fakes) and `scripts/smoke_test.py` (live).

## Development

```bash
cd server/gateway && uv run pytest -q
cd bridge && uv run pytest -q
cd dashboard/api && uv run pytest -q
cd dashboard/web && npm test

# Demo gateway (real gateway code, scripted model, no GPU): keys crk-demo-alice (admin), crk-demo-bob
cd server/gateway && uv run uvicorn crunch_gateway.demo:app --port 8080
```

## Known limits / next steps
- Gateway state is in memory: restarting it cancels in-flight jobs. The bridge's job map is in `~/.cache/crunch/jobs.json`.
- Don't edit files the model is working on while a job runs, or the patch may not apply cleanly. If that happens, the bridge applies what it can, writes `.rej` files, and saves the full patch.
- Untested on real hardware so far: vLLM flags and the Docker sandbox path need a first run on the server (`smoke_test.py`).
