"""Context collection: push, hot/cold reaping, request relay, and isolation between users."""

import threading
import time

import pytest
from test_gateway import H, env, tarball  # noqa: F401  (env is a fixture)

from crunch_gateway import context
from crunch_gateway.app import app
from crunch_gateway.sandbox import SandboxError, safe_context_relpath
from crunch_gateway.tools import READ_TOOLS, ToolExecutor


@pytest.fixture(autouse=True)
def fresh_registry(monkeypatch):
    monkeypatch.setattr(context, "REGISTRY", context.ContextRegistry())


def open_session(client, user, label=None):
    sid = client.post("/v1/sessions", json={"label": label or f"/wt/{user}"}, headers=H(user)).json()["session_id"]
    assert client.post(f"/v1/sessions/{sid}/sync", content=tarball({"a.py": "x"}), headers=H(user)).status_code == 200
    return sid


def container(sid):
    return app.state.store._sessions[sid].container_id


def put(client, user, sid, root, files, digest="d1", mode="replace"):
    return client.put(f"/v1/sessions/{sid}/context/{root}?digest={digest}&mode={mode}",
                      content=tarball(files), headers=H(user))


def test_push_records_roots_and_keeps_context_out_of_workspace(env):
    client, _, sandboxes = env
    sid = open_session(client, "alice")
    r = put(client, "alice", sid, "deps-node-root", {"pkg/index.d.ts": "export type T = 1"})
    assert r.status_code == 200, r.text
    assert r.json()["files"] == 1
    cid = container(sid)
    assert sandboxes.context[cid] == {"deps-node-root/pkg/index.d.ts": b"export type T = 1"}
    assert "pkg/index.d.ts" not in sandboxes.fs[cid]
    assert (cid, "deps-node-root") in sandboxes.indexed

    st = client.get(f"/v1/sessions/{sid}/context", headers=H("alice")).json()
    assert st["hot"] is True and st["roots"]["deps-node-root"]["digest"] == "d1"
    assert st["bridge_online"] is False

    # merge adds files and counts; replace starts the root over
    put(client, "alice", sid, "deps-node-root", {"pkg/b.js": "b"}, digest="d2", mode="merge")
    st = client.get(f"/v1/sessions/{sid}/context", headers=H("alice")).json()
    assert st["roots"]["deps-node-root"] == {"digest": "d2", "files": 2}
    put(client, "alice", sid, "deps-node-root", {"pkg/c.js": "c"}, digest="d3")
    assert set(sandboxes.context[cid]) == {"deps-node-root/pkg/c.js"}


@pytest.mark.parametrize("root", ["..", ".index", "A", "a b", "x/y", "-x"])
def test_bad_root_names_rejected(env, root):
    client, *_ = env
    sid = open_session(client, "alice")
    assert put(client, "alice", sid, root, {"f": "f"}).status_code in (400, 404, 405)


def test_bad_mode_rejected(env):
    client, *_ = env
    sid = open_session(client, "alice")
    assert put(client, "alice", sid, "ok", {"f": "f"}, mode="append").status_code == 400


def test_context_endpoints_do_not_touch_session(env):
    client, *_ = env
    sid = open_session(client, "alice")
    sess = app.state.store._sessions[sid]
    sess.last_used = 123.0
    client.get(f"/v1/sessions/{sid}/context", headers=H("alice"))
    client.get(f"/v1/sessions/{sid}/context/requests?wait=0", headers=H("alice"))
    assert sess.last_used == 123.0


def test_cold_session_context_is_wiped_and_push_refused(env):
    client, _, sandboxes = env
    sid = open_session(client, "alice")
    put(client, "alice", sid, "sibling-lib", {"lib.py": "def f(): pass"})
    cid = container(sid)
    gen = client.get(f"/v1/sessions/{sid}/context", headers=H("alice")).json()["generation"]
    client.get(f"/v1/sessions/{sid}/context/requests?wait=0", headers=H("alice"))     # bridge polled: online

    app.state.store._sessions[sid].last_used = time.time() - context.IDLE_SECONDS - 5
    client.portal.call(context.reap, app)

    assert cid not in sandboxes.context
    assert cid in sandboxes.fs, "workspace must survive a cold period"
    st = client.get(f"/v1/sessions/{sid}/context", headers=H("alice")).json()
    assert st["hot"] is False and st["roots"] == {} and st["generation"] == gen + 1
    assert st["bridge_online"] is False, "a cold reset must not leave the bridge counted as online"
    assert put(client, "alice", sid, "sibling-lib", {"lib.py": "x"}).status_code == 409

    # activity makes it hot again and collection starts over
    client.post(f"/v1/sessions/{sid}/sync", content=tarball({"a.py": "y"}), headers=H("alice"))
    assert put(client, "alice", sid, "sibling-lib", {"lib.py": "x"}).status_code == 200


def test_hot_session_is_not_wiped(env):
    client, _, sandboxes = env
    sid = open_session(client, "alice")
    put(client, "alice", sid, "history", {"repo.bundle": "b"})
    client.portal.call(context.reap, app)
    assert sandboxes.context[container(sid)]


def test_request_relay_round_trip(env):
    client, _, sandboxes = env
    sid = open_session(client, "alice")
    cid = container(sid)
    executor = ToolExecutor(sandboxes, cid, 24000)
    out: dict = {}

    # the bridge polls first, so it counts as online
    assert client.get(f"/v1/sessions/{sid}/context/requests?wait=0", headers=H("alice")).json()["requests"] == []

    def model():
        out["text"] = client.portal.call(
            executor.call, "request_context", {"paths": ["../shared/util.py"], "symbols": ["Widget"], "reason": "r"})

    t = threading.Thread(target=model)
    t.start()
    polled = client.get(f"/v1/sessions/{sid}/context/requests?wait=10", headers=H("alice")).json()
    assert polled["hot"] is True
    [req] = polled["requests"]
    assert req["paths"] == ["../shared/util.py"] and req["symbols"] == ["Widget"]
    put(client, "alice", sid, "requested", {"sibling-shared/util.py": "def util(): ..."}, mode="merge")
    r = client.post(f"/v1/sessions/{sid}/context/requests/{req['id']}", headers=H("alice"),
                    json={"files": ["sibling-shared/util.py"], "denied": ["~/.ssh/id_rsa: denied"], "missing": [],
                          "note": ""})
    assert r.status_code == 200
    t.join(10)
    assert not t.is_alive()
    assert "requested/sibling-shared/util.py" in out["text"]
    assert "id_rsa" in out["text"]
    # delivered requests are not handed out twice
    assert client.get(f"/v1/sessions/{sid}/context/requests?wait=0", headers=H("alice")).json()["requests"] == []


def test_request_context_offline_bridge_returns_fast(env):
    client, _, sandboxes = env
    sid = open_session(client, "alice")
    executor = ToolExecutor(sandboxes, container(sid), 24000)
    t0 = time.monotonic()
    text = client.portal.call(executor.call, "request_context", {"query": "foo"})
    assert time.monotonic() - t0 < 5
    assert "offline" in text.lower()


def test_unknown_request_id_is_404(env):
    client, *_ = env
    sid = open_session(client, "alice")
    r = client.post(f"/v1/sessions/{sid}/context/requests/nope", json={"files": []}, headers=H("alice"))
    assert r.status_code == 404


def test_other_users_cannot_see_or_feed_context(env):
    client, _, sandboxes = env
    sid = open_session(client, "alice")
    put(client, "alice", sid, "history", {"repo.bundle": "ALICE-HISTORY"})
    bob = H("bob")
    for method, url, kw in [
        ("get", f"/v1/sessions/{sid}/context", {}),
        ("put", f"/v1/sessions/{sid}/context/history?digest=x&mode=replace", {"content": tarball({"x": "x"})}),
        ("get", f"/v1/sessions/{sid}/context/requests?wait=0", {}),
        ("post", f"/v1/sessions/{sid}/context/requests/abc", {"json": {"files": []}}),
    ]:
        r = getattr(client, method)(url, headers=bob, **kw)
        assert r.status_code == 404, (method, url, r.status_code, r.text)
    assert sandboxes.context[container(sid)] == {"history/repo.bundle": b"ALICE-HISTORY"}

    # bob's own session polls never see alice's requests
    bob_sid = open_session(client, "bob")
    assert container(bob_sid) != container(sid)
    assert client.get(f"/v1/sessions/{bob_sid}/context", headers=bob).json()["roots"] == {}


def test_closed_session_state_is_dropped(env):
    client, *_ = env
    sid = open_session(client, "alice")
    put(client, "alice", sid, "history", {"repo.bundle": "b"})
    cid = container(sid)
    client.delete(f"/v1/sessions/{sid}", headers=H("alice"))
    client.portal.call(context.reap, app)
    assert context.REGISTRY.peek(cid) is None


def test_model_tools_are_offered():
    names = {t["function"]["name"] for t in READ_TOOLS}
    assert {"list_context", "read_context", "search_context", "find_definition", "find_references",
            "request_context"} <= names


def test_context_paths_cannot_escape():
    for bad in ["../etc/passwd", "/context/../workspace/a", ".index/x.sqlite", "", "/opt/runtimes/x"]:
        with pytest.raises(SandboxError):
            safe_context_relpath(bad)
    assert safe_context_relpath("/context/history/repo.git/HEAD") == "history/repo.git/HEAD"
    assert safe_context_relpath("deps-node-root/a.ts") == "deps-node-root/a.ts"
