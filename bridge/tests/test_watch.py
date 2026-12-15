"""`crunch watch`: SSE parsing, rendering, target resolution, and the TUI driven by a fake gateway."""

import asyncio
import json

import httpx
import pytest
from rich.console import Console

from crunch_bridge.cli import resolve_target
from crunch_bridge.config import Config
from crunch_bridge.fmt import as_list, compact_number, duration, usd
from crunch_bridge.watch.client import GatewayClient, parse_sse
from crunch_bridge.watch.render import group_tool_results, metrics_table, render_entry

USAGE = {"prompt_tokens": 1200, "completion_tokens": 300, "cached_tokens": 600, "total_tokens": 1500, "llm_calls": 2,
         "tool_calls": 1, "llm_seconds": 3.0, "tool_seconds": 0.5, "est_savings_usd": 0.0135}
JOB = {"job_id": "j1", "session_id": "s1", "owner": "bob", "label": "/wt/shop", "state": "coding", "phase": "code",
       "task": "t", "plan": None, "result": None, "error": None, "created": 1, "updated": 2, "next_seq": 6,
       "usage": {"total": USAGE, "plan": USAGE, "code": USAGE}}
ENTRIES = [
    {"seq": 0, "ts": 1, "phase": "plan", "kind": "task", "text": "Add rate limiting"},
    {"seq": 1, "ts": 2, "phase": "plan", "kind": "state", "state": "planning"},
    {"seq": 2, "ts": 3, "phase": "plan", "kind": "assistant", "text": "Looking around", "latency_ms": 900,
     "finish_reason": "tool_calls", "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "cached_tokens": 600},
     "tool_calls": [{"id": "c1", "name": "run", "arguments": json.dumps({"command": "pytest -q"})},
                    {"id": "c2", "name": "edit_file", "arguments": json.dumps(
                        {"path": "a.py", "old_string": "x = 1\n", "new_string": "x = 2\n"})}]},
    {"seq": 3, "ts": 4, "phase": "plan", "kind": "tool_result", "tool_call_id": "c1", "name": "run",
     "output": "[exit 1]\n1 failed", "truncated": False, "duration_ms": 1200},
    {"seq": 4, "ts": 5, "phase": "plan", "kind": "plan",
     "plan": {"understanding": "u", "approach": "a", "files_to_change": "a.py", "risks": "- one\n- two"}},
    {"seq": 5, "ts": 6, "phase": "code", "kind": "planner", "action": "approve", "text": "go"},
]


def text_of(renderable) -> str:
    console = Console(record=True, width=120, color_system=None)
    console.print(renderable)
    return console.export_text()


def test_parse_sse_handles_comments_multiline_and_split_events():
    lines = [": ping", "", "event: entry", 'data: {"seq": 0}', "", "event: job", "data: line1", "data: line2", "",
             "event: entry", 'data: {"seq": 1}']
    assert list(parse_sse(lines)) == [("entry", '{"seq": 0}'), ("job", "line1\nline2"), ("entry", '{"seq": 1}')]


def test_formatting_helpers():
    assert compact_number(1234) == "1.2k" and compact_number(2_500_000) == "2.5M" and compact_number(12) == "12"
    assert usd(0.5) == "$0.50" and usd(12_000) == "$12k"
    assert duration(0.25) == "250 ms" and duration(245) == "4m 05s" and duration(3720) == "1h 02m"
    assert as_list("- a\n2. b") == ["a", "b"] and as_list(["x"]) == ["x"] and as_list(None) == []


def test_group_tool_results():
    rest, results = group_tool_results(list(reversed(ENTRIES)))
    assert [e["seq"] for e in rest] == [0, 1, 2, 4, 5]
    assert set(results) == {"c1"}


def test_every_kind_renders():
    _, results = group_tool_results(ENTRIES)
    out = "".join(text_of(render_entry(e, results)) for e in ENTRIES if e["kind"] != "tool_result")
    assert "Task from Claude" in out and "Add rate limiting" in out
    assert "planning" in out
    assert "Local model" in out and "in 1.2k · out 300 · cached 600" in out
    assert "pytest -q" in out and "failed" in out and "1 failed" in out
    assert "- x = 1" in out and "+ x = 2" in out
    assert "• one" in out and "• two" in out and "• a.py" in out  # string list fields are split, not per-character
    assert "Claude approved the plan" in out
    for kind, extra in (("nudge", {"text": "keep going"}), ("compaction", {"elided": 3}), ("error", {"text": "boom"}),
                        ("result", {"result": {"summary": "done", "open_issues": "x"}})):
        assert text_of(render_entry({"seq": 9, "ts": 1, "kind": kind, **extra}))
    assert render_entry({"seq": 9, "kind": "mystery"}) is None
    assert render_entry({}) is None


def test_metrics_table():
    out = text_of(metrics_table(JOB))
    assert "$0.01" in out and "1.2k" in out and "50%" in out and "100 tok/s" in out
    assert "No job selected" in text_of(metrics_table(None))


def test_resolve_target(tmp_path):
    threads = [{"session_id": "s1", "label": "/wt/a", "jobs": [{"job_id": "j1"}]},
               {"session_id": "s2", "label": str(tmp_path), "jobs": []}]
    assert resolve_target(threads, "j1", None) == ("s1", "j1")
    assert resolve_target(threads, "s2", None) == ("s2", None)
    assert resolve_target(threads, str(tmp_path), None) == ("s2", None)
    assert resolve_target(threads, "/wt/a", None) == ("s1", None)
    assert resolve_target(threads, "nope", None) == (None, None)
    assert resolve_target(threads, None, "/wt/a") == ("s1", None)
    assert resolve_target(threads, None, None) == (None, None)


def fake_gateway(admin: bool = False, threads: list[dict] | None = None):
    threads = threads if threads is not None else [
        {"session_id": "s1", "owner": "bob", "label": "/wt/shop", "state": "coding", "usage": USAGE, "jobs": [JOB],
         "created": 0, "last_used": 0, "idle_seconds": 0, "active_job_id": "j1"},
        {"session_id": "s2", "owner": "bob", "label": "/wt/idle", "state": "idle", "usage": USAGE, "jobs": [],
         "created": 0, "last_used": 0, "idle_seconds": 0, "active_job_id": None},
    ]
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        p = req.url.path
        if p == "/v1/me":
            return httpx.Response(200, json={"user": "bob", "admin": admin})
        if p == "/v1/threads":
            return httpx.Response(200, json={"threads": threads})
        if p.endswith("/stream"):
            body = "".join(f"event: entry\ndata: {json.dumps(e)}\n\n" for e in ENTRIES)
            body += f"event: job\ndata: {json.dumps(JOB)}\n\n: ping\n\nevent: end\ndata: {{}}\n\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        if p.endswith("/diff"):
            return httpx.Response(200, text="--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
        return httpx.Response(404, json={"detail": "not found"})

    cfg = Config(url="http://gw", key="k")
    return GatewayClient(cfg, httpx.AsyncClient(base_url="http://gw", transport=httpx.MockTransport(handler))), calls


async def test_client_stream_parses_events_and_stops_at_end():
    client, _ = fake_gateway()
    got = [(ev, d.get("seq")) async for ev, d in client.stream("j1")]
    assert [g for g in got if g[0] == "entry"] == [("entry", i) for i in range(6)]
    assert got[-2][0] == "job" and got[-1][0] == "end"


async def test_tui_follows_the_selected_thread():
    from crunch_bridge.watch.app import WatchApp

    client, calls = fake_gateway(admin=False)
    app = WatchApp(client, {"user": "bob", "admin": False}, here="/wt/shop", poll_seconds=60)
    async with app.run_test(size=(160, 48)) as pilot:
        for _ in range(40):
            await pilot.pause(0.05)
            if app.state_of()["entries"] == len(ENTRIES):
                break
        assert app.state_of() == {"threads": 2, "entries": len(ENTRIES), "job": "j1"}
        assert app.get_job()["usage"]["total"]["total_tokens"] == 1500
        assert "1.5k" in app.export_screenshot() and "shop" in app.export_screenshot()
        await pilot.press("a")  # not an admin: a notification, no crash, still own threads
        await pilot.pause(0.1)
        assert app.all_users is False
        assert not any("all=true" in c for c in calls)
        await pilot.press("e")  # expand re-renders everything
        await pilot.pause(0.1)
        assert app.state_of()["entries"] == len(ENTRIES)
        await pilot.press("d")
        await pilot.pause(0.2)
        assert type(app.screen).__name__ == "DiffScreen"
        await pilot.press("escape")
        await pilot.press("q")


async def test_tui_admin_can_switch_to_all_users():
    from crunch_bridge.watch.app import WatchApp

    client, calls = fake_gateway(admin=True)
    app = WatchApp(client, {"user": "alice", "admin": True}, poll_seconds=60)
    async with app.run_test(size=(160, 48)) as pilot:
        await pilot.pause(0.2)
        await pilot.press("a")
        await pilot.pause(0.2)
        assert app.all_users is True and any("all=true" in c for c in calls)


async def test_tui_empty_state():
    from crunch_bridge.watch.app import WatchApp

    client, _ = fake_gateway(threads=[])
    app = WatchApp(client, {"user": "bob", "admin": False}, poll_seconds=60)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause(0.2)
        assert "No active threads" in str(app.query_one(".empty").render())


def _thread(sid: str, label: str, job: dict | None) -> dict:
    return {"session_id": sid, "owner": "bob", "label": label, "state": "coding", "usage": USAGE,
            "jobs": [job] if job else [], "created": 0, "last_used": 0, "idle_seconds": 0,
            "active_job_id": job and job["job_id"]}


async def test_tui_survives_the_last_thread_closing():
    from crunch_bridge.watch.app import WatchApp

    threads = [_thread("s1", "/wt/shop", JOB)]
    client, _ = fake_gateway(threads=threads)
    app = WatchApp(client, {"user": "bob", "admin": False}, poll_seconds=60)
    async with app.run_test(size=(160, 48)) as pilot:
        await pilot.pause(0.3)
        threads.clear()
        for _ in range(3):  # every poll after the close used to remount a duplicate #empty and crash
            app.refresh_threads()
            await pilot.pause(0.1)
        assert app.thread is None and app.job_id is None
        assert len(app.query(".empty")) == 1
        assert "No active threads" in str(app.query_one(".empty").render())
        await pilot.press("d", "j", "e")  # actions on the vanished thread are harmless
        await pilot.pause(0.1)
        assert app.is_running


async def test_tui_moves_on_when_the_selected_thread_closes():
    from crunch_bridge.watch.app import WatchApp

    other = {**JOB, "job_id": "j2", "session_id": "s2", "label": "/wt/other"}
    threads = [_thread("s1", "/wt/shop", JOB), _thread("s2", "/wt/other", other)]
    client, _ = fake_gateway(threads=threads)
    app = WatchApp(client, {"user": "bob", "admin": False}, select="s1", poll_seconds=60)
    async with app.run_test(size=(160, 48)) as pilot:
        await pilot.pause(0.3)
        assert app.thread["session_id"] == "s1"
        del threads[0]
        app.refresh_threads()
        await pilot.pause(0.3)
        assert app.thread["session_id"] == "s2" and app.job_id == "j2"
        assert app.state_of()["entries"] == len(ENTRIES)
