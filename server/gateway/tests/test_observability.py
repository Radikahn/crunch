"""Observability: traces, usage, admin visibility, the counts-only ledger, and the SSE stream."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from crunch_gateway.app import app
from crunch_gateway.auth import KeyStore
from crunch_gateway.config import Settings
from crunch_gateway.store import Job, JobState, Store
from crunch_gateway.usage import Ledger, Prices, Usage, claude_cost, savings
from test_gateway import PROMPTS, FakeLLM, FakeSandboxes, tarball

KEYS = {"alice": "key-alice", "bob": "key-bob", "carol": "key-carol"}
PRICE_IN, PRICE_OUT, PRICE_CACHE = 5.0, 25.0, 0.5
PRICES = Prices(PRICE_IN, PRICE_OUT, PRICE_CACHE)
ONE = Prices(1, 1, 1, 1)
USAGE = {"prompt_tokens": 1000, "completion_tokens": 200, "prompt_tokens_details": {"cached_tokens": 600}}
SECRET_TASK = "build the thing named zebra-unicorn-42"


class UsageLLM(FakeLLM):
    """The gateway's FakeLLM, but every response reports usage like vLLM does."""

    async def chat(self, user, payload):
        resp = await super().chat(user, payload)
        resp["usage"] = dict(USAGE)
        resp["choices"][0]["finish_reason"] = "tool_calls"
        return resp


@pytest.fixture
def env(tmp_path):
    keys = tmp_path / "keys.yaml"
    keys.write_text("users:\n" + "".join(f"  {u}: {k}\n" for u, k in KEYS.items()) + "admins: [alice]\n")
    app.state.settings = Settings(keys_file=keys, prompts_dir=PROMPTS, cache_salt_secret="test-secret",
                                  price_in_per_mtok=PRICE_IN, price_out_per_mtok=PRICE_OUT,
                                  price_cache_read_per_mtok=PRICE_CACHE)
    app.state.keys = KeyStore(keys)
    app.state.llm = UsageLLM()
    app.state.sandboxes = FakeSandboxes()
    app.state.ledger = Ledger(tmp_path / "metrics.db")
    with TestClient(app) as client:
        yield client, tmp_path / "metrics.db"
    for attr in ("settings", "keys", "llm", "sandboxes", "ledger"):
        delattr(app.state, attr)


def H(user):
    return {"Authorization": f"Bearer {KEYS[user]}"}


def run(client, user, task=SECRET_TASK, label=None):
    sid = client.post("/v1/sessions", json={"label": label or f"/wt/{user}"}, headers=H(user)).json()["session_id"]
    client.post(f"/v1/sessions/{sid}/sync", content=tarball({"README": "x"}), headers=H(user))
    jid = client.post("/v1/jobs", json={"session_id": sid, "task": task}, headers=H(user)).json()["job_id"]
    assert client.get(f"/v1/jobs/{jid}/wait?timeout=10", headers=H(user)).json()["state"] == "awaiting_approval"
    client.post(f"/v1/jobs/{jid}/respond", json={"approve": True, "message": "go"}, headers=H(user))
    assert client.get(f"/v1/jobs/{jid}/wait?timeout=10", headers=H(user)).json()["state"] == "done"
    return sid, jid


def test_trace_records_the_whole_conversation(env):
    client, _ = env
    sid, jid = run(client, "bob")
    t = client.get(f"/v1/jobs/{jid}/trace", headers=H("bob")).json()
    entries = t["entries"]
    seqs = [e["seq"] for e in entries]
    assert seqs == sorted(seqs) == list(range(len(entries))) and t["next_seq"] == len(entries)
    kinds = [e["kind"] for e in entries]
    assert kinds[0] == "task" and entries[0]["text"] == SECRET_TASK
    for k in ("state", "assistant", "plan", "planner", "tool_result", "result"):
        assert k in kinds, k
    # Planner approval is recorded before the switch to coding, and the plan comes before it.
    assert kinds.index("plan") < kinds.index("planner")
    planner = entries[kinds.index("planner")]
    assert planner["action"] == "approve" and planner["text"] == "go"
    assert [e["state"] for e in entries if e["kind"] == "state"] == ["planning", "awaiting_approval", "coding", "done"]

    a = next(e for e in entries if e["kind"] == "assistant" and e["phase"] == "code")
    assert a["usage"] == {"prompt_tokens": 1000, "completion_tokens": 200, "cached_tokens": 600}
    assert a["tool_calls"][0]["name"] == "write_file" and isinstance(a["tool_calls"][0]["arguments"], str)
    assert a["latency_ms"] >= 0 and a["finish_reason"] == "tool_calls"
    r = next(e for e in entries if e["kind"] == "tool_result")
    assert r["tool_call_id"] == a["tool_calls"][0]["id"] and r["name"] == "write_file"
    assert r["truncated"] is False and r["duration_ms"] >= 0
    assert {e["phase"] for e in entries} == {"plan", "code"}

    later = client.get(f"/v1/jobs/{jid}/trace?since=5&limit=2", headers=H("bob")).json()["entries"]
    assert [e["seq"] for e in later] == [5, 6]


def test_usage_per_phase_total_and_savings(env):
    client, _ = env
    sid, jid = run(client, "bob")
    thread = client.get(f"/v1/threads/{sid}", headers=H("bob")).json()
    job = thread["jobs"][0]
    plan, code, total = job["usage"]["plan"], job["usage"]["code"], job["usage"]["total"]
    assert plan["llm_calls"] == 1 and code["llm_calls"] == 2  # plan: submit_plan; code: write_file, finish
    assert code["tool_calls"] == 1 and plan["tool_calls"] == 0
    assert total["prompt_tokens"] == 3000 and total["completion_tokens"] == 600 and total["cached_tokens"] == 1800
    assert total["total_tokens"] == 3600
    assert total["est_savings_usd"] == pytest.approx(
        (1200 * PRICE_IN + 1800 * PRICE_CACHE + 600 * PRICE_OUT) / 1e6)
    assert thread["usage"] == total
    assert thread["state"] == "done" and thread["active_job_id"] == jid
    assert job["owner"] == "bob" and job["label"] == "/wt/bob" and job["task"] == SECRET_TASK
    assert job["plan"]["files_to_change"] == ["out.txt"] and job["result"] == {"summary": "done"}


def test_engineers_only_see_their_own(env):
    client, _ = env
    a_sid, a_jid = run(client, "alice")
    b_sid, _ = run(client, "bob")
    for path in (f"/v1/threads/{a_sid}", f"/v1/threads/{a_sid}/diff", f"/v1/threads/{a_sid}/file?path=out.txt",
                 f"/v1/jobs/{a_jid}/trace", f"/v1/jobs/{a_jid}/stream"):
        assert client.get(path, headers=H("bob")).status_code == 404, path
    assert client.get("/v1/threads?all=true", headers=H("bob")).status_code == 403
    assert client.get("/v1/admin/usage", headers=H("bob")).status_code == 403
    assert client.get("/v1/admin/overview", headers=H("bob")).status_code == 403
    mine = client.get("/v1/threads", headers=H("bob")).json()["threads"]
    assert [t["session_id"] for t in mine] == [b_sid]
    assert client.get("/v1/me", headers=H("bob")).json()["admin"] is False
    # Observability never lets an admin act on someone else's job.
    assert client.post(f"/v1/jobs/{a_jid}/cancel", headers=H("bob")).status_code == 404


def test_admin_sees_everyone_and_is_audited(env, caplog):
    client, _ = env
    b_sid, b_jid = run(client, "bob")
    run(client, "carol")
    assert client.get("/v1/me", headers=H("alice")).json()["admin"] is True
    owners = {t["owner"] for t in client.get("/v1/threads?all=true", headers=H("alice")).json()["threads"]}
    assert owners == {"bob", "carol"}
    assert client.get("/v1/threads", headers=H("alice")).json()["threads"] == []  # default: own only
    with caplog.at_level("INFO", logger="crunch"):
        assert client.get(f"/v1/jobs/{b_jid}/trace", headers=H("alice")).status_code == 200
        f = client.get(f"/v1/threads/{b_sid}/file?path=out.txt", headers=H("alice")).json()
    assert f == {"path": "out.txt", "content": SECRET_TASK.join(["# Task from the planner\n\n", "\n"])}
    assert any("admin alice viewed trace of job" in r.message and "of bob" in r.message for r in caplog.records)
    assert not any(SECRET_TASK in r.message for r in caplog.records)
    # Admins can read but not act.
    assert client.post(f"/v1/jobs/{b_jid}/revise", json={"message": "x"}, headers=H("alice")).status_code == 404

    o = client.get("/v1/admin/overview", headers=H("alice")).json()
    assert o["users"] == ["alice", "bob", "carol"] and o["users_active"] == 2 and o["sessions"] == 2
    assert o["jobs_by_state"] == {"done": 2} and o["live_usage"]["total_tokens"] == 7200


def test_file_errors(env):
    client, _ = env
    sid, _ = run(client, "bob")
    assert client.get(f"/v1/threads/{sid}/file?path=nope.txt", headers=H("bob")).status_code == 400
    assert client.get(f"/v1/threads/{sid}/file?path=../../etc/passwd", headers=H("bob")).status_code == 400


def test_usage_reports_and_ledger_has_no_content(env):
    client, db = env
    run(client, "bob")
    run(client, "carol")
    mine = client.get("/v1/usage?days=7", headers=H("bob")).json()
    assert mine["days"] == 7 and len(mine["by_day"]) == 7
    assert [u["user"] for u in mine["by_user"]] == ["bob"]
    assert mine["by_day"][-1]["total_tokens"] == 3600 and sum(d["total_tokens"] for d in mine["by_day"]) == 3600
    assert mine["totals"]["llm_calls"] == 3 and mine["totals"]["tool_calls"] == 1
    assert mine["recent_jobs"][0]["state"] == "done" and mine["recent_jobs"][0]["finished"] is not None
    assert mine["recent_jobs"][0]["total_tokens"] == 3600

    org = client.get("/v1/admin/usage?days=30", headers=H("alice")).json()
    assert len(org["by_day"]) == 30 and org["totals"]["total_tokens"] == 7200
    assert {u["user"]: u["jobs"] for u in org["by_user"]} == {"bob": 1, "carol": 1}
    one = client.get("/v1/admin/usage?user=carol", headers=H("alice")).json()
    assert [u["user"] for u in one["by_user"]] == ["carol"]

    for f in db.parent.glob("metrics.db*"):
        assert SECRET_TASK.encode() not in f.read_bytes()


def test_stream_replays_then_ends_when_session_closes(env):
    client, _ = env
    sid, jid = run(client, "bob")
    n = client.get(f"/v1/jobs/{jid}/trace", headers=H("bob")).json()["next_seq"]
    with client.stream("GET", f"/v1/jobs/{jid}/stream?since=0", headers=H("bob")) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        events, seqs = [], []
        lines = r.iter_lines()
        for line in lines:
            if line.startswith("event: "):
                events.append(line[7:])
            elif line.startswith("data: ") and events[-1] == "entry":
                seqs.append(json.loads(line[6:])["seq"])
            if len(seqs) == n and events[-1] == "job":
                break
        assert seqs == list(range(n)) and "job" in events
        client.delete(f"/v1/sessions/{sid}", headers=H("bob"))
        rest = list(lines)
    assert "event: end" in rest


async def test_stream_wakes_on_new_entries():
    job = Job(id="j", owner="u", session_id="s", task="t", require_plan=True)
    waiter = job.activity
    job.add("nudge", text="go")
    assert waiter.is_set() and not job.activity.is_set()
    await asyncio.wait_for(waiter.wait(), 1)


def test_trace_is_capped_but_seq_keeps_counting():
    job = Job(id="j", owner="u", session_id="s", task="t", require_plan=True)
    for _ in range(5010):
        job.add("nudge", text="x")
    assert len(job.trace) == 5000 and job.trace[0]["seq"] == 10 and job.next_seq == 5010


def test_state_changes_reach_the_ledger(tmp_path):
    ledger = Ledger(tmp_path / "m.db")
    from crunch_gateway.app import _track
    job = Job(id="j1", owner="u", session_id="s", task="t", require_plan=True, label="/wt")
    _track(job, ledger)
    job.set_state(JobState.CODING)
    assert ledger.report(1, "u", ONE)["recent_jobs"][0]["finished"] is None
    job.set_state(JobState.FAILED)
    row = ledger.report(1, "u", ONE)["recent_jobs"][0]
    assert row["state"] == "failed" and row["finished"] is not None


def test_ledger_report_windows_and_math(tmp_path):
    ledger = Ledger(tmp_path / "m.db")
    now = time.time()
    ledger.record_llm("a", "j1", "s", "plan", 1_000_000, 100_000, 500_000, 2000, ts=now)
    ledger.record_llm("a", "j1", "s", "code", 1_000_000, 100_000, 0, 1000, ts=now)
    ledger.record_tool("a", "j1", "s", "code", 1500, ts=now)
    ledger.record_llm("b", "j2", "s2", "code", 10, 10, 0, 10, ts=now - 40 * 86400)  # outside window
    r = ledger.report(30, None, PRICES, now=now)
    assert r["totals"]["prompt_tokens"] == 2_000_000 and r["totals"]["llm_calls"] == 2
    assert r["totals"]["tool_calls"] == 1 and r["totals"]["tool_seconds"] == 1.5 and r["totals"]["llm_seconds"] == 3.0
    assert r["totals"]["est_savings_usd"] == savings(2_000_000, 200_000, 500_000, PRICES) == 12.75
    assert [u["user"] for u in r["by_user"]] == ["a"]
    assert r["by_day"][-1]["total_tokens"] == 2_200_000 and all(d["total_tokens"] == 0 for d in r["by_day"][:-1])
    assert Usage(prompt_tokens=1) + Usage(prompt_tokens=2) == Usage(prompt_tokens=3)


def test_store_admin_lookup_rules():
    store = Store()
    job = Job(id="j", owner="bob", session_id="s", task="t", require_plan=True)
    store.add_job(job)
    assert store.job_for("alice", True, "j") is job and store.job_for("bob", False, "j") is job
    with pytest.raises(Exception):
        store.job_for("alice", False, "j")


def test_savings_prices_cache_hits_at_cache_read_rate():
    p = Prices(5, 25, 0.5)
    assert savings(1_000_000, 0, 0, p) == 5.0
    assert savings(1_000_000, 0, 1_000_000, p) == 0.5
    assert savings(1_000_000, 0, 9_000_000, p) == 0.5  # cached never exceeds prompt
    assert claude_cost(1_000_000, 1_000_000, 1_000_000, 1_000_000, Prices(5, 25, 0.5, 6.25)) == 36.75


def test_legacy_net_savings_subtract_waste_infra_and_unsplit_orchestrator(tmp_path):
    ledger = Ledger(tmp_path / "m.db")
    now = time.time()
    p = Prices(5, 25, 0.5, 6.25, counterfactual_factor=0.5, infra_monthly_usd=304.375)  # 10 USD/day
    for job, user, state in (("ok", "a", "done"), ("redo", "a", "done"), ("dead", "b", "failed")):
        ledger.upsert_job(job, user, "s", "/wt", now, state, now)
        ledger.record_llm(user, job, "s", "code", 1_000_000, 0, 0, 1000, ts=now)  # 5 USD gross each
    ledger.set_outcome("redo", "redone")
    ledger.add_revision("ok")
    ledger.set_orchestrator("a", "ok", 0, 0, 1_000_000, 0, 3, ts=now)  # 0.5 USD
    ledger.set_orchestrator("a", "ok", 0, 0, 2_000_000, 0, 5, ts=now)  # replaces, not adds: 1 USD
    r = ledger.report(1, None, p, now=now)
    n = r["net"]
    assert n["method"] == "legacy"
    assert n["gross_usd"] == 15.0 and n["wasted_usd"] == 10.0  # redone + failed-without-outcome
    # A bridge that doesn't split Claude's tokens into parts (before crunch v2): the jobs are reported apart,
    # with all of Claude's cost as overhead, and left out of net savings. Only infra is charged here.
    assert n["avoided_usd"] == 0 and n["overhead_usd"] == 0 and n["infra_usd"] == 10.0 and n["net_usd"] == -10.0
    old = n["pre_v2"]
    assert old["jobs"] == 3 and old["avoided_usd"] == 2.5 and old["orchestrator_usd"] == 1.0
    assert old["overhead_usd"] == 1.0 and old["unsplit_usd"] == 1.0 and old["net_usd"] == 1.5
    assert n["outcomes"] == {"accepted": 0, "redone": 1, "abandoned": 0, "unknown": 2} and n["revisions"] == 1
    assert n["orchestrator"]["turns"] == 5 and n["orchestrator"]["jobs"] == 1
    jobs = {j["job_id"]: j for j in r["recent_jobs"]}
    assert jobs["ok"]["avoided_usd"] == 2.5 and jobs["ok"]["net_usd"] == 1.5 and jobs["ok"]["revisions"] == 1
    assert jobs["redo"]["avoided_usd"] == 0 and jobs["dead"]["orchestrator"] is None
    assert r["by_day"][-1]["net_usd"] == -10.0 and jobs["ok"]["pre_v2"]
    # One user's report carries their share of infra, by model time.
    assert ledger.report(1, "b", p, now=now)["net"]["infra_usd"] == pytest.approx(10 / 3, abs=1e-3)
    with pytest.raises(ValueError):
        ledger.set_outcome("ok", "great")


def test_calibrated_savings_price_the_accepted_change_not_local_tokens(tmp_path):
    ledger = Ledger(tmp_path / "m.db")
    now = time.time()
    p = Prices(5, 25, 0.5, 6.25, avoided_base_usd=0.5, avoided_usd_per_line=0.01)
    for job in ("kept", "redo", "noisy"):
        ledger.upsert_job(job, "a", "s", "/wt", now, "done", now)
    # Local token volume doesn't matter any more: a chatty local model doesn't "save" more.
    ledger.record_llm("a", "kept", "s", "code", 50_000_000, 100_000, 0, 1000, ts=now)
    ledger.record_llm("a", "noisy", "s", "code", 1_000, 10, 0, 1000, ts=now)
    ledger.set_outcome("kept", "accepted", files_changed=3, lines_added=150, lines_deleted=50)  # 0.5 + 2.0
    ledger.set_outcome("noisy", "accepted")  # no stats from an old bridge: base only
    ledger.set_outcome("redo", "redone", lines_added=999, lines_deleted=0)
    mill = {"input_tokens": 0, "cache_write_tokens": 0, "cache_read_tokens": 1_000_000, "output_tokens": 0,
            "turns": 2}  # 0.5 USD each
    for job in ("kept", "redo"):
        ledger.set_orchestrator("a", job, 0, 0, 3_000_000, 0, 6, ts=now)
        ledger.set_orchestrator_parts(job, {"mechanics": mill, "review": mill, "rework": mill})
    ledger.set_orchestrator_parts("kept", {"mechanics": mill, "review": mill})  # replaced as a whole
    ledger.set_orchestrator("a", "noisy", 0, 0, 2_000_000, 0, 4, ts=now)
    ledger.set_orchestrator_parts("noisy", {"mechanics": mill, "spec": mill})  # the spec is design: process
    r = ledger.report(1, None, p, now=now)
    n = r["net"]
    assert n["method"] == "calibrated"
    jobs = {j["job_id"]: j for j in r["recent_jobs"]}
    assert jobs["kept"]["avoided_usd"] == 2.5 and jobs["kept"]["overhead_usd"] == 0.5
    assert jobs["kept"]["process_usd"] == 0.5 and jobs["kept"]["net_usd"] == 2.0
    assert jobs["kept"]["lines_added"] == 150 and jobs["kept"]["parts"] == {"mechanics": 0.5, "review": 0.5}
    assert jobs["noisy"]["avoided_usd"] == 0.5
    assert jobs["noisy"]["overhead_usd"] == 0.5 and jobs["noisy"]["process_usd"] == 0.5 and jobs["noisy"]["net_usd"] == 0
    assert jobs["redo"]["avoided_usd"] == 0 and jobs["redo"]["overhead_usd"] == 1.0  # wasted jobs still cost Claude
    assert jobs["redo"]["net_usd"] == -1.0
    assert n["avoided_usd"] == 3.0 and n["overhead_usd"] == 2.0 and n["process_usd"] == 1.5
    assert n["mechanics_usd"] == 1.5 and n["rework_usd"] == 0.5 and n["net_usd"] == 1.0
    assert n["lines_accepted"] == 200 and n["accepted_without_stats"] == 1
    assert r["by_user"][0]["net_usd"] == 1.0 and r["by_day"][-1]["avoided_usd"] == 3.0
    with pytest.raises(ValueError):
        ledger.set_orchestrator_parts("kept", {"planning": mill})


def test_old_ledger_gets_new_job_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE jobs (job_id TEXT PRIMARY KEY, user TEXT NOT NULL, session_id TEXT NOT NULL, "
              "label TEXT NOT NULL, created REAL NOT NULL, finished REAL, state TEXT NOT NULL)")
    c.execute("INSERT INTO jobs VALUES ('j','u','s','l',0,NULL,'done')")
    c.commit()
    c.close()
    ledger = Ledger(path)
    ledger.set_outcome("j", "accepted")
    assert ledger.report(366, "u", ONE, now=time.time())["recent_jobs"] == []  # created=0 is outside the window
    assert ledger._rows("SELECT revisions, outcome FROM jobs", ()) == [(0, "accepted")]


def test_outcome_and_orchestrator_endpoints(env):
    client, _ = env
    sid, jid = run(client, "bob")
    client.post(f"/v1/jobs/{jid}/revise", json={"message": "fix it"}, headers=H("bob"))
    client.get(f"/v1/jobs/{jid}/wait?timeout=10", headers=H("bob"))
    body = {"input_tokens": 10, "cache_write_tokens": 20, "cache_read_tokens": 30, "output_tokens": 40, "turns": 2}
    assert client.put(f"/v1/jobs/{jid}/orchestrator-usage", json=body, headers=H("carol")).status_code == 404
    assert client.put(f"/v1/jobs/{jid}/orchestrator-usage", json=body, headers=H("bob")).status_code == 200
    assert client.put(f"/v1/jobs/{jid}/outcome", json={"outcome": "nope"}, headers=H("bob")).status_code == 400
    assert client.put(f"/v1/jobs/{jid}/outcome", json={"outcome": "accepted"}, headers=H("carol")).status_code == 404
    assert client.put(f"/v1/jobs/{jid}/outcome", json={"outcome": "accepted"}, headers=H("bob")).status_code == 200
    job = client.get("/v1/usage", headers=H("bob")).json()["recent_jobs"][0]
    assert job["outcome"] == "accepted" and job["revisions"] == 1
    assert job["orchestrator"]["output_tokens"] == 40 and job["orchestrator"]["turns"] == 2
    assert job["parts"] is None and job["overhead_usd"] == job["orchestrator"]["cost_usd"]
    parts = {"mechanics": body, "review": body}
    bad = {**body, "parts": {"planning": body}}
    assert client.put(f"/v1/jobs/{jid}/orchestrator-usage", json=bad, headers=H("bob")).status_code == 400
    assert client.put(f"/v1/jobs/{jid}/orchestrator-usage", json={**body, "parts": parts},
                      headers=H("bob")).status_code == 200
    stats = {"outcome": "accepted", "files_changed": 2, "lines_added": 30, "lines_deleted": 5}
    assert client.put(f"/v1/jobs/{jid}/outcome", json=stats, headers=H("bob")).status_code == 200
    job = client.get("/v1/usage", headers=H("bob")).json()["recent_jobs"][0]
    assert job["lines_added"] == 30 and job["files_changed"] == 2
    assert set(job["parts"]) == {"mechanics", "review"} and job["process_usd"] == job["parts"]["review"]
