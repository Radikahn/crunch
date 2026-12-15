"""The local model's agent loop: plan -> (wait for Claude) -> code -> done, with revise rounds."""

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from .config import Settings
from .llm import LLMClient
from .store import Job, JobState, Session
from .tools import CODE_PHASE_TOOLS, PLAN_PHASE_TOOLS, ToolExecutor

log = logging.getLogger("crunch.agent")
ELIDED = "[older tool output elided to save context; re-run the tool if you need it]"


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
        p = self.settings.prompts_dir
        job.messages = [
            {"role": "system", "content": load_prompt(p, "system")},
            {"role": "user", "content": f"# Task from the planner\n\n{job.task}"},
        ]
        job.add("task", text=job.task)
        if job.require_plan:
            job.messages.append({"role": "user", "content": load_prompt(p, "plan_phase")})
            job.set_state(JobState.PLANNING)
            await self._guard(job, self._phase(job, session, "plan"))
        else:
            await self.code(job, session, "")

    async def code(self, job: Job, session: Session, message: str) -> None:
        text = load_prompt(self.settings.prompts_dir, "code_phase")
        if message:
            text = f"# Planner's response\n\n{message}\n\n{text}"
        job.messages.append({"role": "user", "content": text})
        job.set_state(JobState.CODING)
        await self._guard(job, self._phase(job, session, "code"))

    async def replan(self, job: Job, session: Session, message: str) -> None:
        job.messages.append({
            "role": "user",
            "content": f"# Planner's response\n\n{message}\n\nRevise your plan accordingly and call submit_plan again.",
        })
        job.set_state(JobState.PLANNING)
        await self._guard(job, self._phase(job, session, "plan"))

    async def revise(self, job: Job, session: Session, message: str) -> None:
        job.messages.append({
            "role": "user",
            "content": (
                "# Review feedback from the planner\n\nThe workspace has been re-synced with the planner's copy "
                "(it may now contain new tests or fixes from the planner). Re-read files before editing.\n\n"
                f"{message}\n\nFix these issues, then call finish again."
            ),
        })
        job.set_state(JobState.CODING)
        await self._guard(job, self._phase(job, session, "code"))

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
        tools = PLAN_PHASE_TOOLS if phase == "plan" else CODE_PHASE_TOOLS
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
                    job.messages.append({"role": "tool", "tool_call_id": call["id"], "content": "received"})
                    if phase == "plan":
                        job.plan = payload
                        job.log("submitted plan")
                        job.add("plan", plan=payload)
                        job.set_state(JobState.AWAITING_APPROVAL)
                    else:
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
