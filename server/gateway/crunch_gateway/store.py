"""In-memory sessions and jobs. Every lookup is scoped to the requesting user.

A lookup with the wrong owner raises NotFound (not Forbidden) so IDs from other users
are indistinguishable from IDs that don't exist.
"""

import asyncio
import secrets
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable

from .usage import Prices, Usage


class NotFound(Exception):
    pass


class JobState(StrEnum):
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    CODING = "coding"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


TRACE_CAP = 5000
ACTIVE_STATES = {JobState.PLANNING, JobState.CODING}
# States in which a waiting client should be woken up.
TERMINAL_STATES = {JobState.DONE, JobState.FAILED, JobState.CANCELLED}
SETTLED_STATES = {JobState.AWAITING_APPROVAL, JobState.DONE, JobState.FAILED, JobState.CANCELLED}


def new_id() -> str:
    return secrets.token_hex(16)


@dataclass
class Session:
    id: str
    owner: str
    label: str
    container_id: str
    created: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def touch(self) -> None:
        self.last_used = time.time()


@dataclass
class Job:
    id: str
    owner: str
    session_id: str
    task: str
    require_plan: bool
    state: JobState = JobState.PLANNING
    plan: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    inbox: list[str] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    runner: asyncio.Task | None = None
    approved: bool = False
    label: str = ""
    phase: str = "plan"
    trace: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Usage] = field(default_factory=lambda: {"plan": Usage(), "code": Usage()})
    next_seq: int = 0
    # Set (and replaced) on every trace entry, so live streams wake up. `changed` stays state-only for /wait.
    activity: asyncio.Event = field(default_factory=asyncio.Event)
    # The planner's acceptance contract (all optional; empty = the original, unchecked flow).
    checks: list[str] = field(default_factory=list)      # shell commands that must pass before `finish` is accepted
    scope: list[str] = field(default_factory=list)       # globs of the files the job is expected to change
    test_cases: str = ""                                 # tests-first: the model writes these tests, planner reviews
    auto_approve: bool = False                           # approve plans without the planner when nothing needs it
    max_check_rounds: int = 3                            # failed-check rounds sent back to the model before giving up
    auto_approved: bool = False
    approve_next: bool = False   # the planner approved with test corrections: approve the plan once they're applied
    check_bounces: int = 0
    check_runs: int = 0
    verification: dict[str, Any] | None = None
    protected: dict[str, bytes] = field(default_factory=dict)  # approved test files, restored before every check
    # Called after every state change (the app uses it to keep the usage ledger's job row current).
    on_state: Callable[["Job"], None] | None = None
    traced_state: str | None = None

    def set_state(self, state: JobState) -> None:
        self.state = state
        self.updated = time.time()
        self.changed.set()
        self.changed = asyncio.Event()
        if state.value != self.traced_state:  # app and agent may both set the same state
            self.traced_state = state.value
            self.add("state", state=state.value)
        if self.on_state:
            self.on_state(self)

    def log(self, line: str) -> None:
        self.events.append(line[:300])
        del self.events[:-200]
        self.updated = time.time()

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "session_id": self.session_id,
            "state": self.state.value,
            "plan": self.plan,
            "result": self.result,
            "verification": self.verification,
            "auto_approved": self.auto_approved,
            "error": self.error,
            "recent_events": self.events[-15:],
            "steps": len(self.events),
        }

    def add(self, kind: str, **fields: Any) -> dict[str, Any]:
        """Append a trace entry (kept in memory only) and wake live streams."""
        entry = {"seq": self.next_seq, "ts": time.time(), "phase": self.phase, "kind": kind, **fields}
        self.next_seq += 1
        self.trace.append(entry)
        del self.trace[:-TRACE_CAP]
        self.updated = entry["ts"]
        self.wake()
        return entry

    def wake(self) -> None:
        self.activity.set()
        self.activity = asyncio.Event()

    def total_usage(self) -> Usage:
        return self.usage["plan"] + self.usage["code"]

    def summary(self, prices: Prices) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "session_id": self.session_id,
            "owner": self.owner,
            "label": self.label,
            "state": self.state.value,
            "phase": self.phase,
            "task": self.task,
            "plan": self.plan,
            "result": self.result,
            "verification": self.verification,
            "auto_approved": self.auto_approved,
            "error": self.error,
            "created": self.created,
            "updated": self.updated,
            "next_seq": self.next_seq,
            "usage": {
                "total": self.total_usage().to_dict(prices),
                "plan": self.usage["plan"].to_dict(prices),
                "code": self.usage["code"].to_dict(prices),
            },
        }


class Store:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._jobs: dict[str, Job] = {}

    # sessions
    def add_session(self, s: Session) -> None:
        self._sessions[s.id] = s

    def session(self, user: str, session_id: str) -> Session:
        s = self._sessions.get(session_id)
        if s is None or s.owner != user:
            raise NotFound("session")
        return s

    def session_by_label(self, user: str, label: str) -> Session | None:
        return next((s for s in self._sessions.values() if s.owner == user and s.label == label), None)

    def remove_session(self, session_id: str) -> Session | None:
        for j in [j for j in self._jobs.values() if j.session_id == session_id]:
            del self._jobs[j.id]
            j.wake()  # live streams notice the job is gone
        return self._sessions.pop(session_id, None)

    def sessions_of(self, user: str) -> list[Session]:
        return [s for s in self._sessions.values() if s.owner == user]

    def all_sessions(self) -> list[Session]:
        return list(self._sessions.values())

    # jobs
    def add_job(self, j: Job) -> None:
        self._jobs[j.id] = j

    def job(self, user: str, job_id: str) -> Job:
        j = self._jobs.get(job_id)
        if j is None or j.owner != user:
            raise NotFound("job")
        return j

    def jobs_of(self, user: str) -> list[Job]:
        return [j for j in self._jobs.values() if j.owner == user]

    def jobs_in_session(self, session_id: str) -> list[Job]:
        return [j for j in self._jobs.values() if j.session_id == session_id]

    # Read-only lookups for observability: owners see their own records, admins see everyone's.
    def thread(self, user: str, admin: bool, session_id: str) -> Session:
        s = self._sessions.get(session_id)
        if s is None or (s.owner != user and not admin):
            raise NotFound("session")
        return s

    def job_for(self, user: str, admin: bool, job_id: str) -> Job:
        j = self._jobs.get(job_id)
        if j is None or (j.owner != user and not admin):
            raise NotFound("job")
        return j

    def has_job(self, job_id: str) -> bool:
        return job_id in self._jobs

    def all_jobs(self) -> list[Job]:
        return list(self._jobs.values())
