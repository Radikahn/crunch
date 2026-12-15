"""Claude's own (orchestrator) token usage per crunch job, read from Claude Code's session transcripts.

Claude Code writes every turn to ~/.claude/projects/<project>/<session>.jsonl, with the API's usage block on each
assistant message. A job's window opens at the assistant turn that called crunch_delegate and covers every later
turn until crunch_finish for that job. Turns while several jobs are open are attributed to the job referenced most
recently, so parallel jobs never count the same turn twice. Planning with the user before delegating is not
counted: Claude would have done that anyway.

Only token counts leave this machine; no transcript text does.
"""

import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

FINISH_TOOL = "crunch_finish"
DELEGATE_TOOL = "crunch_delegate"
JOB_LINE = re.compile(r"\bjob ([A-Za-z0-9_-]+): ")  # first line of every crunch tool result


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

    def as_dict(self) -> dict:
        return asdict(self)


def projects_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def find_transcript(job_id: str, since: float, root: Path | None = None) -> Path | None:
    """The newest main-session transcript touched since `since` that mentions the job id."""
    base = root or projects_dir()
    if not base.is_dir():
        return None
    candidates = []
    for p in base.glob("*/*.jsonl"):  # subagent transcripts live one level deeper and are skipped
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if mtime >= since:
            candidates.append((mtime, p))
    needle = job_id.encode()
    for _, p in sorted(candidates, reverse=True):
        try:
            with p.open("rb") as f:
                if any(needle in line for line in f):
                    return p
        except OSError:
            continue
    return None


def _tool_uses(content) -> Iterable[dict]:
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                yield block


def _tool_name(name: str) -> str:
    return name.rsplit("__", 1)[-1]  # mcp__crunch__crunch_finish -> crunch_finish


def usage_for_job(lines: Iterable[str], job_id: str) -> ClaudeUsage:
    """Sum the usage of the assistant turns attributed to `job_id` (see the module docstring)."""
    # One API response is written as several lines (one per content block) with the same message id and the
    # same usage, so turns are keyed by message id and counted once.
    turns: dict[str, dict] = {}
    order: list[str] = []
    turn_jobs: dict[str, str | None] = {}
    delegate_calls: dict[str, str] = {}  # tool_use id -> message id of the turn that called crunch_delegate
    opened_by: dict[str, str] = {}       # job id -> message id of the turn that delegated it
    closed: set[str] = set()
    current: str | None = None           # job most recently referenced
    pending_close: set[str] = set()      # finish called; closes once its result is seen

    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        msg = entry.get("message") or {}
        kind = entry.get("type")
        if kind == "assistant" and msg.get("id"):
            mid = msg["id"]
            if mid not in turns:
                order.append(mid)
                turn_jobs[mid] = current
            if isinstance(msg.get("usage"), dict):
                turns[mid] = msg["usage"]
            for use in _tool_uses(msg.get("content")):
                name = _tool_name(str(use.get("name", "")))
                job_arg = (use.get("input") or {}).get("job_id")
                if name == DELEGATE_TOOL:
                    delegate_calls[str(use.get("id"))] = mid
                elif job_arg:
                    current = job_arg
                    turn_jobs[mid] = job_arg if job_arg not in closed else turn_jobs[mid]
                    if name == FINISH_TOOL:
                        pending_close.add(job_arg)
        elif kind == "user":
            for block in msg.get("content") if isinstance(msg.get("content"), list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                use_id = str(block.get("tool_use_id"))
                if use_id in delegate_calls:
                    m = JOB_LINE.search(json.dumps(block.get("content")))
                    if m and m.group(1) not in opened_by:
                        opened_by[m.group(1)] = delegate_calls[use_id]
                        turn_jobs[delegate_calls[use_id]] = m.group(1)
                        current = m.group(1)
            for j in list(pending_close):
                closed.add(j)
                pending_close.discard(j)
                if current == j:
                    current = None

    total = ClaudeUsage()
    start = opened_by.get(job_id)
    if start is None:
        return total
    for mid in order[order.index(start):]:
        if turn_jobs.get(mid) == job_id and mid in turns:
            total.add(turns[mid])
    return total


def job_usage(job_id: str, since: float, transcript: Path | None = None) -> tuple[ClaudeUsage, Path | None]:
    path = transcript if transcript and transcript.exists() else find_transcript(job_id, since - 60)
    if path is None:
        return ClaudeUsage(), None
    with path.open(encoding="utf-8", errors="replace") as f:
        return usage_for_job(f, job_id), path


def now() -> float:
    return time.time()
