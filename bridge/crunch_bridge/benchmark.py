"""Paired benchmark: the same tasks done by Claude alone and by Claude + crunch, to measure real savings.

    crunch benchmark tasks.json --out bench-results

Each task runs in a fresh git worktree per arm:
  claude  - `claude -p` with the crunch tools disallowed: what the work costs without crunch.
  crunch  - `claude -p` told to delegate the code to crunch: Claude's own cost, plus the local model's tokens.
Then the task's check command decides pass/fail.

Claude's usage is read from the run's session transcript (main session and subagents), deduplicated per API
response, and priced with the same list prices the gateway uses. The local model's usage comes from the gateway.

The summary gives:
  counterfactual_factor - Claude-alone cost / the crunch arm's local tokens priced at Claude rates, over tasks both
                          arms passed. Set the gateway's CRUNCH_COUNTERFACTUAL_FACTOR to it.
  direct savings        - Claude-alone cost minus the crunch arm's Claude cost: the most direct measure, before
                          infra.

Tasks file (JSON list):
  [{"id": "pagination", "repo": "/path/to/repo", "base": "<commit>", "prompt": "Add cursor pagination to ...",
    "check": "uv run pytest -q tests/test_pagination.py", "setup": "uv sync"}]
"""

import argparse
import json
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .claude_usage import JOB_LINE, ClaudeUsage, projects_dir

ARMS = ("claude", "crunch")
CLAUDE_PROMPT = ("{prompt}\n\nWrite the code yourself. Do not use the crunch tools. When you are done, make sure the "
                 "project's tests pass. Do not ask questions: make reasonable assumptions.")
CRUNCH_PROMPT = ("Use crunch for this task: plan it, delegate the code to the local model with the crunch tools, "
                 "review and test the result, and record the outcome with crunch_finish. Work in this directory "
                 "(it is already a git worktree; do not create another one).\n\n{prompt}\n\nDo not ask questions: "
                 "make reasonable assumptions.")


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


def local_usage(report: dict, job_ids: list[str]) -> dict[str, int]:
    rows = [j for j in report.get("recent_jobs", []) if j["job_id"] in job_ids]
    return {k: sum(int(r.get(k, 0)) for r in rows) for k in ("prompt_tokens", "completion_tokens", "cached_tokens")}


# ---- summary ----------------------------------------------------------------

def summarize(runs: list[Run]) -> dict[str, Any]:
    by_task: dict[str, dict[str, Run]] = {}
    for r in runs:
        by_task.setdefault(r.task, {})[r.arm] = r
    arms = {}
    for arm in ARMS:
        rs = [r for r in runs if r.arm == arm]
        if rs:
            arms[arm] = {"runs": len(rs), "passed": sum(r.passed for r in rs),
                         "pass_rate": round(sum(r.passed for r in rs) / len(rs), 3),
                         "claude_cost_usd": round(sum(r.claude_cost_usd for r in rs), 4),
                         "local_cost_usd": round(sum(r.local_cost_usd for r in rs), 4)}
    paired = [t for t in by_task.values() if all(a in t and t[a].passed for a in ARMS)]
    alone = sum(t["claude"].claude_cost_usd for t in paired)
    local = sum(t["crunch"].local_cost_usd for t in paired)
    orch = sum(t["crunch"].claude_cost_usd for t in paired)
    return {
        "arms": arms,
        "paired_tasks": len(paired),
        "claude_alone_usd": round(alone, 4),
        "crunch_claude_usd": round(orch, 4),
        "crunch_local_at_claude_rates_usd": round(local, 4),
        "direct_savings_usd": round(alone - orch, 4),
        "direct_savings_pct": round((alone - orch) / alone, 3) if alone else None,
        "counterfactual_factor": round(alone / local, 3) if local else None,
        "orchestrator_share": round(orch / alone, 3) if alone else None,
        "tasks": {tid: {arm: {"passed": r.passed, "claude_cost_usd": r.claude_cost_usd,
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


def run_arm(task: dict, arm: str, workdir: Path, prices: Prices, timeout: int, model: str | None) -> Run:
    repo = Path(task["repo"]).expanduser().resolve()
    wt = workdir / "worktrees" / f"{task['id']}-{arm}"
    started = time.time()
    make_worktree(repo, task.get("base", "HEAD"), wt)
    if task.get("setup"):
        sh(task["setup"], wt, timeout)
    template = CLAUDE_PROMPT if arm == "claude" else CRUNCH_PROMPT
    cmd = ["claude", "-p", template.format(prompt=task["prompt"]), "--output-format", "json",
           "--permission-mode", "bypassPermissions"]
    if arm == "claude":
        cmd += ["--disallowedTools", "mcp__crunch"]
    if model:
        cmd += ["--model", model]
    error = None
    try:
        out = sh(cmd, wt, timeout)
        res = json.loads(out.stdout or "{}")
        if res.get("is_error") or out.returncode:
            error = str(res.get("result") or out.stderr)[:500]
    except (subprocess.TimeoutExpired, ValueError) as e:
        res, error = {}, f"{type(e).__name__}: {e}"[:500]
    usage, jobs = transcript_usage(session_files(res["session_id"])) if res.get("session_id") else (ClaudeUsage(), [])
    passed = sh(task["check"], wt, timeout).returncode == 0
    run = Run(task=task["id"], arm=arm, passed=passed, claude_cost_usd=prices.claude(usage), claude=usage.as_dict(),
              jobs=jobs, seconds=round(time.time() - started, 1), error=error)
    if arm == "crunch" and jobs:
        run.local = local_usage(_gateway_report(), jobs)
        run.local_cost_usd = prices.local(run.local.get("prompt_tokens", 0), run.local.get("completion_tokens", 0),
                                          run.local.get("cached_tokens", 0))
    sh(["git", "worktree", "remove", "--force", str(wt)], repo, 120)
    return run


def _gateway_report() -> dict:
    import httpx

    from . import config

    cfg = config.load()
    r = httpx.get(f"{cfg.url}/v1/usage", params={"days": 2}, headers={"Authorization": f"Bearer {cfg.key}"},
                  timeout=30)
    r.raise_for_status()
    return r.json()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="crunch benchmark", description=__doc__.split("\n\n")[0])
    ap.add_argument("tasks", type=Path, help="JSON list of tasks (see `crunch benchmark --help`)")
    ap.add_argument("--out", type=Path, default=Path("bench-results"))
    ap.add_argument("--arms", default=",".join(ARMS), help="comma-separated: claude,crunch")
    ap.add_argument("--only", help="comma-separated task ids")
    ap.add_argument("--repeat", type=int, default=1, help="runs per task and arm (averages out variance)")
    ap.add_argument("--timeout", type=int, default=3600, help="seconds per run")
    ap.add_argument("--model", help="Claude model for both arms (default: your Claude Code default)")
    ap.add_argument("--price-in", type=float, default=5.0)
    ap.add_argument("--price-out", type=float, default=25.0)
    ap.add_argument("--price-cache-read", type=float, default=0.5)
    ap.add_argument("--price-cache-write", type=float, default=6.25)
    ap.add_argument("--summarize", action="store_true", help="only rebuild summary.json from runs.jsonl")
    args = ap.parse_args(argv)

    args.out.mkdir(parents=True, exist_ok=True)
    runs_file = args.out / "runs.jsonl"
    if not args.summarize:
        tasks = json.loads(args.tasks.read_text(encoding="utf-8"))
        only = set(args.only.split(",")) if args.only else None
        arms = [a for a in args.arms.split(",") if a in ARMS]
        prices = Prices(args.price_in, args.price_out, args.price_cache_read, args.price_cache_write)
        for task in tasks:
            if only and task["id"] not in only:
                continue
            for i in range(args.repeat):
                for arm in arms:
                    print(f"[{task['id']} #{i + 1}] {arm} ...", file=sys.stderr, flush=True)
                    run = run_arm(task, arm, args.out.resolve(), prices, args.timeout, args.model)
                    if args.repeat > 1:
                        run.task = f"{task['id']}#{i + 1}"
                    print(f"  {'pass' if run.passed else 'FAIL'}  claude ${run.claude_cost_usd:.2f}"
                          f"  local@claude ${run.local_cost_usd:.2f}  {run.seconds:.0f}s"
                          + (f"  error: {run.error}" if run.error else ""), file=sys.stderr, flush=True)
                    with runs_file.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(asdict(run)) + "\n")
    runs = [Run(**json.loads(line)) for line in runs_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    summary = summarize(runs)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "tasks"}, indent=1))
    return 0
