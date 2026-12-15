"""The planner's contract: checks gate `finish`, tests-first stops for review, approved tests stay approved,
and plans that need nothing from the planner are approved without waking it."""

import json

import pytest
from fastapi.testclient import TestClient

from crunch_gateway.agent import in_scope
from crunch_gateway.app import app
from crunch_gateway.auth import KeyStore
from crunch_gateway.config import Settings
from crunch_gateway.sandbox import ExecResult
from crunch_gateway.usage import Ledger
from test_gateway import PROMPTS, FakeSandboxes, H, KEYS, tarball

CHECK = "pytest -q tests/test_feature.py"


class ContractSandboxes(FakeSandboxes):
    """The check passes once impl.py says "fixed" and the test file is the approved one."""

    def __init__(self):
        super().__init__()
        self.commands: list[str] = []

    async def exec(self, cid, cmd, timeout=300):
        self.commands.append(cmd)
        if cmd != CHECK:
            return await super().exec(cid, cmd, timeout)
        fs = self.fs[cid]
        if fs.get("tests/test_feature.py", b"").startswith(b"WEAKENED"):
            return ExecResult(0, "1 passed (weakened test)")
        if b"fixed" in fs.get("impl.py", b""):
            return ExecResult(0, "1 passed")
        return ExecResult(1, "FAILED tests/test_feature.py::test_it - AssertionError")

    async def changed_files(self, cid):
        return sorted(p for p, d in self.fs[cid].items() if self.baseline[cid].get(p) != d)


class ScriptedLLM:
    """Plan: (tests-first) write the test, then submit_plan. Code: write a broken impl, finish; on rejection try
    to weaken the test, finish; then write the fix and finish."""

    def __init__(self, files_to_change=("impl.py",), questions=()):
        self.files_to_change = list(files_to_change)
        self.questions = list(questions)
        self.calls = 0

    @staticmethod
    def _reply(name, args, n):
        return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"call{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}}],
            "usage": {"prompt_tokens": 10}}

    async def chat(self, user, payload):
        self.calls += 1
        msgs = payload["messages"]
        tools = {t["function"]["name"] for t in payload["tools"]}
        last = msgs[-1]
        last_text = last.get("content") or ""
        n = len(msgs)
        if "submit_plan" in tools:
            if "write_file" in tools and not any(m["role"] == "tool" and str(m.get("content", "")).startswith(
                    "wrote tests/") for m in msgs):
                return self._reply("write_file", {"path": "tests/test_feature.py", "content": "def test_it(): ..."}, n)
            return self._reply("submit_plan", {"understanding": "u", "approach": "a",
                                               "files_to_change": self.files_to_change,
                                               "questions": self.questions}, n)
        rejections = sum(1 for m in msgs if m["role"] == "tool" and str(m["content"]).startswith("finish rejected"))
        if last["role"] == "tool" and last_text.startswith("finish rejected"):
            if rejections == 1:
                return self._reply("write_file", {"path": "tests/test_feature.py", "content": "WEAKENED"}, n)
            return self._reply("write_file", {"path": "impl.py", "content": "fixed"}, n)
        if last["role"] == "tool" and last_text.startswith("wrote"):
            return self._reply("finish", {"summary": "done"}, n)
        return self._reply("write_file", {"path": "impl.py", "content": "broken"}, n)


@pytest.fixture
def make_env(tmp_path):
    clients = []

    def make(llm):
        keys = tmp_path / "keys.yaml"
        keys.write_text("users:\n" + "".join(f"  {u}: {k}\n" for u, k in KEYS.items()))
        app.state.settings = Settings(keys_file=keys, prompts_dir=PROMPTS, cache_salt_secret="test-secret")
        app.state.keys = KeyStore(keys)
        app.state.llm = llm
        app.state.sandboxes = ContractSandboxes()
        app.state.ledger = Ledger(tmp_path / "metrics.db")
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client, app.state.sandboxes, app.state.ledger

    yield make
    for c in clients:
        c.__exit__(None, None, None)
    for attr in ("settings", "keys", "llm", "sandboxes", "ledger"):
        if hasattr(app.state, attr):
            delattr(app.state, attr)


def start(client, **job):
    sid = client.post("/v1/sessions", json={"label": "/wt"}, headers=H("alice")).json()["session_id"]
    client.post(f"/v1/sessions/{sid}/sync", content=tarball({"impl.py": "old"}), headers=H("alice"))
    r = client.post("/v1/jobs", json={"session_id": sid, "task": "make it work", **job}, headers=H("alice"))
    assert r.status_code == 200, r.text
    return sid, r.json()["job_id"]


def wait(client, jid):
    return client.get(f"/v1/jobs/{jid}/wait?timeout=10", headers=H("alice")).json()


def test_checks_gate_finish_until_they_pass_and_tests_stay_approved(make_env):
    client, sandboxes, ledger = make_env(ScriptedLLM(files_to_change=["impl.py", "tests/test_feature.py"]))
    _, jid = start(client, checks=[CHECK], test_cases="- calling it returns 42", scope=["impl.py", "tests/"])
    j = wait(client, jid)
    # Tests-first always stops for the planner, with the tests and how they fail before any implementation.
    assert j["state"] == "awaiting_approval" and not j["auto_approved"]
    assert j["plan"]["test_files"] == ["tests/test_feature.py"]
    assert "tests/test_feature.py" in j["plan"]["tests_diff"]
    assert j["plan"]["tests_run"][0]["exit_code"] == 1
    client.post(f"/v1/jobs/{jid}/respond", json={"approve": True}, headers=H("alice"))
    j = wait(client, jid)
    assert j["state"] == "done", j
    v = j["verification"]
    # Round 1: broken impl rejected. Round 2: the model weakened the test; it was restored, so still failing.
    # Round 3: the fix passes.
    assert v["passed"] and v["rounds"] == 3 and v["out_of_scope"] == []
    assert sandboxes.fs[next(iter(sandboxes.fs))]["tests/test_feature.py"] == b"def test_it(): ...\n"
    assert sandboxes.commands.count(CHECK) == 4  # red run at the checkpoint + three finish attempts
    row = ledger._rows("SELECT check_rounds, checks_passed, auto_approved FROM jobs WHERE job_id = ?", (jid,))
    assert row == [(3, 1, 0)]


def test_gives_up_after_max_rounds_and_reports_the_failure(make_env):
    class NeverFixes(ScriptedLLM):
        async def chat(self, user, payload):
            last = payload["messages"][-1]
            if last["role"] == "tool" and str(last["content"]).startswith("finish rejected"):
                return self._reply("finish", {"summary": "tried"}, len(payload["messages"]))
            return await super().chat(user, payload)

    client, sandboxes, _ = make_env(NeverFixes())
    _, jid = start(client, checks=[CHECK], require_plan=False, max_check_rounds=1)
    j = wait(client, jid)
    assert j["state"] == "done" and j["verification"]["passed"] is False and j["verification"]["rounds"] == 2
    assert "AssertionError" in j["verification"]["checks"][0]["output"]


def test_plan_without_questions_in_scope_is_auto_approved(make_env):
    client, _, ledger = make_env(ScriptedLLM(files_to_change=["impl.py"]))
    _, jid = start(client, checks=[CHECK], scope=["impl.py"], auto_approve=True, max_check_rounds=5)
    j = wait(client, jid)
    assert j["state"] == "done" and j["auto_approved"] and j["verification"]["passed"]
    assert ledger._rows("SELECT auto_approved FROM jobs WHERE job_id = ?", (jid,)) == [(1,)]


@pytest.mark.parametrize("kw", [
    {"questions": ["which port?"]},           # the model has a question
    {"files_to_change": ["impl.py", "setup.cfg"]},  # wanders out of scope
])
def test_plans_that_need_the_planner_still_stop(make_env, kw):
    client, *_ = make_env(ScriptedLLM(**kw))
    _, jid = start(client, scope=["impl.py"], auto_approve=True)
    assert wait(client, jid)["state"] == "awaiting_approval"


def test_defaults_keep_the_original_flow(make_env):
    client, sandboxes, _ = make_env(ScriptedLLM())
    _, jid = start(client)
    assert wait(client, jid)["state"] == "awaiting_approval"
    client.post(f"/v1/jobs/{jid}/respond", json={"approve": True}, headers=H("alice"))
    j = wait(client, jid)
    assert j["state"] == "done" and j["verification"] is None and CHECK not in sandboxes.commands


def test_replanned_jobs_are_not_auto_approved(make_env):
    client, *_ = make_env(ScriptedLLM(questions=["port?"]))
    _, jid = start(client, auto_approve=True)
    assert wait(client, jid)["state"] == "awaiting_approval"
    app.state.llm.questions = []
    client.post(f"/v1/jobs/{jid}/respond", json={"approve": False, "message": "use 8080"}, headers=H("alice"))
    assert wait(client, jid)["state"] == "awaiting_approval"


def test_scope_globs():
    assert in_scope("a/b/c.py", [])
    assert in_scope("bridge/crunch_bridge/x.py", ["bridge/"])
    assert in_scope("bridge/crunch_bridge/x.py", ["bridge/*.py"])  # * crosses directories
    assert in_scope("./impl.py", ["impl.py"])
    assert not in_scope("server/app.py", ["bridge/", "docs/*.md"])


def test_approval_notes_on_tests_are_applied_before_the_tests_are_locked(make_env):
    class AppliesNotes(ScriptedLLM):
        async def chat(self, user, payload):
            msgs = payload["messages"]
            notes = max((i for i, m in enumerate(msgs) if m["role"] == "user"
                         and "approved your plan and tests, with these notes" in str(m["content"])), default=None)
            if notes is not None and not any(m["role"] == "tool" for m in msgs[notes:]):
                return self._reply("write_file", {"path": "tests/test_feature.py", "content": "def test_it(): ok"},
                                   len(msgs))
            return await super().chat(user, payload)

    client, sandboxes, _ = make_env(AppliesNotes(files_to_change=["impl.py", "tests/test_feature.py"]))
    _, jid = start(client, checks=[CHECK], test_cases="- it works", scope=["impl.py", "tests/"])
    assert wait(client, jid)["state"] == "awaiting_approval"
    client.post(f"/v1/jobs/{jid}/respond", json={"approve": True, "message": "assert ok, not ..."}, headers=H("alice"))
    j = wait(client, jid)
    # No second stop for the planner, and the locked copy is the corrected one: restores keep the fix.
    assert j["state"] == "done" and j["verification"]["passed"], j
    assert sandboxes.fs[next(iter(sandboxes.fs))]["tests/test_feature.py"] == b"def test_it(): ok\n"
    assert not j["auto_approved"]


def test_notes_that_raise_new_questions_stop_for_the_planner(make_env):
    class Asks(ScriptedLLM):
        async def chat(self, user, payload):
            if any("with these notes" in str(m.get("content")) for m in payload["messages"] if m["role"] == "user"):
                self.questions = ["which fixture?"]
            return await super().chat(user, payload)

    client, *_ = make_env(Asks(files_to_change=["impl.py", "tests/test_feature.py"]))
    _, jid = start(client, checks=[CHECK], test_cases="- it works")
    assert wait(client, jid)["state"] == "awaiting_approval"
    client.post(f"/v1/jobs/{jid}/respond", json={"approve": True, "message": "use tmp_path"}, headers=H("alice"))
    j = wait(client, jid)
    assert j["state"] == "awaiting_approval" and j["plan"]["questions"] == ["which fixture?"]


@pytest.mark.asyncio
async def test_writes_keep_the_final_newline():
    from crunch_gateway.tools import ToolExecutor

    sb = ContractSandboxes()
    cid = await sb.create("alice", "s1")
    sb.fs[cid] = {"keep.txt": b"no newline", "code.py": b"a = 1\nb = 2\n"}
    ex = ToolExecutor(sb, cid, 4000)
    await ex.call("write_file", {"path": "new.py", "content": "x = 1"})
    await ex.call("write_file", {"path": "keep.txt", "content": "still none"})  # the file never had one
    await ex.call("edit_file", {"path": "code.py", "old_string": "b = 2\n", "new_string": "b = 3"})
    assert sb.fs[cid] == {"new.py": b"x = 1\n", "keep.txt": b"still none", "code.py": b"a = 1\nb = 3\n"}
