"""Paired benchmark: the same tasks done by Claude alone and by Claude + crunch, to measure real savings.

    crunch benchmark tasks.json --out bench-results [--arms-config arms.json]

Each task runs in a fresh git worktree per arm. Built-in arms:
  claude  - `claude -p` with the crunch tools disallowed: what the work costs without crunch.
  crunch  - `claude -p` told to delegate the code to crunch, orchestrating in its own session.
  crunch2 - `claude -p` told to plan and hand the spec to a crunch-driver subagent (fresh context).
An arms file can add arms or give one its own `claude` flags and environment (a plugin dir, an MCP config, a
gateway): {"crunch2": {"prompt": "crunch2", "args": ["--plugin-dir", "..."], "env": {"CRUNCH_URL": "..."}}}.
The task's check command then decides pass/fail.

Claude's usage is read from the run's session transcripts (main session and subagents), deduplicated per API
response, priced with the gateway's list prices, and split at the planning boundary: the first turn that writes
code (Claude alone) or hands the task over (crunch). Planning is Claude's work either way and isn't compared;
what comes after is. For crunch arms that part is further split into mechanics, review and rework (see
claude_usage), so the overhead of delegating is visible apart from the review Claude is there for.

The summary gives, per crunch arm, over tasks both it and Claude alone passed:
  direct savings     - Claude-alone cost minus the arm's Claude cost: the plainest measure.
  implementation     - Claude alone after planning vs the arm's overhead (mechanics + rework + other): the
                       team's net-savings definition, with planning and the first review counted as process.
and from Claude alone's runs a calibration of what implementing a change costs Claude:
  avoided = base + per_line * changed lines. Set the gateway's CRUNCH_AVOIDED_BASE_USD and
  CRUNCH_AVOIDED_USD_PER_LINE to it.

Tasks file (JSON list):
  [{"id": "pagination", "repo": "/path/to/repo", "base": "<commit>", "prompt": "Add cursor pagination to ...",
    "check": "uv run pytest -q tests/test_pagination.py", "setup": "uv sync", "isolate": true}]
With "isolate", the run's repository holds only the history up to `base`, so later commits (the answer) can't be
found with `git log --all`; the check then has to bring its hidden tests from elsewhere.
"""

import argparse
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import worktree
from .claude_usage import PARTS as JOB_PARTS
from .claude_usage import (AGENT_TOOLS, BASH_WRITES, DELEGATE_TOOL, EDIT_TOOLS, JOB_LINE, ClaudeUsage, _tool_name,
                           _tool_uses, job_turns, projects_dir)

ARMS = ("claude", "crunch", "crunch2")
CLAUDE_PROMPT = ("{prompt}\n\nWrite the code yourself. Do not use the crunch tools. When you are done, make sure the "
                 "project's tests pass. Do not ask questions: make reasonable assumptions.")
CRUNCH_PROMPT = ("Use crunch for this task: plan it, delegate the code to the local model with the crunch tools, "
                 "review and test the result, and record the outcome with crunch_finish. Work in this directory "
                 "(it is already a git worktree; do not create another one).\n\n{prompt}\n\nDo not ask questions: "
                 "make reasonable assumptions.")
CRUNCH2_PROMPT = ("Use crunch for this task: plan it, write the spec (with test cases, checks and scope), and hand it "
                  "to a crunch-driver subagent. Run the driver in the foreground and wait for its report. Work in "
                  "this directory in place: give the driver `Slug: in place` (it is already a git worktree; do not "
                  "create another one) and the commit message `{task_id}`.\n\n{prompt}\n\nDo not ask questions: "
                  "make reasonable assumptions.")
PROMPTS = {"claude": CLAUDE_PROMPT, "crunch": CRUNCH_PROMPT, "crunch2": CRUNCH2_PROMPT}
DEFAULT_ARMS: dict[str, dict] = {
    "claude": {"prompt": "claude", "args": ["--disallowedTools", "mcp__crunch"]},
    "crunch": {"prompt": "crunch"},
    "crunch2": {"prompt": "crunch2"},
}
PARTS = ("mechanics", "review", "rework", "spec", "other")


@dataclass(frozen=True)
class Prices:
    input: float = 5.0
    output: float = 25.0
    cache_read: float = 0.5
    cache_write: float = 6.25

    def claude(self, u: ClaudeUsage) -> float:
        return round((u.input_tokens * self.input + u.cache_write_tokens * self.cache_write
                      + u.cache_read_tokens * self.cache_read + u.output_tokens * self.output) / 1e6, 4)

    def local(self, prompt: int, completion: int, cached: int) -> float:
        """Local tokens at Claude rates, exactly as the gateway's est_savings_usd prices them."""
        cached = min(cached, prompt)
        return round(((prompt - cached) * self.input + cached * self.cache_read + completion * self.output) / 1e6, 4)


@dataclass
class Run:
    task: str
    arm: str
    passed: bool
    claude_cost_usd: float
    claude: dict
    local_cost_usd: float = 0.0
    local: dict = field(default_factory=dict)
    jobs: list[str] = field(default_factory=list)
    seconds: float = 0.0
    error: str | None = None
    # Split at the planning boundary (see the module docstring); parts only for crunch arms.
    planning_usd: float = 0.0
    post_usd: float = 0.0
    parts: dict = field(default_factory=dict)
    turns: dict = field(default_factory=dict)
    files_changed: int = 0
    lines_changed: int = 0
    delegating: bool = False
    # Post-planning turns taken in the main session (not a subagent), per part: what a bigger session context would
    # make more expensive (see summarize's projection).
    main_turns: dict = field(default_factory=dict)
    check_output: str = ""  # the end of the check's output, to see why a run failed


# ---- reading usage ----------------------------------------------------------

def session_files(session_id: str, base: Path | None = None) -> list[Path]:
    base = base or projects_dir()
    files = list(base.glob(f"*/{session_id}.jsonl")) + list(base.glob(f"*/{session_id}/subagents/*.jsonl"))
    return sorted(files)


def transcript_usage(files: list[Path]) -> tuple[ClaudeUsage, list[str]]:
    """All Claude usage in these transcripts (one count per API response), and the crunch job ids delegated."""
    seen: dict[str, dict] = {}
    jobs: list[str] = []
    for path in files:
        with path.open(encoding="utf-8", errors="replace") as f:
            for raw in f:
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                msg = entry.get("message") or {}
                if entry.get("type") == "assistant" and msg.get("id") and isinstance(msg.get("usage"), dict):
                    seen[f"{path}:{msg['id']}"] = msg["usage"]
                elif entry.get("type") == "user" and isinstance(msg.get("content"), list):
                    for block in msg["content"]:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            m = JOB_LINE.search(json.dumps(block.get("content")))
                            if m and m.group(1) not in jobs:
                                jobs.append(m.group(1))
    total = ClaudeUsage()
    for usage in seen.values():
        total.add(usage)
    return total, jobs


def _boundary_tools(content, delegating: bool) -> bool:
    """Whether a main-session turn crosses from planning into the work: hands it over, or starts writing code."""
    for use in _tool_uses(content):
        name = _tool_name(str(use.get("name", "")))
        inp = use.get("input") or {}
        if delegating and (name == DELEGATE_TOOL or name in AGENT_TOOLS):
            return True
        if not delegating and (name in EDIT_TOOLS or (name == "Bash" and isinstance(inp, dict)
                                                       and BASH_WRITES.search(str(inp.get("command") or "")))):
            return True
    return False


def analyze(files: list[Path], delegating: bool, prices: "Prices") -> dict[str, Any]:
    """Claude's cost in one run, split at the planning boundary, with crunch arms' post-planning parts."""
    turns: dict[str, tuple[str, dict]] = {}   # file:message id -> (timestamp of its first line, usage)
    boundary_turns: set[str] = set()
    jobs: list[str] = []
    for path in files:
        main = path.parent.name != "subagents"
        with path.open(encoding="utf-8", errors="replace") as f:
            for raw in f:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(e, dict):
                    continue
                msg = e.get("message") or {}
                if e.get("type") == "assistant" and msg.get("id"):
                    key = f"{path}:{msg['id']}"
                    ts = str(e.get("timestamp") or "")
                    if isinstance(msg.get("usage"), dict):
                        turns[key] = (turns.get(key, (ts, {}))[0] or ts, msg["usage"])
                    if main and not e.get("isSidechain") and _boundary_tools(msg.get("content"), delegating):
                        boundary_turns.add(key)
                elif e.get("type") == "user" and isinstance(msg.get("content"), list):
                    for block in msg["content"]:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            m = JOB_LINE.search(json.dumps(block.get("content")))
                            if m and m.group(1) not in jobs:
                                jobs.append(m.group(1))
    # A turn is written as several lines (text first, the tool call last) with different timestamps: the boundary
    # is where the first boundary turn starts, so that turn itself is post-planning.
    starts = [turns[k][0] for k in boundary_turns if k in turns and turns[k][0]]
    boundary = min(starts) if starts else None
    planning, post = ClaudeUsage(), ClaudeUsage()
    main_post = 0
    for key, (ts, usage) in turns.items():
        is_post = boundary is not None and ts >= boundary
        (post if is_post else planning).add(usage)
        main_post += is_post and Path(key.rsplit(":", 1)[0]).parent.name != "subagents"
    out = {"planning_usd": prices.claude(planning), "post_usd": prices.claude(post), "parts": {},
           "turns": {"planning": planning.turns, "post": post.turns}, "main_turns": {"post": main_post}}
    if delegating and boundary is not None:
        parts = {p: ClaudeUsage() for p in JOB_PARTS}
        main_parts = {p: 0 for p in JOB_PARTS}
        for job in jobs:
            for path in files:
                sub = path.parent.name == "subagents"
                with path.open(encoding="utf-8", errors="replace") as f:
                    u = job_turns(f, job, sidechain=sub)
                for p in parts:
                    parts[p].merge(u.parts[p])
                    main_parts[p] += 0 if sub else u.parts[p].turns
        costs = {p: prices.claude(u) for p, u in parts.items()}
        costs["other"] = round(max(out["post_usd"] - sum(costs.values()), 0.0), 4)  # unattributed: overhead
        out["parts"] = costs
        out["turns"] |= {p: u.turns for p, u in parts.items()}
        out["main_turns"] |= main_parts | {"other": max(main_post - sum(main_parts.values()), 0)}
    return out


def local_usage(report: dict, job_ids: list[str]) -> dict[str, int]:
    rows = [j for j in report.get("recent_jobs", []) if j["job_id"] in job_ids]
    return {k: sum(int(r.get(k, 0)) for r in rows) for k in ("prompt_tokens", "completion_tokens", "cached_tokens")}


# ---- summary ----------------------------------------------------------------

def _mean(xs: list[float]) -> float | None:
    return round(sum(xs) / len(xs), 4) if xs else None


def fit_avoided(points: list[tuple[int, float]]) -> dict[str, Any] | None:
    """Least-squares fit of cost = base + per_line * lines, both non-negative (falls back to one-parameter fits)."""
    if not points:
        return None
    n = len(points)
    xs, ys = [float(x) for x, _ in points], [y for _, y in points]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    candidates = []
    if n >= 3 and sxx > 0:
        k = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        b = my - k * mx
        if k >= 0 and b >= 0:
            candidates.append((b, k))
    sxx0 = sum(x * x for x in xs)
    if sxx0 > 0:
        candidates.append((0.0, max(sum(x * y for x, y in zip(xs, ys)) / sxx0, 0.0)))
    candidates.append((max(my, 0.0), 0.0))

    def sse(bk):
        return sum((y - bk[0] - bk[1] * x) ** 2 for x, y in zip(xs, ys))

    b, k = min(candidates, key=sse)
    sst = sum((y - my) ** 2 for y in ys)
    return {"base_usd": round(b, 4), "usd_per_line": round(k, 6), "points": n,
            "r2": round(1 - sse((b, k)) / sst, 3) if sst > 0 else None,
            "env": f"CRUNCH_AVOIDED_BASE_USD={round(b, 4)}\nCRUNCH_AVOIDED_USD_PER_LINE={round(k, 6)}"}


PROJECT_CONTEXT = 200_000  # tokens: a working session's context by the time it delegates (the team's ledger: ~250k)


def summarize(runs: list[Run], context_tokens: int = PROJECT_CONTEXT, cache_read: float = 0.5) -> dict[str, Any]:
    """Arms, paired comparisons with Claude alone, and the calibration of the gateway's avoided-cost formula.

    Benchmark sessions are small (the task prompt and a little exploration), real ones are not: every turn in the
    main session re-reads its whole context. `projected` adds `context_tokens` of cached context to each
    post-planning main-session turn (subagent turns start fresh) to show the same runs in a working session."""
    extra = context_tokens * cache_read / 1e6
    by_task: dict[str, dict[str, Run]] = {}
    for r in runs:
        by_task.setdefault(r.task, {})[r.arm] = r
    arm_names = sorted({r.arm for r in runs}, key=lambda a: (ARMS.index(a) if a in ARMS else 99, a))
    arms = {}
    for arm in arm_names:
        rs = [r for r in runs if r.arm == arm]
        ok = [r for r in rs if r.passed]
        arms[arm] = {"runs": len(rs), "passed": len(ok), "pass_rate": round(len(ok) / len(rs), 3),
                     "claude_cost_usd": round(sum(r.claude_cost_usd for r in rs), 4),
                     "local_cost_usd": round(sum(r.local_cost_usd for r in rs), 4),
                     "mean_claude_usd": _mean([r.claude_cost_usd for r in rs]),
                     "mean_planning_usd": _mean([r.planning_usd for r in rs]),
                     "mean_post_usd": _mean([r.post_usd for r in rs]),
                     "mean_parts_usd": {p: _mean([r.parts.get(p, 0.0) for r in rs]) for p in PARTS}
                     if any(r.parts for r in rs) else None,
                     "mean_seconds": _mean([r.seconds for r in rs]),
                     "mean_lines": _mean([float(r.lines_changed) for r in ok])}

    calibration = fit_avoided([(r.lines_changed, r.post_usd) for r in runs
                               if r.arm == "claude" and r.passed and r.lines_changed > 0])
    comparisons = {}
    for arm in arm_names:
        if arm == "claude":
            continue
        paired = [t for t in by_task.values() if "claude" in t and arm in t and t["claude"].passed and t[arm].passed]
        alone = sum(t["claude"].claude_cost_usd for t in paired)
        orch = sum(t[arm].claude_cost_usd for t in paired)
        local = sum(t[arm].local_cost_usd for t in paired)
        impl = sum(t["claude"].post_usd for t in paired)
        overhead = sum(t[arm].parts.get("mechanics", 0) + t[arm].parts.get("rework", 0) + t[arm].parts.get("other", 0)
                       for t in paired)
        review = sum(t[arm].parts.get("review", 0) for t in paired)
        spec = sum(t[arm].parts.get("spec", 0) for t in paired)
        plan_delta = sum(t[arm].planning_usd - t["claude"].planning_usd for t in paired)
        # The gateway prices the lines crunch delivered, so fit Claude-alone cost against this arm's line counts.
        arm_cal = fit_avoided([(t[arm].lines_changed, t["claude"].post_usd) for t in paired
                               if t[arm].lines_changed > 0])
        errors = [abs(arm_cal["base_usd"] + arm_cal["usd_per_line"] * t[arm].lines_changed
                      - t["claude"].post_usd) / t["claude"].post_usd
                  for t in paired if arm_cal and t["claude"].post_usd > 0 and t[arm].lines_changed > 0]

        def mt(r: Run, *keys: str) -> int:
            return sum(int(r.main_turns.get(k, 0)) for k in keys)

        impl_c = impl + extra * sum(mt(t["claude"], "post") for t in paired)
        overhead_c = overhead + extra * sum(mt(t[arm], "mechanics", "rework", "other") for t in paired)
        post_c = sum(t[arm].post_usd for t in paired) + extra * sum(mt(t[arm], "post") for t in paired)
        comparisons[arm] = {
            "paired_tasks": len(paired),
            "claude_alone_usd": round(alone, 4),
            "arm_claude_usd": round(orch, 4),
            "direct_savings_usd": round(alone - orch, 4),
            "direct_savings_pct": round((alone - orch) / alone, 3) if alone else None,
            "claude_alone_implementation_usd": round(impl, 4),
            "overhead_usd": round(overhead, 4),
            "review_usd": round(review, 4),
            "spec_usd": round(spec, 4),
            "net_savings_usd": round(impl - overhead, 4),
            "net_savings_pct_of_implementation": round((impl - overhead) / impl, 3) if impl else None,
            "planning_delta_usd": round(plan_delta, 4),
            "local_at_claude_rates_usd": round(local, 4),
            "legacy_counterfactual_factor": round(alone / local, 3) if local else None,
            "calibration": arm_cal,
            "calibration_mean_abs_error": round(sum(errors) / len(errors), 3) if errors else None,
            "projected": {
                "context_tokens": context_tokens,
                "claude_alone_implementation_usd": round(impl_c, 4),
                "arm_post_planning_usd": round(post_c, 4),
                "direct_post_planning_savings_usd": round(impl_c - post_c, 4),
                "overhead_usd": round(overhead_c, 4),
                "net_savings_usd": round(impl_c - overhead_c, 4),
                "net_savings_pct_of_implementation": round((impl_c - overhead_c) / impl_c, 3) if impl_c else None,
            },
        }
    legacy = comparisons.get("crunch") or next(iter(comparisons.values()), None) or {}
    # What to set on the gateway: the newest crunch arm's fit (it prices what that version delivers).
    newest = next((comparisons[a]["calibration"] for a in reversed(list(comparisons)) if comparisons[a]["calibration"]),
                  None)
    return {
        "arms": arms,
        "comparisons": comparisons,
        "calibration": newest or calibration,
        "calibration_claude_lines": calibration,
        # The first crunch arm's numbers, under the names earlier versions of this summary used.
        "paired_tasks": legacy.get("paired_tasks", 0),
        "claude_alone_usd": legacy.get("claude_alone_usd", 0.0),
        "crunch_claude_usd": legacy.get("arm_claude_usd", 0.0),
        "crunch_local_at_claude_rates_usd": legacy.get("local_at_claude_rates_usd", 0.0),
        "direct_savings_usd": legacy.get("direct_savings_usd", 0.0),
        "direct_savings_pct": legacy.get("direct_savings_pct"),
        "counterfactual_factor": legacy.get("legacy_counterfactual_factor"),
        "orchestrator_share": round(legacy["arm_claude_usd"] / legacy["claude_alone_usd"], 3)
        if legacy.get("claude_alone_usd") else None,
        "tasks": {tid: {arm: {"passed": r.passed, "claude_cost_usd": r.claude_cost_usd, "planning_usd": r.planning_usd,
                              "post_usd": r.post_usd, "parts": r.parts, "lines_changed": r.lines_changed,
                              "local_cost_usd": r.local_cost_usd} for arm, r in t.items()}
                  for tid, t in by_task.items()},
    }


# ---- running ----------------------------------------------------------------

def sh(cmd: str | list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), capture_output=True, text=True, timeout=timeout)


def make_worktree(repo: Path, base: str, dest: Path) -> None:
    if dest.exists():
        sh(["git", "worktree", "remove", "--force", str(dest)], repo, 120)
        shutil.rmtree(dest, ignore_errors=True)
    r = sh(["git", "worktree", "add", "--detach", str(dest), base], repo, 300)
    if r.returncode:
        raise RuntimeError(f"git worktree add failed: {r.stderr.strip()}")


def isolated_repo(source: Path, base: str, workdir: Path, task_id: str) -> Path:
    """A repository holding only `base` and its history (no later commits to find the answer in)."""
    dest = workdir / "repos" / task_id
    if (dest / ".git").exists() and sh(["git", "rev-parse", "HEAD"], dest, 60).stdout.strip() == base:
        return dest
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    for cmd in (["git", "init", "-q"], ["git", "fetch", "-q", "--no-tags", str(source), base],
                ["git", "checkout", "-q", "-B", "main", "FETCH_HEAD"]):
        r = sh(cmd, dest, 600)
        if r.returncode:
            raise RuntimeError(f"{' '.join(cmd)} failed: {r.stderr.strip()}")
    return dest


def run_arm(task: dict, arm: str, workdir: Path, prices: Prices, timeout: int, model: str | None,
            arm_cfg: dict | None = None) -> Run:
    cfg = arm_cfg or DEFAULT_ARMS.get(arm) or {"prompt": arm}
    kind = cfg.get("prompt", arm)
    repo = Path(task["repo"]).expanduser().resolve()
    base = task.get("base", "HEAD")
    if task.get("isolate"):
        repo, base = isolated_repo(repo, base, workdir, task["id"]), "HEAD"
    wt = workdir / "worktrees" / f"{task['id']}-{arm}"
    started = time.time()
    make_worktree(repo, base, wt)
    base_sha = worktree.head(wt)
    if task.get("setup"):
        sh(task["setup"], wt, timeout)
    prompt = PROMPTS[kind].format(prompt=task["prompt"], task_id=task["id"])
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--permission-mode", "bypassPermissions",
           *cfg.get("args", [])]
    if model:
        cmd += ["--model", model]
    env = {**os.environ, **{k: str(v) for k, v in (cfg.get("env") or {}).items()}}
    error = None
    try:
        out = subprocess.run(cmd, cwd=wt, capture_output=True, text=True, timeout=timeout, env=env,
                             stdin=subprocess.DEVNULL)
        res = json.loads(out.stdout or "{}")
        if res.get("is_error") or out.returncode:
            error = str(res.get("result") or out.stderr)[:500]
    except (subprocess.TimeoutExpired, ValueError) as e:
        res, error = {}, f"{type(e).__name__}: {e}"[:500]
    files = session_files(res["session_id"]) if res.get("session_id") else []
    usage, jobs = transcript_usage(files) if files else (ClaudeUsage(), [])
    delegating = kind != "claude"
    split = analyze(files, delegating, prices) if files else {}
    stats = worktree.diff_stats(wt, base_sha)
    check = sh(task["check"], wt, timeout)
    passed = check.returncode == 0
    run = Run(task=task["id"], arm=arm, passed=passed, claude_cost_usd=prices.claude(usage), claude=usage.as_dict(),
              jobs=jobs, seconds=round(time.time() - started, 1), error=error,
              planning_usd=split.get("planning_usd", 0.0), post_usd=split.get("post_usd", 0.0),
              parts=split.get("parts", {}), turns=split.get("turns", {}), delegating=delegating,
              files_changed=stats.files if stats else 0,
              lines_changed=(stats.added + stats.deleted) if stats else 0, main_turns=split.get("main_turns", {}),
              check_output=((check.stdout or "") + (check.stderr or ""))[-3000:])
    if delegating and jobs:
        run.local = local_usage(_gateway_report(cfg.get("env") or {}), jobs)
        run.local_cost_usd = prices.local(run.local.get("prompt_tokens", 0), run.local.get("completion_tokens", 0),
                                          run.local.get("cached_tokens", 0))
    sh(["git", "worktree", "remove", "--force", str(wt)], repo, 120)
    return run


def _gateway_report(env: dict | None = None) -> dict:
    """The arm's gateway usage report (its env may point at another gateway than the default config)."""
    import httpx

    from . import config

    env = env or {}
    url, key = env.get("CRUNCH_URL"), env.get("CRUNCH_KEY")
    if not (url and key):
        cfg = config.load()
        url, key = url or cfg.url, key or cfg.key
    r = httpx.get(f"{url}/v1/usage", params={"days": 2}, headers={"Authorization": f"Bearer {key}"}, timeout=30)
    r.raise_for_status()
    return r.json()


DESCRIPTION = ("Run the same tasks with Claude alone and with Claude + crunch, check each result, and compare what "
               "they cost. Each task runs in a fresh git worktree per arm. Results go to --out: runs.jsonl (one line "
               "per run) and summary.json.")
TASKS_FORMAT = (
    '[heading]Tasks file[/]  a JSON list:\n'
    '  [muted]\\[{"id": "pagination", "repo": "/path/to/repo", "base": "<commit>",\n'
    '    "prompt": "Add cursor pagination to ...", "check": "uv run pytest -q", "setup": "uv sync"}][/]\n\n'
    '[heading]Reading the summary[/]\n'
    '  [flag]counterfactual_factor[/]  Claude-alone cost / crunch\'s local tokens at Claude rates, over tasks\n'
    '                         both arms passed. Set the gateway\'s CRUNCH_COUNTERFACTUAL_FACTOR to it.\n'
    '  [flag]direct savings[/]         Claude-alone cost minus the crunch arm\'s Claude cost, before infra.\n'
    '  [flag]net savings[/]            Claude alone after planning minus the crunch arm\'s overhead\n'
    '                         (mechanics + rework); planning and the first review are process.\n'
    '  [flag]calibration[/]            Claude-alone cost per changed line: set the gateway\'s\n'
    '                         CRUNCH_AVOIDED_BASE_USD and CRUNCH_AVOIDED_USD_PER_LINE to it.'
)


def add_arguments(ap: argparse.ArgumentParser) -> None:
    ap.epilog = TASKS_FORMAT
    ap.add_argument("tasks", type=Path, metavar="tasks.json", help="JSON list of tasks (format below)")
    ap.add_argument("--out", type=Path, default=Path("bench-results"), metavar="DIR", help="Where results go")
    ap.add_argument("--arms", default="claude,crunch", metavar="LIST", help="Comma-separated arms to run")
    ap.add_argument("--arms-config", type=Path, metavar="FILE",
                    help="JSON: per-arm prompt kind, extra claude flags and environment (see the module docs)")
    ap.add_argument("--only", metavar="IDS", help="Comma-separated task ids to run")
    ap.add_argument("--repeat", type=int, default=1, metavar="N", help="Runs per task and arm (averages out variance)")
    ap.add_argument("--timeout", type=int, default=3600, metavar="SECS", help="Time limit per run")
    ap.add_argument("--project-context", type=int, default=PROJECT_CONTEXT, metavar="TOKENS",
                    help="Also show savings as if each session already held this much context")
    ap.add_argument("--model", help="Claude model for both arms (default: your Claude Code default)")
    ap.add_argument("--price-in", type=float, default=5.0, metavar="USD", help="$ per million input tokens")
    ap.add_argument("--price-out", type=float, default=25.0, metavar="USD", help="$ per million output tokens")
    ap.add_argument("--price-cache-read", type=float, default=0.5, metavar="USD", help="$ per million cached reads")
    ap.add_argument("--price-cache-write", type=float, default=6.25, metavar="USD", help="$ per million cache writes")
    ap.add_argument("--summarize", action="store_true", help="Only rebuild summary.json from runs.jsonl")
    ap.add_argument("--json", action="store_true", help="Print the summary as JSON (the default when piped)")
    if hasattr(ap, "meta"):
        ap.meta.complete["out"] = "dir"


def _print_run(run: Run) -> None:
    from . import ui
    from .fmt import duration

    mark = f"[ok]{ui.OK} pass[/]" if run.passed else f"[err]{ui.FAIL} fail[/]"
    line = (f"  {mark}  [muted]claude[/] ${run.claude_cost_usd:.2f} [muted](plan ${run.planning_usd:.2f}, "
            f"after ${run.post_usd:.2f})[/]  [muted]local@claude[/] ${run.local_cost_usd:.2f}"
            f"  [muted]{run.lines_changed} lines · {duration(run.seconds)}[/]")
    if run.parts:
        line += "\n         [muted]" + " · ".join(f"{p} ${v:.2f}" for p, v in run.parts.items()) + "[/]"
    ui.err().print(line)
    if run.error:
        ui.hint(ui.esc(run.error), stderr=True)


def _print_summary(summary: dict[str, Any]) -> None:
    from rich.table import Table

    from . import ui

    def pct(v):
        return "–" if v is None else f"{v * 100:.0f}%"

    t = Table(box=None, padding=(0, 2), header_style="muted")
    for col, just in (("arm", "left"), ("passed", "right"), ("claude", "right"), ("local @ claude", "right")):
        t.add_column(col, justify=just)
    for arm, a in summary["arms"].items():
        t.add_row(f"[heading]{arm}[/]", f"{a['passed']}/{a['runs']}", f"${a['claude_cost_usd']:.2f}",
                  f"${a['local_cost_usd']:.2f}")
    c = ui.out()
    c.print()
    c.print(t)
    c.print()
    rows = []
    for arm, cmp in summary.get("comparisons", {}).items():
        rows += [
            ("", f"{arm}: paired tasks", str(cmp["paired_tasks"])),
            ("", f"{arm}: direct savings", f"[brand]${cmp['direct_savings_usd']:.2f}[/] "
                                          f"[muted]({pct(cmp['direct_savings_pct'])} of Claude-alone)[/]"),
            ("", f"{arm}: net savings", f"[brand]${cmp['net_savings_usd']:.2f}[/] [muted]"
                                       f"({pct(cmp['net_savings_pct_of_implementation'])} of implementation; "
                                       f"overhead ${cmp['overhead_usd']:.2f}, review ${cmp['review_usd']:.2f}, "
                                       f"spec ${cmp.get('spec_usd', 0):.2f})[/]"),
            ("", f"{arm}: planning delta", f"${cmp['planning_delta_usd']:.2f}"),
        ]
        proj = cmp.get("projected")
        if proj:
            rows.append(("", f"{arm}: at {proj['context_tokens'] // 1000}k context",
                         f"[brand]net ${proj['net_savings_usd']:.2f}[/] [muted]"
                         f"({pct(proj['net_savings_pct_of_implementation'])} of implementation; direct after "
                         f"planning ${proj['direct_post_planning_savings_usd']:.2f})[/]"))
    cal = summary.get("calibration")
    rows.append(("", "Calibration", "–" if not cal else
                 f"[heading]${cal['base_usd']:.2f} + ${cal['usd_per_line']:.4f}/line[/] "
                 f"[muted](n={cal['points']}, r²={cal['r2']})[/]"))
    ui.rows(rows)
    c.print()


def run(args: argparse.Namespace) -> int:
    from . import ui

    args.out.mkdir(parents=True, exist_ok=True)
    runs_file = args.out / "runs.jsonl"
    if not args.summarize:
        try:
            tasks = json.loads(args.tasks.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            ui.error(f"cannot read tasks from {ui.esc(args.tasks)}: {ui.esc(e)}")
            return 1
        only = set(args.only.split(",")) if args.only else None
        arm_cfgs = dict(DEFAULT_ARMS)
        if args.arms_config:
            arm_cfgs |= json.loads(args.arms_config.read_text(encoding="utf-8"))
        arms = [a for a in args.arms.split(",") if a in arm_cfgs]
        prices = Prices(args.price_in, args.price_out, args.price_cache_read, args.price_cache_write)
        for task in tasks:
            if only and task["id"] not in only:
                continue
            for i in range(args.repeat):
                for arm in arms:
                    label = f"{task['id']}" + (f" #{i + 1}" if args.repeat > 1 else "")
                    ui.err().print(f"[accent]▸[/] [heading]{ui.esc(label)}[/] [muted]{arm}[/]")
                    with ui.status(f"{arm}: running {ui.esc(task['id'])}…"):
                        run = run_arm(task, arm, args.out.resolve(), prices, args.timeout, args.model,
                                      arm_cfgs[arm])
                    if args.repeat > 1:
                        run.task = f"{task['id']}#{i + 1}"
                    _print_run(run)
                    with runs_file.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(asdict(run)) + "\n")
    if not runs_file.exists():
        ui.error(f"no runs yet in {ui.esc(runs_file)}.")
        return 1
    runs = [Run(**json.loads(line)) for line in runs_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    summary = summarize(runs, args.project_context, args.price_cache_read)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    if args.json or not ui.is_tty():
        print(json.dumps({k: v for k, v in summary.items() if k != "tasks"}, indent=1))
    else:
        _print_summary(summary)
        ui.hint(f"Full results: {ui.esc(args.out / 'summary.json')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    from .parser import CrunchParser

    ap = CrunchParser(prog="crunch benchmark", description=DESCRIPTION)
    add_arguments(ap)
    return run(ap.parse_args(argv))
