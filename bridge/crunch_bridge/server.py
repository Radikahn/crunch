"""MCP server that lets Claude Code hand implementation work to the local model.

Flow: crunch_delegate -> crunch_wait (plan or tests to review) -> crunch_respond -> crunch_wait (done: patch applied,
      review packet returned) -> crunch_revise -> crunch_wait ... -> crunch_finish (records, commits, cleans up)

Every tool call is a Claude turn that re-reads the whole conversation, so the tools do the housekeeping themselves
and return what Claude needs to decide in one result: the diff comes with the wait that applies it, the gateway's
checks replace most local test runs, and finish commits and removes the worktree.
"""

import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

from . import claude_usage, config, context, specs, worktree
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
REVIEW_DIFF_CHARS = 40000   # diff included in the review packet; larger diffs list the rest by file
EXEC_OUTPUT_CHARS = 6000    # crunch_exec output shown to Claude; the full output is saved to a file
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
        usage, paths = claude_usage.job_usage(job_id, local.get("created", 0))
        if not paths or usage.total.turns == 0:
            return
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


def _render_checks(v: dict) -> list[str]:
    head = (f"checks: PASSED (attempt {v.get('rounds')}, run by the gateway)" if v.get("passed") else
            f"checks: FAILED after {v.get('rounds')} attempts (the model ran out of attempts)")
    lines = [head]
    for c in v.get("checks") or []:
        lines.append(f"  $ {c.get('command')}  [exit {c.get('exit_code')}, {c.get('seconds', 0)}s]")
        if c.get("exit_code"):
            lines += ["    " + ln for ln in str(c.get("output", "")).splitlines()[-40:]]
    if v.get("restored_tests"):
        lines.append(f"  approved tests the model changed were restored: {', '.join(v['restored_tests'])}")
    if v.get("out_of_scope"):
        lines.append(f"  changed outside scope: {', '.join(v['out_of_scope'])}")
    return lines


def _render(job: dict, extra: str = "") -> str:
    lines = [f"job {job['job_id']}: {job['state']}"]
    if job.get("auto_approved") and job["state"] in ("coding", "done"):
        lines.append("(plan auto-approved by the gateway: no questions, files in scope)")
    if job["state"] == "awaiting_approval" and job.get("plan"):
        p = job["plan"]
        lines += ["", "PLAN FROM LOCAL MODEL", f"understanding: {p.get('understanding', '')}",
                  f"approach: {p.get('approach', '')}",
                  f"files_to_change: {', '.join(_as_list(p.get('files_to_change')))}"]
        if p.get("questions"):
            lines += ["questions:"] + [f"  - {q}" for q in _as_list(p["questions"])]
        if p.get("risks"):
            lines += ["risks:"] + [f"  - {q}" for q in _as_list(p["risks"])]
        if "test_files" in p:
            lines += ["", f"TESTS WRITTEN (review these; once approved they are locked): "
                      f"{', '.join(p.get('test_files') or []) or 'none'}"]
            for r in p.get("tests_run") or []:
                lines += [f"$ {r.get('command')}  [exit {r.get('exit_code')}] (before implementation)"]
                lines += ["  " + ln for ln in str(r.get("output", "")).splitlines()[-15:]]
            lines += ["", p.get("tests_diff") or "(no diff)"]
        lines += ["", "Next: crunch_respond(job_id, approve=true, message=<answers/corrections>) "
                  "or approve=false with what to change."]
    if job["state"] == "done" and job.get("result"):
        r = job["result"]
        lines += ["", f"summary: {r.get('summary', '')}"]
        for k in ("commands_run", "open_issues"):
            if r.get(k):
                lines += [f"{k}:"] + [f"  - {x}" for x in _as_list(r[k])]
    if job["state"] == "done" and job.get("verification"):
        lines += [""] + _render_checks(job["verification"])
    if job.get("error"):
        lines += ["", f"error: {job['error']}"]
    if job["state"] in ("planning", "coding"):
        lines += ["", "still working; recent steps:"] + [f"  {e}" for e in job.get("recent_events", [])[-5:]]
        lines += ["Call crunch_wait again (do other work in the meantime if you can)."]
    if extra:
        lines += ["", extra]
    return "\n".join(lines)


@mcp.tool()
async def crunch_delegate(worktree_path: str, task: str, slug: str = "", checks: list[str] | None = None,
                          scope: list[str] | None = None, test_cases: str = "", require_plan: bool = True,
                          auto_approve: bool = True, max_check_rounds: int = 3) -> str:
    """Hand an implementation task to the local coding model. Returns right away with a job id; then crunch_wait.

    worktree_path: the project directory (or an existing worktree). With `slug`, the bridge creates the git
      worktree .crunch/<slug> (branch crunch/<slug>) inside it and works there; without, it works in place.
      All non-ignored files are uploaded, uncommitted ones included. One open job per worktree.
    task: a self-contained spec: goal, files/symbols, interfaces and types, conventions, out of scope. A crunch-driver
      passes "@prompt": the bridge loads the spec from the driver's prompt (saved by crunch's hook), so it isn't
      typed out twice. `## Test cases`, `## Checks` and `## Scope` sections fill the arguments below when they are
      left empty (one command or glob per bullet, in backticks).
    checks: commands that must pass in the sandbox, e.g. ["uv run pytest -q tests/test_x.py", "ruff check src"].
      The gateway runs them when the model finishes and sends failures back to it, so you only see work that
      passes them (or a job that ran out of attempts).
    scope: globs of files the change may touch (`*` crosses directories, `dir/` means everything under it).
      With auto_approve, a plan with no questions that stays in scope starts coding without waiting for you.
    test_cases: tests-first. The model writes these cases as tests and stops so you can review them with its
      plan; approved test files are locked and restored if the model edits them. Put the test command in checks.
    """
    if task.strip() == specs.PROMPT_REF:
        saved_spec = specs.load(worktree_path, slug)
        if saved_spec is None:
            raise RuntimeError("no saved spec for this project and slug (crunch's PreToolUse hook isn't installed, "
                               "or the prompt has no Project:/Slug: lines): pass the spec text as task")
        task = saved_spec
    spec = specs.parse(task)
    task, checks, scope = spec["task"], list(checks or spec["checks"]), list(scope or spec["scope"])
    test_cases = test_cases or spec["test_cases"]
    project = worktree.toplevel(worktree_path)
    root = worktree.create_task_worktree(project, slug) if slug else project
    sid = await _session_for(root)
    note = await _sync(root, sid)
    body = {"session_id": sid, "task": task, "require_plan": require_plan, "checks": list(checks or []),
            "scope": list(scope or []), "test_cases": test_cases, "auto_approve": auto_approve,
            "max_check_rounds": max_check_rounds}
    job = await _call("POST", "/v1/jobs", json=body)
    _save_job(job["job_id"], root=str(root), session_id=sid, applied=False, created=claude_usage.now(),
              base=worktree.head(root), created_worktree=bool(slug))
    _collect_context(root, sid)
    return _render(job, f"worktree: {root}\n{note}")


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
        saved = config.STATE_DIR / "patches" / f"{job_id}-{n}.patch"
        res = worktree.apply_patch(root, patch, saved)
        _save_job(job_id, applied=True, round=n)
        head = (f"changes applied to {root} (uncommitted):\n{res.stat}" if res.ok
                else f"WARNING: {res.detail}\n{res.stat}")
        approved = set((job.get("plan") or {}).get("test_files") or [])
        extra = head + "\n\n" + review_diff(patch, approved, saved)
    return _render(job, extra)


def review_diff(patch: str, approved_tests: set[str], saved: Path) -> str:
    """The diff for review, in one tool result: whole files until the budget runs out, then a list of the rest.
    Approved test files are collapsed (they were reviewed at the checkpoint and the gateway kept them as is)."""
    if not patch.strip():
        return "(no changes)"
    files, cur = [], None
    for line in patch.splitlines(keepends=True):
        if line.startswith("diff --git "):
            cur = [line.split(" b/", 1)[-1].strip(), [line]]
            files.append(cur)
        elif cur is not None:
            cur[1].append(line)
    out, rest, used = [], [], 0
    for path, body in files:
        text = "".join(body)
        if path in approved_tests:
            rest.append(f"{path} (approved test, unchanged since review)")
        elif used + len(text) <= REVIEW_DIFF_CHARS:
            out.append(text)
            used += len(text)
        else:
            rest.append(f"{path} ({len(text)} chars)")
    if rest:
        out.append(f"\nNot shown here (full patch: {saved}; read with `git diff -- <file>`):\n"
                   + "\n".join(f"  {r}" for r in rest))
    return "".join(out)


@mcp.tool()
async def crunch_respond(job_id: str, approve: bool, message: str = "") -> str:
    """Answer the local model's plan. approve=true starts coding (message = answers/corrections);
    approve=false sends it back to re-plan (message required) and stops here again with the new plan.

    Tests-first: an approval message is applied to the tests before they are locked (the model fixes them, then
    starts coding without stopping again unless it has new questions). Use approve=false only to see them again."""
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
    output = r["output"]
    if len(output) > EXEC_OUTPUT_CHARS:
        saved = config.STATE_DIR / "exec" / f"{int(time.time() * 1000)}.log"
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(output, encoding="utf-8")
        output = (f"[{len(output) - EXEC_OUTPUT_CHARS} earlier chars not shown; full output: {saved}]\n"
                  + output[-EXEC_OUTPUT_CHARS:])
    return f"{note}[exit {r['exit_code']}]\n{output}"


@mcp.tool()
async def crunch_finish(job_id: str, outcome: str, commit_message: str = "", close: bool = True) -> str:
    """Record how a job ended and clean up. Call it for every job you delegated.

    outcome: "accepted" (the model's change was kept, even with small fixes from you), "redone" (you or the
    engineer rewrote most of it), or "abandoned" (the change was dropped).
    commit_message: with "accepted", commits everything in the job's worktree.
    close: destroys the job's sandbox, and removes the worktree if crunch_delegate created it (with `slug`) and
    it is clean; its branch stays for you to merge.
    Records the size of the change kept and the Claude tokens spent on the job, so the team's savings report is
    net of the overhead. Only counts are sent, never code or conversation text.
    """
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
    local = _jobs().get(job_id) or {}
    root = Path(local["root"]) if local.get("root") else None
    body: dict = {"outcome": outcome}
    stats = worktree.diff_stats(root, local.get("base", "")) if root and root.exists() else None
    if stats:
        body |= {"files_changed": stats.files, "lines_added": stats.added, "lines_deleted": stats.deleted}
    await _call("PUT", f"/v1/jobs/{job_id}/outcome", json=body)
    await _report_claude_usage(job_id)
    _save_job(job_id, outcome=outcome)
    lines = [f"job {job_id}: recorded as {outcome}"
             + (f" ({stats.files} files, +{stats.added} -{stats.deleted})" if stats else "")]
    if root and commit_message and outcome == "accepted":
        sha = worktree.commit_all(root, commit_message)
        lines.append(f"committed {sha} in {root}" if sha else "nothing to commit")
    if root and close:
        me = await _call("GET", "/v1/me")
        if (sid := local.get("session_id")) in {s["session_id"] for s in me["sessions"]}:
            await _call("DELETE", f"/v1/sessions/{sid}")
            lines.append("sandbox closed")
        if local.get("created_worktree"):
            branch = f"crunch/{root.name}"
            lines.append(f"worktree removed; branch {branch} is ready to merge" if worktree.remove_task_worktree(root)
                         else f"worktree kept at {root} (uncommitted changes)")
    return "\n".join(lines)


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
