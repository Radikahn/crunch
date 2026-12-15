"""Demo gateway: the real gateway app driven by a scripted model and in-memory sandboxes.

For previewing the dashboard and `crunch watch` without a GPU server:

    uv run uvicorn crunch_gateway.demo:app --port 8080

Keys: crk-demo-alice (admin), crk-demo-bob, crk-demo-carol. Threads keep progressing live and 30 days of usage
history are seeded. Nothing leaves the process; the ledger lives in a temp file.
"""

import asyncio
import difflib
import json
import logging
import random
import re
import shlex
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from .app import _run, _track, app
from .auth import KeyStore
from .config import Settings
from .demo_content import RUNTIMES, SCENARIOS, SEED_REPO
from .sandbox import ExecResult, safe_relpath
from .store import Job, JobState, Session, Store, new_id
from .usage import Ledger, utc_day

log = logging.getLogger("crunch.demo")

USERS = {"alice": "crk-demo-alice", "bob": "crk-demo-bob", "carol": "crk-demo-carol",
         "dave": "crk-demo-dave", "erin": "crk-demo-erin"}
ADMINS = ["alice"]
HOME = {"alice": "/Users/alice/code", "bob": "/Users/bob/code", "carol": "/Users/carol/code"}


class DemoSandboxes:
    """In-memory workspaces. Commands the scripted model runs get canned output; list/search are emulated."""

    def __init__(self) -> None:
        self.fs: dict[str, dict[str, bytes]] = {}
        self.base: dict[str, dict[str, bytes]] = {}
        self.canned: dict[str, list[str]] = {}

    async def create(self, user: str, session_id: str) -> str:
        cid = f"demo-{user}-{session_id[:8]}"
        self.fs[cid] = {p: c.encode() for p, c in SEED_REPO.items()}
        self.base[cid] = dict(self.fs[cid])
        return cid

    async def destroy(self, cid: str) -> None:
        self.fs.pop(cid, None)
        self.base.pop(cid, None)

    def remove_orphans(self) -> int:
        return 0

    async def read_file(self, cid: str, path: str) -> bytes:
        return self.fs[cid][safe_relpath(path)]

    async def write_file(self, cid: str, path: str, data: bytes) -> None:
        self.fs[cid][safe_relpath(path)] = data

    async def sync(self, cid: str, archive: bytes) -> dict:
        return {"files": len(self.fs[cid]), "deleted": 0}

    def expect(self, command: str, output: str) -> None:
        self.canned.setdefault(command, []).append(output)

    async def exec(self, cid: str, cmd: str, timeout: int = 300) -> ExecResult:
        await asyncio.sleep(random.uniform(0.05, 0.4))
        files = self.fs[cid]
        if cmd in self.canned and self.canned[cmd]:
            out = self.canned[cmd].pop(0)
            code = int(m.group(1)) if (m := re.match(r"\[exit (\d+)\]\n", out)) else 0
            return ExecResult(code, re.sub(r"^\[exit \d+\]\n", "", out))
        if cmd.startswith("git ls-files"):
            return ExecResult(0, "\n".join(sorted(files)) + "\n")
        if cmd.startswith("crunch-runtimes"):
            return ExecResult(0, RUNTIMES)
        if cmd.startswith("rg "):
            return ExecResult(0, self._rg(files, shlex.split(cmd.split(" | ")[0])))
        if cmd.startswith("rm -f -- "):
            path = shlex.split(cmd)[3]
            files.pop(path, None)
            return ExecResult(0, f"deleted {path}\n")
        return ExecResult(0, "")

    @staticmethod
    def _rg(files: dict[str, bytes], argv: list[str]) -> str:
        pattern = argv[argv.index("-e") + 1]
        root = argv[argv.index("--") + 1] if "--" in argv else "."
        rx = re.compile(pattern, re.I if "-i" in argv else 0)
        out = []
        for path in sorted(files):
            if root not in (".", "") and not path.startswith(root.rstrip("/") + "/") and path != root:
                continue
            for n, line in enumerate(files[path].decode(errors="replace").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{path}:{n}:{line}")
        return "\n".join(out) + ("\n" if out else "")

    async def patch(self, cid: str) -> str:
        cur, base = self.fs.get(cid, {}), self.base.get(cid, {})
        chunks = []
        for path in sorted(set(cur) | set(base)):
            old, new = base.get(path), cur.get(path)
            if old == new:
                continue
            a = old.decode().splitlines(keepends=True) if old is not None else []
            b = new.decode().splitlines(keepends=True) if new is not None else []
            header = [f"diff --git a/{path} b/{path}\n"]
            if old is None:
                header.append("new file mode 100644\n")
            elif new is None:
                header.append("deleted file mode 100644\n")
            body = difflib.unified_diff(a, b, "/dev/null" if old is None else f"a/{path}",
                                        "/dev/null" if new is None else f"b/{path}")
            chunks.append("".join(header) + "".join(line if line.endswith("\n") else line + "\n" for line in body))
        return "".join(chunks)


class ScriptedLLM:
    """Plays the scripted sessions in demo_content, turn by turn, with believable latency and token counts."""

    def __init__(self, sandboxes: DemoSandboxes) -> None:
        self.sandboxes = sandboxes
        self.cursor: dict[tuple[str, str], int] = {}
        self.fast: set[str] = set()  # tasks that should play without delays (initial seeding)

    def _scenario(self, messages: list[dict]) -> dict:
        task = messages[1]["content"]
        return next(s for s in SCENARIOS.values() if s["task"] in task)

    async def chat(self, user: str, payload: dict[str, Any]) -> dict[str, Any]:
        messages = payload["messages"]
        sc = self._scenario(messages)
        phase = "plan" if any(t["function"]["name"] == "submit_plan" for t in payload.get("tools", [])) else "code"
        key = (sc["task"], phase)
        if phase == "plan" and len(messages) == 3:  # a fresh job: restart the script
            self.cursor[(sc["task"], "plan")] = self.cursor[(sc["task"], "code")] = 0
        i = self.cursor.get(key, 0)
        self.cursor[key] = i + 1
        steps = sc[phase] if phase == "plan" else sc["code"] + sc.get("revise", [])
        step = steps[min(i, len(steps) - 1)]

        if sc["task"] not in self.fast:
            await asyncio.sleep(random.uniform(1.2, 3.5))
        calls = []
        for n, call in enumerate(step["calls"]):
            name, args = call[0], call[1]
            if len(call) > 2:
                self.sandboxes.expect(args["command"], call[2])
            calls.append({"id": f"call_{phase}_{i}_{n}_{random.randrange(10**6)}", "type": "function",
                          "function": {"name": name, "arguments": json.dumps(args)}})
        chars = sum(len(json.dumps(m)) for m in messages)
        prompt = 2400 + chars // 4
        cached = int(prompt * random.uniform(0.6, 0.92)) if len(messages) > 3 else 0
        out_chars = len(step["text"]) + sum(len(c["function"]["arguments"]) for c in calls)
        completion = 25 + out_chars // 3 + random.randrange(40)
        return {
            "choices": [{"message": {"role": "assistant", "content": step["text"] or None, "tool_calls": calls},
                         "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                      "prompt_tokens_details": {"cached_tokens": cached}},
        }

    async def healthy(self) -> bool:
        return True

    async def aclose(self) -> None:
        pass


# ---- driver: plays Claude's side (approve, revise) and keeps threads cycling ---------------------------------

async def _until(job: Job, states: set[JobState], timeout: float = 600) -> None:
    deadline = time.monotonic() + timeout
    while job.state not in states and time.monotonic() < deadline:
        await asyncio.sleep(0.25)


async def _open_session(user: str, label: str) -> Session:
    st = app.state
    store: Store = st.store
    existing = store.session_by_label(user, label)
    if existing:
        return existing
    sid = new_id()
    cid = await st.sandboxes.create(user, sid)
    sess = Session(id=sid, owner=user, label=label, container_id=cid)
    store.add_session(sess)
    return sess


async def _start_job(sess: Session, task: str) -> Job:
    st = app.state
    job = Job(id=new_id(), owner=sess.owner, session_id=sess.id, task=task, require_plan=True, label=sess.label)
    _track(job, st.ledger)
    st.store.add_job(job)
    _run(job, st.agent.start(job, sess))
    return job


def _approve(job: Job, sess: Session, message: str) -> None:
    job.approved = True
    job.add("planner", action="approve", text=message)
    job.set_state(JobState.CODING)
    _run(job, app.state.agent.code(job, sess, message))


def _revise(job: Job, sess: Session, message: str) -> None:
    job.error = None
    job.add("planner", action="revise", text=message)
    job.set_state(JobState.CODING)
    _run(job, app.state.agent.revise(job, sess, message))


async def _play(user: str, name: str, think: float) -> Job:
    sc = SCENARIOS[name]
    sess = await _open_session(user, f"{HOME[user]}/{sc['label']}")
    sess.touch()
    job = await _start_job(sess, sc["task"])
    await _until(job, {JobState.AWAITING_APPROVAL, JobState.FAILED})
    if job.state == JobState.AWAITING_APPROVAL:
        await asyncio.sleep(think)
        q = (job.plan or {}).get("questions") or []
        _approve(job, sess, "Approved. Yes, reset the counter on a successful login." if q else "Approved, go ahead.")
        await _until(job, {JobState.DONE, JobState.FAILED})
    if job.state == JobState.DONE and sc.get("revise"):
        await asyncio.sleep(think * 1.5)
        _revise(job, sess, sc["revise_message"])
        await _until(job, {JobState.DONE, JobState.FAILED})
    return job


async def _loop(user: str, name: str, start_delay: float, rest: float) -> None:
    await asyncio.sleep(start_delay)
    while True:
        try:
            job = await _play(user, name, think=random.uniform(3, 6))
            await asyncio.sleep(rest)
            # Start the next round on a fresh workspace so the diff starts clean.
            sess = app.state.store.session(user, job.session_id)
            app.state.store.remove_session(sess.id)
            await app.state.sandboxes.destroy(sess.container_id)
        except Exception:  # noqa: BLE001 - the demo must keep going
            log.exception("demo loop %s failed", name)
            await asyncio.sleep(10)


async def _seed_finished(llm: ScriptedLLM) -> None:
    """Play one scenario instantly so the dashboard has a finished thread from the first second."""
    llm.fast.add(SCENARIOS["pagination"]["task"])
    await _play("carol", "pagination", think=0)
    llm.fast.discard(SCENARIOS["pagination"]["task"])


def seed_history(ledger: Ledger, days: int = 30, now: float | None = None) -> None:
    """Thirty days of believable usage counts for the charts (counts only, like the real ledger)."""
    rng = random.Random(7)
    now = time.time() if now is None else now
    labels = ["shop-api-auth", "storefront-checkout", "data-pipeline", "billing-webhooks", "mobile-bff",
              "search-indexer", "admin-console", "infra-terraform"]
    weight = {"alice": 1.0, "bob": 1.6, "carol": 1.3, "dave": 0.8, "erin": 0.5}
    llm_rows, tool_rows, job_rows, orch_rows = [], [], [], []
    for d in range(days, 0, -1):
        day_start = now - d * 86400
        weekend = time.gmtime(day_start).tm_wday >= 5
        for user, w in weight.items():
            for _ in range(rng.randint(0, 1 if weekend else 4) if rng.random() < w else 0):
                job_id, sid = new_id(), new_id()
                t = day_start + rng.uniform(8, 18) * 3600
                calls = rng.randint(8, 45)
                for c in range(calls):
                    phase = "plan" if c < calls // 5 else "code"
                    prompt = rng.randint(6_000, 18_000) + c * rng.randint(900, 2_500)
                    llm_rows.append((t, utc_day(t), user, job_id, sid, phase, prompt, rng.randint(120, 2_400),
                                     int(prompt * rng.uniform(0.55, 0.9)), rng.randint(900, 9_000)))
                    t += rng.uniform(4, 20)
                    if rng.random() < 0.85:
                        tool_rows.append((t, utc_day(t), user, job_id, sid, phase, rng.randint(40, 6_000)))
                state = rng.choices(["done", "failed", "cancelled"], [0.86, 0.09, 0.05])[0]
                outcome = (rng.choices(["accepted", "redone", "abandoned", None], [0.78, 0.08, 0.04, 0.10])[0]
                           if state == "done" else None)
                job_rows.append((job_id, user, sid, f"/Users/{user}/code/{rng.choice(labels)}",
                                 t - calls * 12, t, state, rng.choice([0, 0, 0, 1, 1, 2]), outcome,
                                 t if outcome else None))
                if rng.random() < 0.9:  # Claude's own review/brief tokens, as the bridge reports them
                    turns = rng.randint(4, 18)
                    orch_rows.append((job_id, user, utc_day(t), t, turns * rng.randint(20, 400),
                                      turns * rng.randint(1_500, 6_000), turns * rng.randint(25_000, 70_000),
                                      turns * rng.randint(150, 900), turns))
    with ledger._lock:
        conn = ledger._conn
        conn.execute("BEGIN")
        conn.executemany("INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?,?,?,?)", llm_rows)
        conn.executemany("INSERT INTO tool_calls VALUES (?,?,?,?,?,?,?)", tool_rows)
        conn.executemany("INSERT INTO jobs (job_id, user, session_id, label, created, finished, state, revisions, "
                         "outcome, outcome_ts) VALUES (?,?,?,?,?,?,?,?,?,?)", job_rows)
        conn.executemany("INSERT INTO orchestrator_usage VALUES (?,?,?,?,?,?,?,?,?)", orch_rows)
        conn.execute("COMMIT")


def configure() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="crunch-demo-"))
    keys = tmp / "keys.yaml"
    keys.write_text("users:\n" + "".join(f"  {u}: {k}\n" for u, k in USERS.items()) + f"admins: {ADMINS}\n")
    settings = Settings(keys_file=keys, cache_salt_secret="demo", metrics_db=tmp / "metrics.db")
    sandboxes = DemoSandboxes()
    app.state.settings = settings
    app.state.keys = KeyStore(keys)
    app.state.sandboxes = sandboxes
    app.state.llm = ScriptedLLM(sandboxes)
    app.state.ledger = Ledger(settings.metrics_db)
    seed_history(app.state.ledger)


_gateway_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _demo_lifespan(a):
    async with _gateway_lifespan(a):
        st = a.state
        await _open_session("alice", f"{HOME['alice']}/crunch-dashboard")  # an idle thread
        await _seed_finished(st.llm)
        tasks = [
            asyncio.create_task(_loop("bob", "ratelimit", start_delay=1, rest=90)),
            asyncio.create_task(_loop("alice", "argon", start_delay=12, rest=120)),
            asyncio.create_task(_loop("carol", "pagination", start_delay=150, rest=150)),
        ]
        log.info("crunch demo gateway ready; keys: %s", ", ".join(f"{k} ({u})" for u, k in USERS.items()))
        yield
        for t in tasks:
            t.cancel()


app.router.lifespan_context = _demo_lifespan
configure()
