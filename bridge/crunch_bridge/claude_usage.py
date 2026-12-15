"""Claude's own (orchestrator) token usage per crunch job, read from Claude Code's session transcripts.

Claude Code writes every turn to ~/.claude/projects/<project>/<session>.jsonl, with the API's usage block on each
assistant message; subagents (such as the crunch-driver) write to <session>/subagents/*.jsonl. A job's window opens
at the assistant turn that called crunch_delegate and covers every later turn until crunch_finish for that job.
Turns while several jobs are open are attributed to the job referenced most recently, so parallel jobs never count
the same turn twice. Planning with the user before delegating is not counted: Claude would have done that anyway.

Each turn in the window is also put in one part (see the gateway's usage.PARTS):
  mechanics  crunch calls, polling, git housekeeping, and handing a job to a driver subagent
  review     the planner's look at the plan, the tests or the result: reading, running checks, answering. The turn
             that first reads a checkpoint or result counts as review whatever it calls (often just finish)
  rework     revision rounds, and any code Claude writes itself after delegating
  spec       the output tokens of the hand-off turn in the main session: the spec itself, which is design work.
             The rest of that turn (re-reading the context, the call) is mechanics
Only mechanics and rework count against savings; review and spec are the work Claude is there for.

Only token counts leave this machine; no transcript text does.
"""

import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

FINISH_TOOL = "crunch_finish"
DELEGATE_TOOL = "crunch_delegate"
JOB_LINE = re.compile(r"\bjob ([A-Za-z0-9_-]+): ")  # first line of every crunch tool result
STATE_LINE = re.compile(r"\bjob ([A-Za-z0-9_-]+): (planning|awaiting_approval|coding|done|failed|cancelled)\b")
PARTS = ("mechanics", "review", "rework", "spec")
MECHANICS_TOOLS = {"crunch_delegate", "crunch_wait", "crunch_finish", "crunch_close", "crunch_status",
                   "crunch_cancel", "ToolSearch", "TodoWrite"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
AGENT_TOOLS = {"Agent", "Task"}
# Bash that writes files: Claude doing the code itself.
_EXT = r"(?:py|pyi|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|rb|php|cs|c|cc|cpp|h|hpp|sql|sh|ya?ml|json|toml|md|css|scss|html|vue|svelte)"
BASH_WRITES = re.compile(
    r"\bsed\s+(?:-\w+\s+)*-i|\bperl\s+-\w*i|\bcat\s*>|\bcat\s+<<[^\n]*>\s*\S|\btee\s|\bgit\s+apply\b|\bpatch\s+-p"
    rf"|>\s*[\w./-]+\.{_EXT}\b|\.write_text\(|\.write\(|open\([^)]*['\"][wa]\+?['\"]")
# Bash that only moves the work along: git housekeeping, crunch's own CLI.
BASH_HOUSEKEEPING = re.compile(
    r"^\s*(?:cd\s+\S+\s*&&\s*)?(?:git\s+(?:worktree|branch|commit|merge|push|pull|fetch|status|log|rev-parse|checkout|"
    r"switch|add|stash|rebase|reset|show-ref|remote)\b|crunch\s|grep\s+-qx\s+'?\.crunch/|echo\s+'?\.crunch/|ls\b"
    r"|cd\s+\S+\s*$)")


@dataclass
class ClaudeUsage:
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    turns: int = 0

    def add(self, usage: dict) -> None:
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.cache_write_tokens += int(usage.get("cache_creation_input_tokens") or 0)
        self.cache_read_tokens += int(usage.get("cache_read_input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        self.turns += 1

    def merge(self, other: "ClaudeUsage") -> None:
        for k in ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens", "turns"):
            setattr(self, k, getattr(self, k) + getattr(other, k))

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class JobUsage:
    total: ClaudeUsage = field(default_factory=ClaudeUsage)
    parts: dict[str, ClaudeUsage] = field(default_factory=lambda: {p: ClaudeUsage() for p in PARTS})

    def merge(self, other: "JobUsage") -> None:
        self.total.merge(other.total)
        for p in PARTS:
            self.parts[p].merge(other.parts[p])

    def as_dict(self) -> dict:
        return {**self.total.as_dict(), "parts": {p: u.as_dict() for p, u in self.parts.items()}}


def projects_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def find_transcripts(job_id: str, since: float, root: Path | None = None) -> list[Path]:
    """Transcripts touched since `since` that mention the job id: main sessions and their subagents (a
    crunch-driver runs the job in its own transcript), newest first."""
    base = root or projects_dir()
    if not base.is_dir():
        return []
    candidates = []
    for p in [*base.glob("*/*.jsonl"), *base.glob("*/*/subagents/*.jsonl")]:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if mtime >= since:
            candidates.append((mtime, p))
    needle = job_id.encode()
    hits = []
    for _, p in sorted(candidates, reverse=True):
        try:
            with p.open("rb") as f:
                if any(needle in line for line in f):
                    hits.append(p)
        except OSError:
            continue
    return hits


def find_transcript(job_id: str, since: float, root: Path | None = None) -> Path | None:
    """The newest main-session transcript touched since `since` that mentions the job id."""
    return next((p for p in find_transcripts(job_id, since, root) if p.parent.name != "subagents"), None)


def _tool_uses(content) -> Iterable[dict]:
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                yield block


def _tool_name(name: str) -> str:
    return name.rsplit("__", 1)[-1]  # mcp__crunch__crunch_finish -> crunch_finish


def _bash_part(command: str) -> str | None:
    if BASH_WRITES.search(command):
        return "rework"
    if all(BASH_HOUSEKEEPING.match(c) for c in re.split(r"\s*(?:&&|;|\n)\s*", command.strip()) if c.strip()):
        return "mechanics"
    return None


def _part(tools: list[tuple[str, dict]], delivered: bool, reworking: bool) -> str:
    """Which part one turn belongs to, from the tools it called and where its job stands."""
    names = {n for n, _ in tools}
    bash = [_bash_part(str(i.get("command") or "")) for n, i in tools if n == "Bash"]
    if names & EDIT_TOOLS or "rework" in bash or "crunch_revise" in names:
        return "rework"
    if reworking and not (names and names <= {"crunch_finish", "crunch_close"}):
        return "rework"  # a revision round costs everything in it, polling included
    if names & AGENT_TOOLS:
        return "mechanics"
    if names and names <= MECHANICS_TOOLS | {"Bash"} and all(b == "mechanics" for b in bash):
        return "mechanics"
    if "crunch_respond" in names or delivered:
        return "review"
    return "mechanics"  # before anything came back: waiting, or side work while the job runs


def job_turns(lines: Iterable[str], job_id: str, sidechain: bool = False) -> JobUsage:
    """Usage of the assistant turns attributed to `job_id`, split into parts (see the module docstring).

    sidechain=True reads a subagent transcript, whose entries are all marked as sidechain."""
    # One API response is written as several lines (one per content block) with the same message id and the
    # same usage, so turns are keyed by message id and counted once.
    turns: dict[str, dict] = {}
    tools: dict[str, list[tuple[str, dict]]] = {}
    order: list[str] = []
    turn_jobs: dict[str, str | None] = {}
    parts: dict[str, str] = {}
    delegate_calls: dict[str, str] = {}  # tool_use id -> message id of the turn that called crunch_delegate
    agent_calls: dict[str, str] = {}     # tool_use id -> message id of a turn that handed work to a subagent
    opened_by: dict[str, str] = {}       # job id -> message id of the turn that delegated (or handed off) it
    closed: set[str] = set()
    delivered: set[str] = set()          # jobs whose result (done/failed) the planner has seen
    checkpoint: set[str] = set()         # jobs stopped for the planner (plan or tests) until it responds
    fresh: set[str] = set()              # jobs with a checkpoint or result the next turn reads first
    handoffs: set[str] = set()           # main-session turns that wrote the spec (delegate or driver hand-off)
    reworking: set[str] = set()          # jobs in a revision round, or that Claude started editing itself
    review_next: set[str] = set()        # main session: the turn after a driver's report reads it
    current: str | None = None           # job most recently referenced
    pending_close: set[str] = set()      # finish called; closes once its result is seen
    open_mid: str | None = None          # the turn being read, classified once it is complete

    def settle() -> None:
        nonlocal open_mid
        mid, open_mid = open_mid, None
        if mid is None or mid in parts:
            return
        job = turn_jobs.get(mid)
        names = {n for n, _ in tools.get(mid, [])}
        if DELEGATE_TOOL in names:
            parts[mid] = "mechanics"
            if not sidechain:
                handoffs.add(mid)
            return
        parts[mid] = _part(tools.get(mid, []), job in delivered or job in checkpoint, job in reworking)
        if job in fresh:
            fresh.discard(job)
            if parts[mid] != "rework" and job not in reworking:
                parts[mid] = "review"  # reading what came back is the review, even if all it does next is finish
        if job and parts[mid] == "rework":
            reworking.add(job)

    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict) or (entry.get("isSidechain") and not sidechain):
            continue
        msg = entry.get("message") or {}
        kind = entry.get("type")
        if kind == "assistant" and msg.get("id"):
            mid = msg["id"]
            if mid != open_mid:
                settle()
            if mid not in turns and mid not in turn_jobs:
                order.append(mid)
                turn_jobs[mid] = current
                if current is None and review_next:
                    turn_jobs[mid] = review_next.pop()
                    parts[mid] = "review"
                open_mid = mid
            if isinstance(msg.get("usage"), dict):
                turns[mid] = msg["usage"]
            for use in _tool_uses(msg.get("content")):
                name = _tool_name(str(use.get("name", "")))
                inp = use.get("input") or {}
                tools.setdefault(mid, []).append((name, inp if isinstance(inp, dict) else {}))
                job_arg = inp.get("job_id") if isinstance(inp, dict) else None
                if name == DELEGATE_TOOL:
                    delegate_calls[str(use.get("id"))] = mid
                elif name in AGENT_TOOLS:
                    agent_calls[str(use.get("id"))] = mid
                elif job_arg:
                    current = job_arg
                    turn_jobs[mid] = job_arg if job_arg not in closed else turn_jobs[mid]
                    if name == FINISH_TOOL:
                        pending_close.add(job_arg)
        elif kind == "user":
            settle()
            for block in msg.get("content") if isinstance(msg.get("content"), list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                use_id = str(block.get("tool_use_id"))
                text = json.dumps(block.get("content"))
                if use_id in delegate_calls:
                    m = JOB_LINE.search(text)
                    if m and m.group(1) not in opened_by:
                        opened_by[m.group(1)] = delegate_calls[use_id]
                        turn_jobs[delegate_calls[use_id]] = m.group(1)
                        current = m.group(1)
                elif use_id in agent_calls and not sidechain:
                    # A driver subagent ran the job and reported back: its turns are in its own transcript; here
                    # only the hand-off turn (mechanics) and the turn that reads the report (review) count.
                    m = JOB_LINE.search(text)
                    if m and m.group(1) not in opened_by:
                        opened_by[m.group(1)] = agent_calls[use_id]
                        turn_jobs[agent_calls[use_id]] = m.group(1)
                        parts[agent_calls[use_id]] = "mechanics"
                        handoffs.add(agent_calls[use_id])
                        review_next.add(m.group(1))
                for m in STATE_LINE.finditer(text):
                    if m.group(2) in ("done", "failed"):
                        delivered.add(m.group(1))
                        fresh.add(m.group(1))
                    elif m.group(2) == "awaiting_approval":
                        checkpoint.add(m.group(1))
                        fresh.add(m.group(1))
                    else:
                        checkpoint.discard(m.group(1))  # it answered: back to waiting
            for j in list(pending_close):
                closed.add(j)
                pending_close.discard(j)
                if current == j:
                    current = None
    settle()

    total = JobUsage()
    start = opened_by.get(job_id)
    if start is None:
        return total
    for mid in order[order.index(start):]:
        if turn_jobs.get(mid) == job_id and mid in turns:
            total.total.add(turns[mid])
            if mid in handoffs:  # the spec is the output; the call around it is mechanics
                total.parts["mechanics"].add({**turns[mid], "output_tokens": 0})
                total.parts["spec"].output_tokens += int(turns[mid].get("output_tokens") or 0)
            else:
                total.parts[parts.get(mid, "mechanics")].add(turns[mid])
    return total


def usage_for_job(lines: Iterable[str], job_id: str) -> ClaudeUsage:
    """Total usage of the turns attributed to `job_id` in one main-session transcript."""
    return job_turns(lines, job_id).total


def job_usage(job_id: str, since: float) -> tuple[JobUsage, list[Path]]:
    """The job's usage across every transcript that mentions it (main session and subagents)."""
    total = JobUsage()
    paths = find_transcripts(job_id, since - 60)
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as f:
            total.merge(job_turns(f, job_id, sidechain=path.parent.name == "subagents"))
    return total, paths


def now() -> float:
    return time.time()
