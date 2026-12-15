"""The local model's agent loop: plan -> (wait for Claude) -> code -> done, with revise rounds.

When the planner gives a contract (checks, scope, test cases), the gateway enforces it so Claude only sees work
that needs its judgement: plans with no questions that stay in scope are approved without Claude, approved test
files are restored before every check, and `finish` is only accepted once the checks pass (or the model has run
out of attempts, in which case Claude sees the last failure).
"""

import asyncio
import fnmatch
import json
import logging
import time
from pathlib import Path
from typing import Any

from .config import Settings
from .llm import LLMClient
from .store import Job, JobState, Session
from .tools import CODE_PHASE_TOOLS, PLAN_PHASE_TOOLS, TESTS_PHASE_TOOLS, ToolExecutor

log = logging.getLogger("crunch.agent")
ELIDED = "[older tool output elided to save context; re-run the tool if you need it]"
TESTS_DIFF_CHARS = 20000


class PhaseError(Exception):
    pass


def load_prompt(prompts_dir: Path, name: str) -> str:
    return (prompts_dir / f"{name}.md").read_text()


class Agent:
    def __init__(self, settings: Settings, llm: LLMClient, sandboxes, ledger=None):
        self.settings = settings
        self.llm = llm
        self.sandboxes = sandboxes
        self.ledger = ledger

    # ---- entry points (each runs as a background task) ---------------------

    async def start(self, job: Job, session: Session) -> None:
        await self._guard(job, self._start(job, session))

    async def _start(self, job: Job, session: Session) -> None:
        p = self.settings.prompts_dir
        job.messages = [
            {"role": "system", "content": load_prompt(p, "system")},
            {"role": "user", "content": task_message(job)},
        ]
        job.add("task", text=job.task)
        if job.require_plan or job.test_cases:
            job.messages.append({"role": "user", "content": load_prompt(p, "tests_phase" if job.test_cases
                                                                         else "plan_phase")})
            job.set_state(JobState.PLANNING)
            await self._plan(job, session)
        else:
            await self._code(job, session, "")

    async def code(self, job: Job, session: Session, message: str) -> None:
        await self._guard(job, self._code(job, session, message))

    async def replan(self, job: Job, session: Session, message: str) -> None:
        verb = "Revise the tests and your plan" if job.test_cases else "Revise your plan"
        job.messages.append({
            "role": "user",
            "content": f"# Planner's response\n\n{message}\n\n{verb} accordingly and call submit_plan again.",
        })
        job.auto_approve = job.approve_next = False  # the planner is engaged with this plan: it reviews the next
        job.set_state(JobState.PLANNING)
        await self._guard(job, self._plan(job, session))

    async def approve_with_fixes(self, job: Job, session: Session, message: str) -> None:
        """A tests-first plan approved with notes: the model applies them to the tests before they are locked,
        and the plan it resubmits is approved without waking the planner again (unless it has new questions)."""
        job.messages.append({
            "role": "user",
            "content": (
                "# Planner's response\n\nThe planner approved your plan and tests, with these notes:\n\n"
                f"{message}\n\nIf they change the tests, apply that to the test files now and run them again (they "
                "should still fail only because the implementation is missing). Don't start the implementation yet. "
                "Then call submit_plan again: from then on the test files are locked and coding starts."
            ),
        })
        job.approve_next = True
        job.set_state(JobState.PLANNING)
        await self._guard(job, self._plan(job, session))

    async def revise(self, job: Job, session: Session, message: str) -> None:
        await self._guard(job, self._revise(job, session, message))

    async def _revise(self, job: Job, session: Session, message: str) -> None:
        job.messages.append({
            "role": "user",
            "content": (
                "# Review feedback from the planner\n\nThe workspace has been re-synced with the planner's copy "
                "(it may now contain new tests or fixes from the planner). Re-read files before editing.\n\n"
                f"{message}\n\nFix these issues, then call finish again."
            ),
        })
        job.check_bounces = 0
        job.verification = None
        if job.protected:  # the planner may have edited the approved tests during review: protect their copy
            job.protected = await self._snapshot(session, list(job.protected))
        job.set_state(JobState.CODING)
        await self._phase(job, session, "code")

    async def _plan(self, job: Job, session: Session) -> None:
        await self._phase(job, session, "plan")
        if job.approved and job.state == JobState.PLANNING:
            await self._code(job, session, "")

    async def _code(self, job: Job, session: Session, message: str) -> None:
        if job.test_cases and job.plan and not job.protected:
            job.protected = await self._snapshot(session, job.plan.get("test_files") or [])
        text = load_prompt(self.settings.prompts_dir, "code_phase")
        if message:
            text = f"# Planner's response\n\n{message}\n\n{text}"
        job.messages.append({"role": "user", "content": text})
        job.set_state(JobState.CODING)
        await self._phase(job, session, "code")

    def _auto_approvable(self, job: Job) -> bool:
        if not job.auto_approve or job.test_cases or not job.plan:
            return False  # tests-first plans are the planner's review checkpoint
        if _as_list(job.plan.get("questions")):
            return False
        return all(in_scope(f, job.scope) for f in _as_list(job.plan.get("files_to_change")))

    # ---- internals ---------------------------------------------------------

    async def _guard(self, job: Job, coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            job.set_state(JobState.CANCELLED)
            raise
        except Exception as e:  # noqa: BLE001 - surface every failure to the client
            log.exception("job %s failed", job.id)
            job.error = f"{type(e).__name__}: {e}"
            job.add("error", text=job.error)
            job.set_state(JobState.FAILED)

    async def _phase(self, job: Job, session: Session, phase: str) -> None:
        if phase == "plan":
            tools = TESTS_PHASE_TOOLS if job.test_cases else PLAN_PHASE_TOOLS
        else:
            tools = CODE_PHASE_TOOLS
        terminal = "submit_plan" if phase == "plan" else "finish"
        max_steps = self.settings.max_plan_steps if phase == "plan" else self.settings.max_code_steps
        executor = ToolExecutor(self.sandboxes, session.container_id, self.settings.tool_output_chars)
        nudges = 0

        job.phase = phase
        for _ in range(max_steps):
            session.touch()
            start_time = time.monotonic()
            payload = {
                "messages": job.messages,
                "tools": tools,
                "tool_choice": "auto",
                "temperature": self.settings.temperature,
                "top_p": self.settings.top_p,
                "max_tokens": self.settings.max_output_tokens,
            }
            if self.settings.top_k:
                payload["top_k"] = self.settings.top_k
            if self.settings.reasoning_effort:
                payload["reasoning_effort"] = self.settings.reasoning_effort
            resp = await self.llm.chat(job.owner, payload)
            latency_ms = int((time.monotonic() - start_time) * 1000)
            choice = resp["choices"][0]
            msg = choice["message"]
            calls = msg.get("tool_calls") or []

            usage = resp.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            cached_tokens = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            job.usage[phase].add_llm(prompt_tokens, completion_tokens, cached_tokens, latency_ms / 1000)
            if self.ledger:
                self.ledger.record_llm(job.owner, job.id, job.session_id, phase, prompt_tokens,
                                       completion_tokens, cached_tokens, latency_ms)
            job.add("assistant", text=msg.get("content") or "",
                    tool_calls=[{"id": c.get("id", ""), "name": c["function"]["name"],
                                 "arguments": _args_str(c["function"].get("arguments"))} for c in calls],
                    usage={"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                           "cached_tokens": cached_tokens},
                    latency_ms=latency_ms, finish_reason=choice.get("finish_reason"))

            job.messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls") and v})
            self._compact(job, prompt_tokens)

            if not calls:
                nudges += 1
                if nudges > 3:
                    raise PhaseError(f"model stopped calling tools during {phase} phase")
                nudge = f"Continue using tools. When you are done with this phase, call `{terminal}`."
                job.messages.append({"role": "user", "content": nudge})
                job.add("nudge", text=nudge)
                continue

            # Run the terminal call last so every other call in the same turn gets its result.
            for call in sorted(calls, key=lambda c: c["function"]["name"] == terminal):
                fn = call["function"]
                name, args = fn["name"], fn.get("arguments") or "{}"
                if name == terminal:
                    payload = _parse(args)
                    if phase == "plan":
                        job.messages.append({"role": "tool", "tool_call_id": call["id"], "content": "received"})
                        if job.test_cases:
                            payload = await self._with_tests(job, session, payload)
                        job.plan = payload
                        job.log("submitted plan")
                        job.add("plan", plan=payload)
                        if job.approve_next and not _as_list(payload.get("questions")):
                            job.approve_next = False
                            job.approved = True
                            job.log("plan approved: the planner's notes on the tests are applied")
                        elif self._auto_approvable(job):
                            # Never passes through awaiting_approval, so a waiting planner isn't woken for it.
                            job.approved = job.auto_approved = True
                            job.log("plan auto-approved (no questions, files in scope)")
                            job.add("planner", action="approve", text="", auto=True)
                            self._flags(job, auto_approved=1)
                        else:
                            job.set_state(JobState.AWAITING_APPROVAL)
                        return
                    rejection = await self._verify(job, session)
                    if rejection:
                        job.messages.append({"role": "tool", "tool_call_id": call["id"], "content": rejection})
                        job.log(f"finish rejected: checks failed (round {job.check_bounces})")
                        break
                    job.messages.append({"role": "tool", "tool_call_id": call["id"], "content": "received"})
                    job.result = payload
                    job.log("finished")
                    job.add("result", result=payload)
                    job.set_state(JobState.DONE)
                    return
                job.log(f"{name} {_brief(args)}")

                started = time.monotonic()
                result = await executor.call(name, args)
                duration_ms = int((time.monotonic() - started) * 1000)
                job.usage[phase].add_tool(duration_ms / 1000)
                if self.ledger:
                    self.ledger.record_tool(job.owner, job.id, job.session_id, phase, duration_ms)
                job.messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                limit = self.settings.trace_output_chars
                job.add("tool_result", tool_call_id=call["id"], name=name, output=result[:limit],
                        truncated=len(result) > limit, duration_ms=duration_ms)

        raise PhaseError(f"{phase} phase exceeded {max_steps} steps without calling {terminal}")

    # ---- the planner's contract ---------------------------------------------

    async def _snapshot(self, session: Session, paths: list[str]) -> dict[str, bytes]:
        out = {}
        for path in paths:
            try:
                out[path] = await self.sandboxes.read_file(session.container_id, path)
            except Exception:  # noqa: BLE001 - a listed file the model deleted is simply not protected
                continue
        return out

    async def _run_checks(self, job: Job, session: Session) -> list[dict[str, Any]]:
        results = []
        for cmd in job.checks:
            started = time.monotonic()
            r = await self.sandboxes.exec(session.container_id, cmd, self.settings.check_timeout_seconds)
            results.append({"command": cmd, "exit_code": r.exit_code,
                            "output": _tail(r.output, self.settings.check_output_chars),
                            "seconds": round(time.monotonic() - started, 1)})
        return results

    async def _with_tests(self, job: Job, session: Session, plan: dict[str, Any]) -> dict[str, Any]:
        """Attach what the planner reviews at the tests-first checkpoint: the tests written and how they fail now."""
        files = await self.sandboxes.changed_files(session.container_id)
        diff = await self.sandboxes.patch(session.container_id)
        plan = dict(plan)
        plan["test_files"] = files
        plan["tests_diff"] = diff if len(diff) <= TESTS_DIFF_CHARS else (
            diff[:TESTS_DIFF_CHARS] + f"\n[... {len(diff) - TESTS_DIFF_CHARS} more chars of diff ...]")
        plan["tests_run"] = await self._run_checks(job, session) if job.checks else []
        return plan

    async def _verify(self, job: Job, session: Session) -> str | None:
        """Called on `finish`. Returns a message sending the model back to work, or None to accept."""
        if not job.checks and not job.protected:
            return None
        restored = []
        for path, data in job.protected.items():
            try:
                current = await self.sandboxes.read_file(session.container_id, path)
            except Exception:  # noqa: BLE001 - deleted
                current = None
            if current != data:
                await self.sandboxes.write_file(session.container_id, path, data)
                restored.append(path)
        results = await self._run_checks(job, session)
        changed = await self.sandboxes.changed_files(session.container_id) if job.scope else []
        out_of_scope = [f for f in changed if not in_scope(f, job.scope) and f not in job.protected]
        passed = all(r["exit_code"] == 0 for r in results)
        give_up = not passed and job.check_bounces >= job.max_check_rounds
        job.check_runs += 1
        job.verification = {"passed": passed, "rounds": job.check_bounces + 1, "checks": results,
                            "restored_tests": restored, "out_of_scope": out_of_scope}
        job.add("verification", **job.verification)
        self._flags(job, check_rounds=job.check_runs, checks_passed=int(passed))
        if passed or give_up:
            return None
        job.check_bounces += 1
        lines = [f"finish rejected: the planner's checks failed (attempt {job.check_bounces} of "
                 f"{job.max_check_rounds + 1}). Fix the implementation, then call finish again."]
        if restored:
            lines.append("These approved test files were changed and have been restored; do not edit them: "
                         + ", ".join(restored))
        for r in results:
            if r["exit_code"] != 0:
                lines += ["", f"$ {r['command']}", f"[exit {r['exit_code']}]", r["output"]]
        return "\n".join(lines)

    def _flags(self, job: Job, **flags: int) -> None:
        if self.ledger:
            try:
                self.ledger.set_job_flags(job.id, **flags)
            except Exception:  # noqa: BLE001 - metrics must never break a job
                log.exception("ledger flags failed for job %s", job.id)

    def _compact(self, job: Job, prompt_tokens: int) -> None:
        """Elide the oldest tool outputs once the conversation gets long, keeping the most recent ones."""
        if prompt_tokens < self.settings.context_soft_limit:
            return
        tool_msgs = [m for m in job.messages if m["role"] == "tool" and m["content"] != ELIDED]
        to_elide = tool_msgs[: max(0, len(tool_msgs) - 8) // 2 + 1]
        for m in to_elide:
            m["content"] = ELIDED
        if to_elide:
            job.add("compaction", elided=len(to_elide))


def task_message(job: Job) -> str:
    parts = [f"# Task from the planner\n\n{job.task}"]
    if job.test_cases:
        parts.append("## Test cases to write first\n\nWrite these as real tests before any implementation. The "
                     f"planner reviews them before you write the code.\n\n{job.test_cases}")
    if job.checks:
        parts.append("## Checks\n\nWhen you call `finish`, the gateway runs these in /workspace. `finish` is only "
                     "accepted once they all pass:\n" + "\n".join(f"- `{c}`" for c in job.checks))
    if job.scope:
        parts.append("## Scope\n\nOnly change files matching these globs (`*` matches across directories); say "
                     "so in open_issues if you must go outside them:\n" + "\n".join(f"- `{g}`" for g in job.scope))
    return "\n\n".join(parts)


def in_scope(path: str, scope: list[str]) -> bool:
    if not scope:
        return True
    path = path.strip().lstrip("./")
    for g in scope:
        g = g.strip().lstrip("./")
        if g.endswith("/"):
            g += "*"
        if fnmatch.fnmatchcase(path, g) or path == g.rstrip("/*"):
            return True
    return False


def _as_list(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    return [str(x) for x in v if str(x).strip()]


def _tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"[... {len(text) - limit} chars ...]\n" + text[-limit:]


def _parse(args: str | dict) -> dict[str, Any]:
    if isinstance(args, dict):
        return args
    try:
        return json.loads(args)
    except json.JSONDecodeError:
        return {"raw": args}


def _args_str(args: str | dict | None) -> str:
    if args is None:
        return "{}"
    return args if isinstance(args, str) else json.dumps(args)


def _brief(args: str) -> str:
    try:
        d = json.loads(args)
    except (json.JSONDecodeError, TypeError):
        return str(args)[:120]
    keep = {k: (v if len(str(v)) < 80 else str(v)[:77] + "...") for k, v in d.items() if k not in ("content", "new_string", "old_string")}
    return json.dumps(keep)
