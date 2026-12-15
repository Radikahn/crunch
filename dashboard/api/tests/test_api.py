"""Dashboard BFF tests against a fake gateway (httpx MockTransport)."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from crunch_dashboard.app import COOKIE, app
from crunch_dashboard.config import Settings

KEYS = {"crk-alice": ("alice", True), "crk-bob": ("bob", False)}


class DroppedStream(httpx.AsyncByteStream):
    """Sends one event, then the connection dies (gateway restarted or crashed)."""

    async def __aiter__(self):
        yield b"event: entry\ndata: {\"seq\": 0}\n\n"
        raise httpx.ReadError("connection reset")


class FakeGateway:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.revoked: set[str] = set()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.path == "/health":
            return httpx.Response(200, json={"gateway": "ok", "vllm": "ok"})
        key = req.headers.get("authorization", "").removeprefix("Bearer ")
        if key not in KEYS or key in self.revoked:
            return httpx.Response(401, json={"detail": "unknown key"})
        user, admin = KEYS[key]
        p = req.url.path
        if p == "/v1/me":
            return httpx.Response(200, json={"user": user, "admin": admin, "sessions": [], "jobs": []})
        if p == "/v1/threads":
            return httpx.Response(200, json={"threads": [], "params": dict(req.url.params)})
        if p.endswith("/diff"):
            return httpx.Response(200, text="--- a/x\n+++ b/x\n", headers={"content-type": "text/plain"})
        if p.startswith("/v1/admin") and not admin:
            return httpx.Response(403, json={"detail": "admin only"})
        if p == "/v1/jobs/dropped/stream":
            return httpx.Response(200, stream=DroppedStream(), headers={"content-type": "text/event-stream"})
        if p.endswith("/stream"):
            body = b"event: entry\ndata: {\"seq\": 0}\n\n: ping\n\n"
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
        if p == "/v1/threads/other":
            return httpx.Response(404, json={"detail": "session not found"})
        return httpx.Response(200, json={"path": p, "params": dict(req.url.params)})


@pytest.fixture
def env(tmp_path):
    (tmp_path / "index.html").write_text("<!doctype html><title>crunch</title>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    fake = FakeGateway()
    app.state.settings = Settings(crunch_url="http://gw", static_dir=tmp_path)
    app.state.gateway = httpx.AsyncClient(base_url="http://gw", transport=httpx.MockTransport(fake))
    with TestClient(app) as client:
        yield client, fake
    del app.state.settings, app.state.gateway


def login(client, key="crk-bob"):
    r = client.post("/api/login", json={"key": key})
    assert r.status_code == 200, r.text
    return r


def test_login_sets_httponly_cookie_and_me_works(env):
    client, _ = env
    r = login(client, "crk-alice")
    assert r.json() == {"user": "alice", "admin": True}
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert "crk-alice" not in cookie
    assert client.get("/api/me").json() == {"user": "alice", "admin": True}


def test_bad_key_is_401(env):
    client, _ = env
    assert client.post("/api/login", json={"key": "nope"}).status_code == 401
    assert client.post("/api/login", json={"key": ""}).status_code == 422


def test_requires_login(env):
    client, fake = env
    for path in ("/api/me", "/api/threads", "/api/threads/x", "/api/jobs/x/trace", "/api/jobs/x/stream",
                 "/api/usage", "/api/admin/usage", "/api/admin/overview"):
        assert client.get(path).status_code == 401, path
    assert fake.requests == []


def test_proxy_forwards_key_and_only_known_params(env):
    client, fake = env
    login(client)
    body = client.get("/api/threads?all=true&evil=1&days=7").json()
    assert body["params"] == {"all": "true", "days": "7"}
    assert fake.requests[-1].headers["authorization"] == "Bearer crk-bob"
    assert client.get("/api/jobs/j1/trace?since=5&limit=10").json() == {
        "path": "/v1/jobs/j1/trace", "params": {"since": "5", "limit": "10"}}
    assert client.get("/api/threads/s1/file?path=src/a.py").json()["params"] == {"path": "src/a.py"}


def test_status_codes_pass_through(env):
    client, _ = env
    login(client)
    assert client.get("/api/threads/other").status_code == 404
    assert client.get("/api/admin/overview").status_code == 403


def test_diff_is_plain_text(env):
    client, _ = env
    login(client)
    r = client.get("/api/threads/s1/diff")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert r.text.startswith("--- a/x")


def test_gateway_401_ends_session(env):
    client, fake = env
    login(client)
    fake.revoked.add("crk-bob")
    assert client.get("/api/threads").status_code == 401
    fake.revoked.clear()
    assert client.get("/api/me").status_code == 401  # dashboard session was dropped


def test_logout(env):
    client, _ = env
    login(client)
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/me").status_code == 401


def test_sse_passthrough(env):
    client, _ = env
    login(client)
    with client.stream("GET", "/api/jobs/j1/stream?since=0") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        body = b"".join(r.iter_raw())
    assert b"event: entry" in body and json.loads(body.split(b"data: ")[1].split(b"\n")[0]) == {"seq": 0}


def test_sse_ends_cleanly_when_gateway_drops(env):
    client, _ = env
    login(client)
    with client.stream("GET", "/api/jobs/dropped/stream?since=0") as r:
        assert r.status_code == 200
        body = b"".join(r.iter_raw())
    assert b"event: entry" in body


def test_spa_fallback_and_static(env):
    client, _ = env
    assert "crunch" in client.get("/threads/abc").text
    assert client.get("/assets/app.js").text == "console.log(1)"
    assert "immutable" in client.get("/assets/app.js").headers["cache-control"]
    r = client.get("/api/nope")
    assert r.status_code == 404 and r.json() == {"detail": "not found"}
    assert "crunch" in client.get("/../../etc/passwd").text  # traversal falls back to index


def test_health_unauthenticated(env):
    client, _ = env
    assert client.get("/api/health").json() == {"dashboard": "ok", "gateway": {"gateway": "ok", "vllm": "ok"}}
