"""MCP server that lets Claude Code hand implementation work to the local model.

Flow: crunch_delegate -> crunch_wait (plan) -> crunch_respond -> crunch_wait (done, patch applied)
      -> review/test locally -> crunch_revise -> crunch_wait ...
"""

import json
import logging
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

from . import claude_usage, config, context, worktree
from .fmt import as_list

mcp = MCPServer(
    "crunch",
    instructions=(
        "crunch is opt-in. Use these tools only when the session context says crunch is enabled for "
        "the repository (`crunch enable`) or the user explicitly asked to use crunch in this session. "
        "Otherwise don't call them."
    ),
)
JOBS_FILE = config.STATE_DIR / "jobs.json"
log = logging.getLogger("crunch")
OUTCOMES = ("accepted", "redone", "abandoned")
_context_sync: context.ContextSync | None = None


def _client() -> httpx.AsyncClient:
    cfg = config.load()
    return httpx.AsyncClient(
        base_url=cfg.url,
        headers={"Authorization": f"Bearer {cfg.key}"},
        timeout=httpx.Timeout(960, connect=10),
    )


async def _call(method: str, path: str, **kw) -> Any:
    async with _client() as c:
        r = await c.request(method, path, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"crunch server {r.status_code}: {r.text[:1000]}")
    return r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text


def _collect_context(root: Path, session_id: str) -> None:
    """Keep the sandbox's /context filled from this machine while the session is hot (runs in the background)."""
    global _context_sync
    if _context_sync is None:
        _context_sync = context.ContextSync(_call, context.load_context_config(config.load().context))
    _context_sync.ensure(root, session_id)


def _jobs() -> dict[str, dict]:
    return json.loads(JOBS_FILE.read_text(encoding="utf-8")) if JOBS_FILE.exists() else {}


def _save_job(job_id: str, **fields) -> dict:
    jobs = _jobs()
    jobs.setdefault(job_id, {}).update(fields)
    JOBS_FILE.parent.mkdir(parents=True, exist_ok=True)
    JOBS_FILE.write_text(json.dumps(jobs, indent=1), encoding="utf-8")
    return jobs[job_id]


async def _report_claude_usage(job_id: str) -> None:
    """Send Claude's own tokens for this job to the gateway (counts only). Never fails the calling tool."""
    local = _jobs().get(job_id)
    if not local:
        return
    try:
        hint = Path(local["transcript"]) if local.get("transcript") else None
        usage, path = claude_usage.job_usage(job_id, local.get("created", 0), hint)
        if path is None or usage.turns == 0:
            return
        if str(path) != local.get("transcript"):
            _save_job(job_id, transcript=str(path))
        await _call("PUT", f"/v1/jobs/{job_id}/orchestrator-usage", json=usage.as_dict())
    except Exception:  # noqa: BLE001 - accounting must never break delegation
        log.exception("could not report Claude usage for job %s", job_id)


async def _session_for(root: Path) -> str:
    return (await _call("POST", "/v1/sessions", json={"label": str(root)}))["session_id"]


async def _sync(root: Path, session_id: str) -> str:
    packed = worktree.pack(root)
    res = await _call("POST", f"/v1/sessions/{session_id}/sync", content=packed.archive,
                      headers={"Content-Type": "application/gzip"})
    note = f"synced {res['files']} files ({res['deleted']} removed)"
    if packed.skipped:
        note += f"; skipped {len(packed.skipped)}: {', '.join(packed.skipped[:10])}"
    return note


_as_list = as_list


def _render(job: dict, extra: str = "") -> str:
    lines = [f"job {job['job_id']}: {job['state']}"]
    if job["state"] == "awaiting_approval" and job.get("plan"):
        p = job["plan"]
        lines += ["", "PLAN FROM LOCAL MODEL", f"understanding: {p.get('understanding', '')}",
                  f"approach: {p.get('approach', '')}",
                  f"files_to_change: {', '.join(_as_list(p.get('files_to_change')))}"]
        if p.get("questions"):
            lines += ["questions:"] + [f"  - {q}" for q in _as_list(p["questions"])]
        if p.get("risks"):
            lines += ["risks:"] + [f"  - {q}" for q in _as_list(p["risks"])]
        lines += ["", "Next: crunch_respond(job_id, approve=true, message=<answers/corrections>) "
                  "or approve=false with what to change."]
    if job["state"] == "done" and job.get("result"):
        r = job["result"]
        lines += ["", f"summary: {r.get('summary', '')}"]
        for k in ("commands_run", "open_issues"):
            if r.get(k):
                lines += [f"{k}:"] + [f"  - {x}" for x in _as_list(r[k])]
    if job.get("error"):
        lines += ["", f"error: {job['error']}"]
    if job["state"] in ("planning", "coding"):
        lines += ["", "still working; recent steps:"] + [f"  {e}" for e in job.get("recent_events", [])[-5:]]
        lines += ["Call crunch_wait again (do other work in the meantime if you can)."]
    if extra:
        lines += ["", extra]
    return "\n".join(lines)


@mcp.tool()
async def crunch_delegate(worktree_path: str, task: str, require_plan: bool = True) -> str:
    """Hand an implementation task to the local coding model.

    The worktree (all non-ignored files) is uploaded to a private sandbox on the model server,
    so commit or save everything the model should see first. Returns immediately with a job id;
    call crunch_wait to get the model's plan (require_plan=true) or its finished result.
    Only one open job per worktree: use separate worktrees for parallel tasks.

    task: a self-contained spec. Include goal, files/symbols to touch, interfaces and types,
    conventions to follow, acceptance criteria, and what NOT to change.
    """
    root = worktree.toplevel(worktree_path)
    sid = await _session_for(root)
    note = await _sync(root, sid)
    job = await _call("POST", "/v1/jobs", json={"session_id": sid, "task": task, "require_plan": require_plan})
    _save_job(job["job_id"], root=str(root), session_id=sid, applied=False, created=claude_usage.now())
    _collect_context(root, sid)
    return _render(job, note)


@mcp.tool()
async def crunch_wait(job_id: str, timeout_seconds: int = 240) -> str:
    """Wait until the job needs you (plan ready, done or failed) or the timeout passes.

    When the job is done, the model's changes are applied to the worktree as uncommitted
    changes and a diffstat is returned. Review with `git diff` and run tests locally.
    """
    job = await _call("GET", f"/v1/jobs/{job_id}/wait", params={"timeout": timeout_seconds})
    await _report_claude_usage(job_id)
    extra = ""
    local = _jobs().get(job_id)
    if local and job["state"] in ("planning", "coding", "awaiting_approval"):
        _collect_context(Path(local["root"]), local["session_id"])
    if job["state"] == "done" and local and not local.get("applied"):
        root = Path(local["root"])
        patch = await _call("GET", f"/v1/sessions/{local['session_id']}/patch")
        n = local.get("round", 0) + 1
        res = worktree.apply_patch(root, patch, config.STATE_DIR / "patches" / f"{job_id}-{n}.patch")
        _save_job(job_id, applied=True, round=n)
        extra = (f"changes applied to {root}:\n{res.stat}" if res.ok
                 else f"WARNING: {res.detail}\n{res.stat}")
    return _render(job, extra)


@mcp.tool()
async def crunch_respond(job_id: str, approve: bool, message: str = "") -> str:
    """Answer the local model's plan. approve=true starts coding (message = answers/corrections);
    approve=false sends it back to re-plan (message required)."""
    job = await _call("POST", f"/v1/jobs/{job_id}/respond", json={"approve": approve, "message": message})
    await _report_claude_usage(job_id)
    return _render(job)


@mcp.tool()
async def crunch_revise(job_id: str, message: str) -> str:
    """Send review feedback (failing tests, bugs, missed requirements) to the local model on a finished job.

    The current worktree (including your own edits, e.g. new tests) is re-synced first, so the model
    works on top of it. Keep the message specific: failing test names, error excerpts, file:line.
    """
    local = _jobs().get(job_id)
    if not local:
        raise RuntimeError("unknown job id on this machine")
    note = await _sync(Path(local["root"]), local["session_id"])
    job = await _call("POST", f"/v1/jobs/{job_id}/revise", json={"message": message})
    _save_job(job_id, applied=False)
    await _report_claude_usage(job_id)
    _collect_context(Path(local["root"]), local["session_id"])
    return _render(job, note)


@mcp.tool()
async def crunch_exec(worktree_path: str, command: str, timeout_seconds: int = 300, sync_first: bool = False) -> str:
    """Run a shell command in this worktree's sandbox on the server (e.g. when a runtime is missing locally).
    sync_first uploads the current worktree before running."""
    root = worktree.toplevel(worktree_path)
    sid = await _session_for(root)
    note = await _sync(root, sid) + "\n" if sync_first else ""
    _collect_context(root, sid)
    r = await _call("POST", f"/v1/sessions/{sid}/exec", json={"command": command, "timeout_seconds": timeout_seconds})
    return f"{note}[exit {r['exit_code']}]\n{r['output']}"


@mcp.tool()
async def crunch_finish(job_id: str, outcome: str) -> str:
    """Record how a job ended, once you are done with it. Call it for every job, before crunch_close.

    outcome: "accepted" (the model's change was kept, even with small fixes from you),
    "redone" (you or the engineer rewrote most of it), or "abandoned" (the change was dropped).
    Also records the Claude tokens you spent briefing, reviewing and revising it, so the team's
    savings report is net of them. Only token counts are sent, never conversation text.
    """
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
    await _call("PUT", f"/v1/jobs/{job_id}/outcome", json={"outcome": outcome})
    await _report_claude_usage(job_id)
    _save_job(job_id, outcome=outcome)
    return f"job {job_id}: recorded as {outcome}"


@mcp.tool()
async def crunch_cancel(job_id: str) -> str:
    """Stop a running job."""
    return _render(await _call("POST", f"/v1/jobs/{job_id}/cancel"))


@mcp.tool()
async def crunch_status() -> str:
    """List your open sandbox sessions and jobs on the server, and server health."""
    me = await _call("GET", "/v1/me")
    health = await _call("GET", "/health")
    return json.dumps({"health": health, **me}, indent=1)


@mcp.tool()
async def crunch_close(worktree_path: str) -> str:
    """Destroy this worktree's sandbox (installed runtimes are kept). Do this when the work is merged."""
    root = worktree.toplevel(worktree_path)
    me = await _call("GET", "/v1/me")
    sid = next((s["session_id"] for s in me["sessions"] if s["label"] == str(root)), None)
    if sid is None:
        return f"no open sandbox for {root}"
    await _call("DELETE", f"/v1/sessions/{sid}")
    return f"closed sandbox for {root}"
