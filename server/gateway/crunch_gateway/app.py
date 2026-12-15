import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import context
from .agent import Agent
from .auth import USER_NAME, KeyStore, Viewer, current_admin, current_user, viewer
from .config import Settings
from .llm import LLMClient
from .sandbox import SandboxError
from .store import ACTIVE_STATES, TERMINAL_STATES, SETTLED_STATES, Job, JobState, NotFound, Session, Store, new_id
from .usage import OUTCOMES, PARTS, Ledger, Prices, Usage

log = logging.getLogger("crunch")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s: Settings = getattr(app.state, "settings", None) or Settings()
    if not s.cache_salt_secret:
        raise RuntimeError("CRUNCH_CACHE_SALT_SECRET must be set")
    app.state.settings = s
    app.state.keys = getattr(app.state, "keys", None) or KeyStore(s.keys_file)
    app.state.llm = getattr(app.state, "llm", None) or LLMClient(s)
    if getattr(app.state, "sandboxes", None) is None:
        from .sandbox import DockerSandboxes

        app.state.sandboxes = DockerSandboxes(s)
        removed = await asyncio.to_thread(app.state.sandboxes.remove_orphans)
        log.info("removed %d orphaned sandboxes", removed)
    app.state.store = Store()
    app.state.ledger = getattr(app.state, "ledger", None) or Ledger(s.metrics_db)
    app.state.agent = Agent(s, app.state.llm, app.state.sandboxes, app.state.ledger)
    reaper = asyncio.create_task(_reap(app))
    yield
    reaper.cancel()
    for sess in app.state.store.all_sessions():
        await app.state.sandboxes.destroy(sess.container_id)
    if hasattr(app.state.llm, "aclose"):
        await app.state.llm.aclose()


app = FastAPI(title="crunch gateway", lifespan=lifespan)
app.include_router(context.router)


@app.exception_handler(NotFound)
async def _not_found(_: Request, exc: NotFound):
    return JSONResponse({"detail": f"{exc} not found"}, status_code=404)


@app.exception_handler(SandboxError)
async def _sandbox_error(_: Request, exc: SandboxError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


def st(request: Request) -> Any:
    return request.app.state


# ---- health / OpenAI-compatible passthrough ---------------------------------

@app.get("/health")
async def health(request: Request):
    llm = st(request).llm
    return {"gateway": "ok", "vllm": "ok" if await llm.healthy() else "down",
            "llm_in_flight": llm.queue.in_flight, "llm_queued": llm.queue.queued()}


@app.get("/v1/me")
async def me(request: Request, user: str = Depends(current_user)):
    store: Store = st(request).store
    return {
        "user": user,
        "admin": st(request).keys.is_admin(user),
        "sessions": [{"session_id": s.id, "label": s.label, "idle_seconds": int(time.time() - s.last_used)}
                     for s in store.sessions_of(user)],
        "jobs": [{"job_id": j.id, "session_id": j.session_id, "state": j.state.value} for j in store.jobs_of(user)],
    }


@app.get("/v1/models")
async def models(request: Request, user: str = Depends(current_user)):
    return await st(request).llm.models()


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, user: str = Depends(current_user)):
    """Plain OpenAI-compatible access to the local model (salted and rate-limited per user)."""
    payload = await request.json()
    llm = st(request).llm
    if payload.get("stream"):
        return StreamingResponse(llm.chat_stream(user, payload), media_type="text/event-stream")
    return await llm.chat(user, payload)


# ---- sessions ---------------------------------------------------------------

class OpenSession(BaseModel):
    label: str = Field(min_length=1, max_length=200)


class ExecBody(BaseModel):
    command: str
    timeout_seconds: int = Field(default=300, ge=1, le=1800)


@app.post("/v1/sessions")
async def open_session(body: OpenSession, request: Request, user: str = Depends(current_user)):
    if not USER_NAME.match(user):
        raise HTTPException(400, "invalid user name")
    store: Store = st(request).store
    existing = store.session_by_label(user, body.label)
    if existing:
        existing.touch()
        return {"session_id": existing.id, "created": False}
    sid = new_id()
    cid = await st(request).sandboxes.create(user, sid)
    store.add_session(Session(id=sid, owner=user, label=body.label, container_id=cid))
    return {"session_id": sid, "created": True}


@app.delete("/v1/sessions/{session_id}")
async def close_session(session_id: str, request: Request, user: str = Depends(current_user)):
    store: Store = st(request).store
    sess = store.session(user, session_id)
    for j in store.jobs_in_session(sess.id):
        if j.runner and not j.runner.done():
            j.runner.cancel()
    store.remove_session(sess.id)
    await st(request).sandboxes.destroy(sess.container_id)
    return {"closed": True}


@app.post("/v1/sessions/{session_id}/sync")
async def sync_session(session_id: str, request: Request, user: str = Depends(current_user)):
    """Body: a tar(.gz) of the user's worktree (non-ignored files). Mirrors it into /workspace."""
    s = st(request)
    sess = s.store.session(user, session_id)
    if any(j.state in ACTIVE_STATES for j in s.store.jobs_in_session(sess.id)):
        raise HTTPException(409, "a job is running in this session; wait for it to settle first")
    archive = await request.body()
    if len(archive) > s.settings.max_upload_bytes:
        raise HTTPException(413, "upload too large")
    async with sess.lock:
        sess.touch()
        return await s.sandboxes.sync(sess.container_id, archive)


@app.get("/v1/sessions/{session_id}/patch", response_class=PlainTextResponse)
async def session_patch(session_id: str, request: Request, user: str = Depends(current_user)):
    s = st(request)
    sess = s.store.session(user, session_id)
    sess.touch()
    return await s.sandboxes.patch(sess.container_id)


@app.post("/v1/sessions/{session_id}/exec")
async def session_exec(session_id: str, body: ExecBody, request: Request, user: str = Depends(current_user)):
    s = st(request)
    sess = s.store.session(user, session_id)
    sess.touch()
    r = await s.sandboxes.exec(sess.container_id, body.command, body.timeout_seconds)
    return {"exit_code": r.exit_code, "output": r.output[-60000:]}


# ---- jobs -------------------------------------------------------------------

class NewJob(BaseModel):
    session_id: str
    task: str = Field(min_length=1)
    require_plan: bool = True
    # Optional contract, enforced by the gateway (see agent.py). Defaults keep the original flow.
    checks: list[str] = Field(default_factory=list, max_length=20)
    scope: list[str] = Field(default_factory=list, max_length=200)
    test_cases: str = ""
    auto_approve: bool = False
    max_check_rounds: int = Field(default=3, ge=0, le=10)


class Respond(BaseModel):
    approve: bool
    message: str = ""


class Revise(BaseModel):
    message: str = Field(min_length=1)


def _run(job: Job, coro) -> None:
    job.runner = asyncio.create_task(coro)


@app.post("/v1/jobs")
async def create_job(body: NewJob, request: Request, user: str = Depends(current_user)):
    s = st(request)
    sess = s.store.session(user, body.session_id)
    open_jobs = [j for j in s.store.jobs_of(user) if j.state in ACTIVE_STATES | {JobState.AWAITING_APPROVAL}]
    if len(open_jobs) >= s.settings.max_active_jobs_per_user:
        raise HTTPException(429, f"you already have {len(open_jobs)} open jobs")
    if any(j.session_id == sess.id for j in open_jobs):
        raise HTTPException(409, "this session already has an open job; use one worktree/session per parallel task")
    job = Job(id=new_id(), owner=user, session_id=sess.id, task=body.task, require_plan=body.require_plan,
              checks=[c for c in body.checks if c.strip()], scope=[g for g in body.scope if g.strip()],
              test_cases=body.test_cases.strip(), auto_approve=body.auto_approve,
              max_check_rounds=body.max_check_rounds)
    job.label = sess.label
    job.state = JobState.PLANNING if body.require_plan or job.test_cases else JobState.CODING
    _track(job, s.ledger)
    s.store.add_job(job)
    _run(job, s.agent.start(job, sess))
    return job.public()


@app.get("/v1/jobs/{job_id}")
async def get_job(job_id: str, request: Request, user: str = Depends(current_user)):
    return st(request).store.job(user, job_id).public()


@app.get("/v1/jobs/{job_id}/wait")
async def wait_job(job_id: str, request: Request, timeout: float = 240, user: str = Depends(current_user)):
    """Long-poll until the job needs the planner (plan ready, done, failed) or the timeout passes."""
    job = st(request).store.job(user, job_id)
    deadline = time.monotonic() + min(max(timeout, 1), 900)
    while job.state not in SETTLED_STATES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(job.changed.wait(), remaining)
        except asyncio.TimeoutError:
            break
    return job.public()


@app.post("/v1/jobs/{job_id}/respond")
async def respond(job_id: str, body: Respond, request: Request, user: str = Depends(current_user)):
    s = st(request)
    job = s.store.job(user, job_id)
    if job.state != JobState.AWAITING_APPROVAL:
        raise HTTPException(409, f"job is {job.state.value}, not awaiting approval")
    sess = s.store.session(user, job.session_id)
    if body.approve and body.message and job.test_cases and (job.plan or {}).get("test_files"):
        # Notes on the tests must land before they are locked, not after.
        job.add("planner", action="approve", text=body.message)
        job.set_state(JobState.PLANNING)
        _run(job, s.agent.approve_with_fixes(job, sess, body.message))
    elif body.approve:
        job.approved = True
        job.add("planner", action="approve", text=body.message)
        job.set_state(JobState.CODING)
        _run(job, s.agent.code(job, sess, body.message))
    else:
        if not body.message:
            raise HTTPException(400, "message is required when not approving")
        job.add("planner", action="replan", text=body.message)
        job.set_state(JobState.PLANNING)
        _run(job, s.agent.replan(job, sess, body.message))
    return job.public()


@app.post("/v1/jobs/{job_id}/revise")
async def revise(job_id: str, body: Revise, request: Request, user: str = Depends(current_user)):
    s = st(request)
    job = s.store.job(user, job_id)
    if job.state not in (JobState.DONE, JobState.FAILED):
        raise HTTPException(409, f"job is {job.state.value}; revise only after it is done or failed")
    sess = s.store.session(user, job.session_id)
    job.error = None
    if s.ledger:
        s.ledger.add_revision(job.id)
    job.add("planner", action="revise", text=body.message)
    job.set_state(JobState.CODING)
    _run(job, s.agent.revise(job, sess, body.message))
    return job.public()


@app.post("/v1/jobs/{job_id}/cancel")
async def cancel(job_id: str, request: Request, user: str = Depends(current_user)):
    job = st(request).store.job(user, job_id)
    if job.runner and not job.runner.done():
        job.runner.cancel()
    job.set_state(JobState.CANCELLED)
    return job.public()


class TokenCounts(BaseModel):
    input_tokens: int = Field(ge=0)
    cache_write_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    turns: int = Field(ge=0)


class OrchestratorUsage(TokenCounts):
    """Claude's own usage on this job, in Anthropic's shape, as cumulative totals for the job's window.

    `parts` splits it by what the turns did (bridges that predate it send totals only):
    mechanics (crunch calls, polling, git housekeeping), review (the planner's first look at the tests or the
    result), rework (revision rounds and code Claude wrote itself after delegating)."""
    parts: dict[str, TokenCounts] | None = None


class Outcome(BaseModel):
    outcome: str
    # The accepted change as the engineer kept it (worktree vs the commit the job started from).
    files_changed: int | None = Field(default=None, ge=0)
    lines_added: int | None = Field(default=None, ge=0)
    lines_deleted: int | None = Field(default=None, ge=0)


def _ledger_job(request: Request, user: str, job_id: str) -> Ledger:
    """Accounting endpoints outlive the in-memory job (sessions get reaped), so ownership comes from the ledger."""
    ledger: Ledger | None = st(request).ledger
    if ledger is None or ledger.job_owner(job_id) != user:
        raise HTTPException(404, "job not found")
    return ledger


@app.put("/v1/jobs/{job_id}/orchestrator-usage")
async def put_orchestrator_usage(job_id: str, body: OrchestratorUsage, request: Request,
                                 user: str = Depends(current_user)):
    if body.parts and not set(body.parts) <= set(PARTS):
        raise HTTPException(400, f"parts must be among {', '.join(PARTS)}")
    ledger = _ledger_job(request, user, job_id)
    ledger.set_orchestrator(user, job_id, body.input_tokens, body.cache_write_tokens, body.cache_read_tokens,
                            body.output_tokens, body.turns)
    if body.parts is not None:
        ledger.set_orchestrator_parts(job_id, {k: v.model_dump() for k, v in body.parts.items()})
    return {"ok": True}


@app.put("/v1/jobs/{job_id}/outcome")
async def put_outcome(job_id: str, body: Outcome, request: Request, user: str = Depends(current_user)):
    if body.outcome not in OUTCOMES:
        raise HTTPException(400, f"outcome must be one of {', '.join(OUTCOMES)}")
    _ledger_job(request, user, job_id).set_outcome(job_id, body.outcome, files_changed=body.files_changed,
                                                   lines_added=body.lines_added, lines_deleted=body.lines_deleted)
    return {"ok": True}


# ---- housekeeping -----------------------------------------------------------

async def _reap(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            store: Store = app.state.store
            ttl = app.state.settings.session_ttl_seconds
            now = time.time()
            for sess in store.all_sessions():
                busy = any(j.state in ACTIVE_STATES for j in store.jobs_in_session(sess.id))
                if not busy and now - sess.last_used > ttl:
                    log.info("reaping idle session %s of %s", sess.id, sess.owner)
                    store.remove_session(sess.id)
                    await app.state.sandboxes.destroy(sess.container_id)
            await context.reap(app)
        except Exception:  # noqa: BLE001
            log.exception("reaper failed")


def _track(job: Job, ledger: Ledger | None) -> None:
    """Keep the ledger's row for this job current (counts and ids only, never content)."""
    if ledger is None:
        return

    def write(j: Job) -> None:
        finished = time.time() if j.state in TERMINAL_STATES else None
        try:
            ledger.upsert_job(j.id, j.owner, j.session_id, j.label, j.created, j.state.value, finished)
        except Exception:  # noqa: BLE001 - metrics must never break a job
            log.exception("ledger write failed for job %s", j.id)

    job.on_state = write
    write(job)


# ---- observability (read-only; owners see their own, admins see everyone's) ---

def _prices(request: Request) -> Prices:
    return st(request).settings.prices


def _audit(v: Viewer, owner: str, what: str, ident: str) -> None:
    if v.user != owner:
        log.info("admin %s viewed %s %s of %s", v.user, what, ident, owner)


def _thread(request: Request, sess: Session) -> dict[str, Any]:
    prices = _prices(request)
    jobs = sorted(st(request).store.jobs_in_session(sess.id), key=lambda j: j.created)
    latest = jobs[-1] if jobs else None
    usage = sum((j.total_usage() for j in jobs), Usage())
    return {
        "session_id": sess.id,
        "owner": sess.owner,
        "label": sess.label,
        "created": sess.created,
        "last_used": sess.last_used,
        "idle_seconds": int(time.time() - sess.last_used),
        "state": latest.state.value if latest else "idle",
        "active_job_id": latest.id if latest else None,
        "jobs": [j.summary(prices) for j in jobs],
        "usage": usage.to_dict(prices),
    }


@app.get("/v1/threads")
async def list_threads(request: Request, all: bool = False, v: Viewer = Depends(viewer)):
    store: Store = st(request).store
    if all and not v.admin:
        raise HTTPException(403, "admin only")
    sessions = store.all_sessions() if all else store.sessions_of(v.user)

    def activity(sess: Session) -> float:
        return max([sess.last_used] + [j.updated for j in store.jobs_in_session(sess.id)])

    return {"threads": [_thread(request, s) for s in sorted(sessions, key=activity, reverse=True)]}


@app.get("/v1/threads/{session_id}")
async def get_thread(session_id: str, request: Request, v: Viewer = Depends(viewer)):
    sess = st(request).store.thread(v.user, v.admin, session_id)
    _audit(v, sess.owner, "thread", sess.id)
    return _thread(request, sess)


@app.get("/v1/threads/{session_id}/diff", response_class=PlainTextResponse)
async def thread_diff(session_id: str, request: Request, v: Viewer = Depends(viewer)):
    s = st(request)
    sess = s.store.thread(v.user, v.admin, session_id)
    _audit(v, sess.owner, "diff of thread", sess.id)
    return await s.sandboxes.patch(sess.container_id)


MAX_VIEW_BYTES = 1024 * 1024


@app.get("/v1/threads/{session_id}/file")
async def thread_file(session_id: str, path: str, request: Request, v: Viewer = Depends(viewer)):
    s = st(request)
    sess = s.store.thread(v.user, v.admin, session_id)
    _audit(v, sess.owner, "file in thread", sess.id)
    try:
        data = await s.sandboxes.read_file(sess.container_id, path)
    except (SandboxError, KeyError, FileNotFoundError):
        raise HTTPException(400, "no such file or invalid path")
    if len(data) > MAX_VIEW_BYTES:
        raise HTTPException(400, "file is larger than 1 MB")
    try:
        return {"path": path, "content": data.decode("utf-8")}
    except UnicodeDecodeError:
        raise HTTPException(400, "binary file")


@app.get("/v1/jobs/{job_id}/trace")
async def job_trace(job_id: str, request: Request, since: int = 0, limit: int = 1000, v: Viewer = Depends(viewer)):
    job = st(request).store.job_for(v.user, v.admin, job_id)
    _audit(v, job.owner, "trace of job", job.id)
    limit = max(1, min(limit, 5000))
    entries = [e for e in job.trace if e["seq"] >= since][:limit]
    return {"job_id": job.id, "state": job.state.value, "next_seq": job.next_seq,
            "usage": job.summary(_prices(request))["usage"], "entries": entries}


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


SSE_PING_SECONDS = 15.0


@app.get("/v1/jobs/{job_id}/stream")
async def job_stream(job_id: str, request: Request, since: int = 0, v: Viewer = Depends(viewer)):
    store: Store = st(request).store
    job = store.job_for(v.user, v.admin, job_id)
    _audit(v, job.owner, "live stream of job", job.id)
    prices = _prices(request)

    async def events():
        cursor, first = max(0, since), True
        while True:
            if not store.has_job(job.id):
                yield _sse("end", {"job_id": job.id})
                return
            # Grab the wake-up event before reading, so an entry added after the read still wakes us.
            woken = job.activity
            fresh = [e for e in job.trace if e["seq"] >= cursor]
            for e in fresh:
                yield _sse("entry", e)
            if fresh:
                cursor = fresh[-1]["seq"] + 1
            if first or any(e["kind"] in ("state", "assistant") for e in fresh):
                yield _sse("job", job.summary(prices))
                first = False
            try:
                await asyncio.wait_for(woken.wait(), SSE_PING_SECONDS)
            except asyncio.TimeoutError:
                yield ": ping\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/v1/usage")
async def my_usage(request: Request, days: int = 30, user: str = Depends(current_user)):
    return st(request).ledger.report(days, user, _prices(request))


@app.get("/v1/admin/usage")
async def admin_usage(request: Request, days: int = 30, user: str | None = None, _: str = Depends(current_admin)):
    return st(request).ledger.report(days, user or None, _prices(request))


@app.get("/v1/admin/overview")
async def admin_overview(request: Request, _: str = Depends(current_admin)):
    s = st(request)
    store: Store = s.store
    jobs = store.all_jobs()
    by_state: dict[str, int] = {}
    for j in jobs:
        by_state[j.state.value] = by_state.get(j.state.value, 0) + 1
    live = sum((j.total_usage() for j in jobs), Usage())
    return {
        "vllm": "ok" if await s.llm.healthy() else "down",
        "users": s.keys.users(),
        "users_active": len({sess.owner for sess in store.all_sessions()}),
        "sessions": len(store.all_sessions()),
        "jobs_by_state": by_state,
        "live_usage": live.to_dict(_prices(request)),
    }
