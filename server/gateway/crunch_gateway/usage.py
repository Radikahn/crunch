"""Token accounting: per-job in-memory Usage, plus a SQLite ledger of counts for the dashboard.

The ledger stores numbers and ids only (user, job, session, worktree label, phase, token counts, durations).
No prompt, task, tool output or code is ever written to it.
"""

import sqlite3
import threading
import time
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "cached_tokens", "total_tokens",
              "llm_calls", "tool_calls", "llm_seconds", "tool_seconds", "est_savings_usd")


@dataclass(frozen=True)
class Prices:
    """Claude list prices in USD per million tokens, plus the knobs that turn local tokens into a counterfactual."""
    input: float = 5.0
    output: float = 25.0
    cache_read: float = 0.5
    cache_write: float = 6.25
    # Legacy: Claude-alone cost / local tokens priced at Claude rates. Used only while uncalibrated (below).
    counterfactual_factor: float = 1.0
    # Monthly cost of the GPU server (amortised hardware + power + hosting), prorated over report windows.
    infra_monthly_usd: float = 0.0
    # What Claude alone spends implementing a change: base + per_line * changed lines (`crunch benchmark` fits it).
    avoided_base_usd: float = 0.0
    avoided_usd_per_line: float = 0.0

    @property
    def calibrated(self) -> bool:
        return self.avoided_base_usd > 0 or self.avoided_usd_per_line > 0

    def avoided(self, lines: int | None) -> float:
        """Claude-alone implementation cost of an accepted change of `lines` changed lines (calibrated only)."""
        return self.avoided_base_usd + self.avoided_usd_per_line * max(lines or 0, 0)


def savings(prompt_tokens: int, completion_tokens: int, cached_tokens: int, prices: Prices) -> float:
    """What the same tokens would have cost on the Claude model the team would otherwise use.

    Prefix-cache hits are priced at the Claude cache-read rate, not the full input rate: an agent loop
    resends its whole history every step, and on Claude most of that would be a cache read.
    """
    cached = min(max(cached_tokens, 0), prompt_tokens)
    return round(((prompt_tokens - cached) * prices.input + cached * prices.cache_read
                  + completion_tokens * prices.output) / 1e6, 4)


def claude_cost(input_tokens: int, cache_write_tokens: int, cache_read_tokens: int, output_tokens: int,
                prices: Prices) -> float:
    """What Claude actually charged for usage reported in Anthropic's own shape."""
    return round((input_tokens * prices.input + cache_write_tokens * prices.cache_write
                  + cache_read_tokens * prices.cache_read + output_tokens * prices.output) / 1e6, 4)


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    llm_seconds: float = 0.0
    tool_seconds: float = 0.0

    def add_llm(self, prompt: int, completion: int, cached: int, seconds: float) -> None:
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.cached_tokens += cached
        self.llm_calls += 1
        self.llm_seconds += seconds

    def add_tool(self, seconds: float) -> None:
        self.tool_calls += 1
        self.tool_seconds += seconds

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(**{f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(Usage)})

    def to_dict(self, prices: Prices) -> dict[str, Any]:
        return usage_dict(self.prompt_tokens, self.completion_tokens, self.cached_tokens, self.llm_calls,
                          self.tool_calls, self.llm_seconds, self.tool_seconds, prices)


def usage_dict(prompt: int, completion: int, cached: int, llm_calls: int, tool_calls: int,
               llm_seconds: float, tool_seconds: float, prices: Prices) -> dict[str, Any]:
    return {
        "prompt_tokens": int(prompt),
        "completion_tokens": int(completion),
        "cached_tokens": int(cached),
        "total_tokens": int(prompt + completion),
        "llm_calls": int(llm_calls),
        "tool_calls": int(tool_calls),
        "llm_seconds": round(float(llm_seconds), 3),
        "tool_seconds": round(float(tool_seconds), 3),
        "est_savings_usd": savings(prompt, completion, cached, prices),
    }


def utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_calls (
    ts REAL NOT NULL, day TEXT NOT NULL, user TEXT NOT NULL, job_id TEXT NOT NULL, session_id TEXT NOT NULL,
    phase TEXT NOT NULL, prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL, latency_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS llm_calls_day ON llm_calls(day, user);
CREATE INDEX IF NOT EXISTS llm_calls_job ON llm_calls(job_id);
CREATE TABLE IF NOT EXISTS tool_calls (
    ts REAL NOT NULL, day TEXT NOT NULL, user TEXT NOT NULL, job_id TEXT NOT NULL, session_id TEXT NOT NULL,
    phase TEXT NOT NULL, duration_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_calls_day ON tool_calls(day, user);
CREATE INDEX IF NOT EXISTS tool_calls_job ON tool_calls(job_id);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, user TEXT NOT NULL, session_id TEXT NOT NULL, label TEXT NOT NULL,
    created REAL NOT NULL, finished REAL, state TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created);
-- Claude (orchestrator) tokens spent on a job, as cumulative totals reported by the engineer's bridge.
CREATE TABLE IF NOT EXISTS orchestrator_usage (
    job_id TEXT PRIMARY KEY, user TEXT NOT NULL, day TEXT NOT NULL, updated REAL NOT NULL,
    input_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL, turns INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS orchestrator_usage_day ON orchestrator_usage(day, user);
-- The same Claude tokens split by what the turns did (see PARTS). Replaced as a whole on every report.
CREATE TABLE IF NOT EXISTS orchestrator_parts (
    job_id TEXT NOT NULL, part TEXT NOT NULL,
    input_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL, turns INTEGER NOT NULL,
    PRIMARY KEY (job_id, part)
);
"""

# Added to `jobs` after the first release; created on open for older databases.
JOB_COLUMNS = {"revisions": "INTEGER NOT NULL DEFAULT 0", "outcome": "TEXT", "outcome_ts": "REAL",
               "files_changed": "INTEGER", "lines_added": "INTEGER", "lines_deleted": "INTEGER",
               "check_rounds": "INTEGER NOT NULL DEFAULT 0", "checks_passed": "INTEGER",
               "auto_approved": "INTEGER NOT NULL DEFAULT 0"}
FLAG_COLUMNS = ("check_rounds", "checks_passed", "auto_approved")

# What Claude's turns on a job did. Planning before crunch_delegate is not part of a job at all: Claude plans
# either way. The first review (of the tests, then of the result) is process: Claude would verify its own work
# too. So is the spec (the output of the turn that hands the job over): it is the design, written once. Mechanics (tool calls, polling, git housekeeping) and rework (revision rounds, code Claude writes itself
# after delegating) exist only because the work was delegated, so they are subtracted from savings.
PARTS = ("mechanics", "review", "rework", "spec")
OVERHEAD_PARTS = ("mechanics", "rework")
PROCESS_PARTS = ("review", "spec")

# accepted: the change was kept. redone: Claude or the engineer rewrote it. abandoned: dropped altogether.
OUTCOMES = ("accepted", "redone", "abandoned")
WASTED_OUTCOMES = ("redone", "abandoned")
DAYS_PER_MONTH = 30.4375

_LLM_AGG = ("COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0), COALESCE(SUM(cached_tokens),0), "
            "COUNT(*), COALESCE(SUM(latency_ms),0)/1000.0")
_TOOL_AGG = "COUNT(*), COALESCE(SUM(duration_ms),0)/1000.0"
# Local tokens that bought nothing: the engineer said so, or the job failed or was cancelled and nobody said otherwise.
_WASTED = (f"job_id IN (SELECT job_id FROM jobs WHERE outcome IN ({','.join(repr(o) for o in WASTED_OUTCOMES)}) "
           f"OR (outcome IS NULL AND state IN ('failed', 'cancelled')))")

def is_wasted(outcome: str | None, state: str) -> bool:
    return outcome in WASTED_OUTCOMES or (outcome is None and state in ("failed", "cancelled"))


def orchestrator_dict(row: tuple, prices: Prices) -> dict[str, Any]:
    i, w, r, o, turns, jobs = row
    return {"input_tokens": int(i), "cache_write_tokens": int(w), "cache_read_tokens": int(r),
            "output_tokens": int(o), "turns": int(turns), "jobs": int(jobs), "cost_usd": claude_cost(i, w, r, o, prices)}


class Ledger:
    """Append-only counts. All methods are synchronous and cheap; a lock makes them safe from any thread."""

    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(jobs)")}
            for name, decl in JOB_COLUMNS.items():
                if name not in have:
                    self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- writes -----------------------------------------------------------

    def record_llm(self, user: str, job_id: str, session_id: str, phase: str, prompt_tokens: int,
                   completion_tokens: int, cached_tokens: int, latency_ms: int, ts: float | None = None) -> None:
        ts = time.time() if ts is None else ts
        with self._lock:
            self._conn.execute(
                "INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?,?,?,?)",
                (ts, utc_day(ts), user, job_id, session_id, phase, prompt_tokens, completion_tokens,
                 cached_tokens, latency_ms))

    def record_tool(self, user: str, job_id: str, session_id: str, phase: str, duration_ms: int,
                    ts: float | None = None) -> None:
        ts = time.time() if ts is None else ts
        with self._lock:
            self._conn.execute("INSERT INTO tool_calls VALUES (?,?,?,?,?,?,?)",
                               (ts, utc_day(ts), user, job_id, session_id, phase, duration_ms))

    def upsert_job(self, job_id: str, user: str, session_id: str, label: str, created: float, state: str,
                   finished: float | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO jobs (job_id, user, session_id, label, created, finished, state) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(job_id) DO UPDATE SET "
                "state=excluded.state, finished=excluded.finished, label=excluded.label",
                (job_id, user, session_id, label, created, finished, state))

    def add_revision(self, job_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE jobs SET revisions = revisions + 1 WHERE job_id = ?", (job_id,))

    def set_outcome(self, job_id: str, outcome: str, ts: float | None = None, files_changed: int | None = None,
                    lines_added: int | None = None, lines_deleted: int | None = None) -> None:
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET outcome = ?, outcome_ts = ?, files_changed = COALESCE(?, files_changed), "
                "lines_added = COALESCE(?, lines_added), lines_deleted = COALESCE(?, lines_deleted) "
                "WHERE job_id = ?",
                (outcome, time.time() if ts is None else ts, files_changed, lines_added, lines_deleted, job_id))

    def set_job_flags(self, job_id: str, **flags: int) -> None:
        """check_rounds, checks_passed, auto_approved: how much of the job's contract the gateway enforced."""
        cols = {k: int(v) for k, v in flags.items() if k in FLAG_COLUMNS and v is not None}
        if not cols:
            return
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in cols)} WHERE job_id = ?",
                               (*cols.values(), job_id))

    def set_orchestrator_parts(self, job_id: str, parts: dict[str, dict[str, int]]) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM orchestrator_parts WHERE job_id = ?", (job_id,))
            for part, c in parts.items():
                if part not in PARTS:
                    raise ValueError(f"unknown part {part!r}")
                self._conn.execute(
                    "INSERT INTO orchestrator_parts VALUES (?,?,?,?,?,?,?)",
                    (job_id, part, int(c.get("input_tokens", 0)), int(c.get("cache_write_tokens", 0)),
                     int(c.get("cache_read_tokens", 0)), int(c.get("output_tokens", 0)), int(c.get("turns", 0))))

    def job_owner(self, job_id: str) -> str | None:
        rows = self._rows("SELECT user FROM jobs WHERE job_id = ?", (job_id,))
        return rows[0][0] if rows else None

    def set_orchestrator(self, user: str, job_id: str, input_tokens: int, cache_write_tokens: int,
                         cache_read_tokens: int, output_tokens: int, turns: int, ts: float | None = None) -> None:
        """Replace the job's Claude totals (the bridge always sends the whole window, so retries are idempotent).
        The row keeps the day it was first reported on, so it lands in one day of the report."""
        ts = time.time() if ts is None else ts
        with self._lock:
            self._conn.execute(
                "INSERT INTO orchestrator_usage VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET "
                "updated=excluded.updated, input_tokens=excluded.input_tokens, "
                "cache_write_tokens=excluded.cache_write_tokens, cache_read_tokens=excluded.cache_read_tokens, "
                "output_tokens=excluded.output_tokens, turns=excluded.turns",
                (job_id, user, utc_day(ts), ts, input_tokens, cache_write_tokens, cache_read_tokens, output_tokens,
                 turns))

    # ---- reads ------------------------------------------------------------

    def _rows(self, sql: str, args: tuple) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def _job_money(self, where: str, args: tuple, prices: Prices) -> dict[str, dict[str, Any]]:
        """Per job (jobs matching `where`, columns qualified with `j.`): what it saved and what it cost Claude.

        avoided   accepted jobs only: Claude-alone implementation cost of the change kept (calibrated), or the
                  legacy estimate (local tokens at Claude prices * counterfactual factor) while uncalibrated.
        overhead  Claude tokens on mechanics and rework; the whole orchestrator cost if the bridge didn't split it.
        process   Claude tokens on review and on writing the spec; reported, not subtracted.
        pre_v2    the bridge sent no split of Claude's tokens (clients before crunch v2). Such jobs are left out
                  of net savings and reported apart: their whole Claude cost would count as overhead.
        """
        rows = self._rows(
            "SELECT j.job_id, j.user, j.created, j.state, j.outcome, j.revisions, j.lines_added, j.lines_deleted, "
            "j.files_changed, j.check_rounds, j.checks_passed, j.auto_approved, "
            "o.input_tokens, o.cache_write_tokens, o.cache_read_tokens, o.output_tokens, o.turns "
            f"FROM jobs j LEFT JOIN orchestrator_usage o ON o.job_id = j.job_id WHERE {where}", args)
        parts: dict[str, dict[str, dict[str, Any]]] = {}
        for job_id, part, *counts in self._rows(
                "SELECT p.job_id, p.part, p.input_tokens, p.cache_write_tokens, p.cache_read_tokens, "
                f"p.output_tokens, p.turns FROM orchestrator_parts p JOIN jobs j ON j.job_id = p.job_id WHERE {where}",
                args):
            parts.setdefault(job_id, {})[part] = orchestrator_dict((*counts, 1), prices)
        gross = {} if prices.calibrated else {r[0]: savings(r[1], r[2], r[3], prices) for r in self._rows(
            "SELECT l.job_id, SUM(l.prompt_tokens), SUM(l.completion_tokens), SUM(l.cached_tokens) FROM llm_calls l "
            f"WHERE l.job_id IN (SELECT j.job_id FROM jobs j WHERE {where}) GROUP BY l.job_id", args)}
        out = {}
        for (job_id, user, created, state, outcome, revisions, added, deleted, files, rounds, passed, auto,
             i, w, r, o, turns) in rows:
            orch = orchestrator_dict((i or 0, w or 0, r or 0, o or 0, turns or 0, 1), prices) if i is not None else None
            jp = parts.get(job_id)
            if jp:
                overhead = sum(jp[p]["cost_usd"] for p in OVERHEAD_PARTS if p in jp)
                process = sum(jp[p]["cost_usd"] for p in PROCESS_PARTS if p in jp)
                unsplit = 0.0
            else:
                unsplit = orch["cost_usd"] if orch else 0.0
                overhead, process = unsplit, 0.0
            lines = None if added is None and deleted is None else (added or 0) + (deleted or 0)
            if prices.calibrated:
                avoided = prices.avoided(lines) if outcome == "accepted" else 0.0
            else:
                avoided = 0.0 if is_wasted(outcome, state) else gross.get(job_id, 0.0) * prices.counterfactual_factor
            out[job_id] = {
                "user": user, "day": utc_day(created), "state": state, "outcome": outcome, "revisions": revisions,
                "lines_added": added, "lines_deleted": deleted, "files_changed": files, "check_rounds": rounds,
                "checks_passed": None if passed is None else bool(passed), "auto_approved": bool(auto),
                "orchestrator": orch, "parts": {k: v["cost_usd"] for k, v in jp.items()} if jp else None,
                "avoided_usd": round(avoided, 4), "overhead_usd": round(overhead, 4),
                "process_usd": round(process, 4), "unsplit_usd": round(unsplit, 4),
                "mechanics_usd": round(jp["mechanics"]["cost_usd"], 4) if jp and "mechanics" in jp else 0.0,
                "rework_usd": round(jp["rework"]["cost_usd"], 4) if jp and "rework" in jp else 0.0,
                "net_usd": round(avoided - overhead, 4), "pre_v2": not jp,
            }
        return out

    def report(self, days: int, user: str | None, prices: Prices, now: float | None = None) -> dict[str, Any]:
        """The contract's UsageReport for the last `days` UTC days (including today), optionally one user.

        Local-model volumes are bucketed by the day of each model call; savings and Claude costs by the day each
        job was created (docs/observability.md#net-savings)."""
        days = max(1, min(int(days), 366))
        today = datetime.fromtimestamp(time.time() if now is None else now, UTC).date()
        day_list = [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        first = day_list[0]
        where, args = "day >= ?", (first,)
        if user is not None:
            where, args = where + " AND user = ?", args + (user,)

        def merge(llm: list[tuple], tool: list[tuple]) -> dict[Any, list]:
            out: dict[Any, list] = {}
            for key, p, c, k, n, s in llm:
                out[key] = [p, c, k, n, 0, s, 0.0]
            for key, n, s in tool:
                row = out.setdefault(key, [0, 0, 0, 0, 0, 0.0, 0.0])
                row[4], row[6] = n, s
            return out

        def as_usage(row: list) -> dict[str, Any]:
            p, c, k, n, tn, s, ts = row
            return usage_dict(p, c, k, n, tn, s, ts, prices)

        start_ts = datetime.fromisoformat(first).replace(tzinfo=UTC).timestamp()
        jwhere, jargs = "j.created >= ?", (start_ts,)
        if user is not None:
            jwhere, jargs = jwhere + " AND j.user = ?", jargs + (user,)
        all_money = self._job_money(jwhere, jargs, prices)
        money = {k: v for k, v in all_money.items() if not v["pre_v2"]}  # net savings: jobs with a cost split
        legacy = [v for v in all_money.values() if v["pre_v2"]]

        def sums(items) -> dict[str, float]:
            keys = ("avoided_usd", "overhead_usd", "process_usd", "mechanics_usd", "rework_usd", "unsplit_usd")
            out = {k: 0.0 for k in keys} | {"orchestrator_usd": 0.0}
            for m in items:
                for k in keys:
                    out[k] += m[k]
                out["orchestrator_usd"] += m["orchestrator"]["cost_usd"] if m["orchestrator"] else 0.0
            return {k: round(v, 4) for k, v in out.items()}

        zero = [0, 0, 0, 0, 0, 0.0, 0.0]
        per_day = merge(
            self._rows(f"SELECT day, {_LLM_AGG} FROM llm_calls WHERE {where} GROUP BY day", args),
            self._rows(f"SELECT day, {_TOOL_AGG} FROM tool_calls WHERE {where} GROUP BY day", args))
        wasted_day = {key: savings(p, c, k, prices) for key, p, c, k in self._rows(
            f"SELECT day, SUM(prompt_tokens), SUM(completion_tokens), SUM(cached_tokens) FROM llm_calls "
            f"WHERE {where} AND {_WASTED} GROUP BY day", args)}

        # Infra is a fixed monthly cost. One user's share is their share of the window's model time.
        infra_window = prices.infra_monthly_usd * days / DAYS_PER_MONTH
        share = 1.0
        if user is not None:
            org = self._rows("SELECT COALESCE(SUM(latency_ms),0) FROM llm_calls WHERE day >= ?", (first,))[0][0]
            mine = self._rows(f"SELECT COALESCE(SUM(latency_ms),0) FROM llm_calls WHERE {where}", args)[0][0]
            share = mine / org if org else 0.0
        infra_day = infra_window * share / days

        def day_row(d: str) -> dict[str, Any]:
            m = sums(v for v in money.values() if v["day"] == d)
            return {"day": d, **as_usage(per_day.get(d, zero)), **m, "infra_usd": round(infra_day, 4),
                    "net_usd": round(m["avoided_usd"] - m["overhead_usd"] - infra_day, 4)}

        by_day = [day_row(d) for d in day_list]

        per_user = merge(
            self._rows(f"SELECT user, {_LLM_AGG} FROM llm_calls WHERE {where} GROUP BY user", args),
            self._rows(f"SELECT user, {_TOOL_AGG} FROM tool_calls WHERE {where} GROUP BY user", args))
        job_counts = dict(self._rows(
            f"SELECT user, COUNT(DISTINCT job_id) FROM llm_calls WHERE {where} GROUP BY user", args))
        for m in all_money.values():
            per_user.setdefault(m["user"], list(zero))

        def user_row(u: str, r: list) -> dict[str, Any]:
            m = sums(v for v in money.values() if v["user"] == u)
            return {"user": u, "jobs": job_counts.get(u, 0), **as_usage(r), **m,
                    "net_usd": round(m["avoided_usd"] - m["overhead_usd"], 4)}

        by_user = sorted((user_row(u, r) for u, r in per_user.items()),
                         key=lambda r: (-r["total_tokens"], r["user"]))

        jobs = self._rows(f"SELECT j.job_id, j.user, j.session_id, j.label, j.created, j.finished, j.state "
                          f"FROM jobs j WHERE {jwhere} ORDER BY j.created DESC LIMIT 100", jargs)
        per_job: dict[Any, list] = {}
        if jobs:
            ids = tuple(j[0] for j in jobs)
            marks = ",".join("?" * len(ids))
            per_job = merge(
                self._rows(f"SELECT job_id, {_LLM_AGG} FROM llm_calls WHERE job_id IN ({marks}) GROUP BY job_id", ids),
                self._rows(f"SELECT job_id, {_TOOL_AGG} FROM tool_calls WHERE job_id IN ({marks}) GROUP BY job_id", ids))

        def job_row(j: tuple) -> dict[str, Any]:
            job_id, u, sid, label, created, finished, state = j
            m = {k: v for k, v in all_money[job_id].items() if k not in ("user", "day", "state")}
            return {"job_id": job_id, "user": u, "session_id": sid, "label": label, "created": created,
                    "finished": finished, "state": state, **as_usage(per_job.get(job_id, zero)), **m}

        recent_jobs = [job_row(j) for j in jobs]

        totals = [sum(r[i] for r in per_day.values()) for i in range(7)] if per_day else zero
        total_usage = as_usage(totals)
        orch_total = orchestrator_dict(self._rows(
            "SELECT COALESCE(SUM(o.input_tokens),0), COALESCE(SUM(o.cache_write_tokens),0), "
            "COALESCE(SUM(o.cache_read_tokens),0), COALESCE(SUM(o.output_tokens),0), COALESCE(SUM(o.turns),0), "
            f"COUNT(*) FROM orchestrator_usage o JOIN jobs j ON j.job_id = o.job_id WHERE {jwhere}", jargs)[0], prices)
        m = sums(money.values())
        infra = round(infra_window * share, 4)
        settled = [v for v in all_money.values() if v["state"] in ("done", "failed", "cancelled")]
        outcomes = {o: 0 for o in (*OUTCOMES, "unknown")}
        for v in settled:
            outcomes[v["outcome"] or "unknown"] += 1
        accepted = [v for v in all_money.values() if v["outcome"] == "accepted"]
        net = {
            "method": "calibrated" if prices.calibrated else "legacy",
            "avoided_base_usd": prices.avoided_base_usd,
            "avoided_usd_per_line": prices.avoided_usd_per_line,
            "counterfactual_factor": prices.counterfactual_factor,
            "gross_usd": total_usage["est_savings_usd"],
            "wasted_usd": round(sum(wasted_day.values()), 4),
            **m,
            "orchestrator": orch_total,
            "infra_monthly_usd": prices.infra_monthly_usd,
            "infra_share": round(share, 4),
            "infra_usd": infra,
            "net_usd": round(m["avoided_usd"] - m["overhead_usd"] - infra, 4),
            "lines_accepted": int(sum((v["lines_added"] or 0) + (v["lines_deleted"] or 0) for v in accepted)),
            "accepted_without_stats": sum(1 for v in accepted if v["lines_added"] is None),
            "outcomes": outcomes,
            "revisions": int(sum(v["revisions"] or 0 for v in settled)),
            "check_rounds": int(sum(v["check_rounds"] or 0 for v in settled)),
            "auto_approved": sum(1 for v in all_money.values() if v["auto_approved"]),
            "jobs_settled": len(settled),
            "pre_v2": {**(lm := sums(legacy)), "jobs": len(legacy),
                       "net_usd": round(lm["avoided_usd"] - lm["overhead_usd"], 4)},
        }
        return {"days": days, "totals": total_usage, "net": net, "by_day": by_day, "by_user": by_user,
                "recent_jobs": recent_jobs}
