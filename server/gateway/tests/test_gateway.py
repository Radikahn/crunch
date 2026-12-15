"""Gateway tests with a fake LLM and fake sandboxes. Focus: no context crosses between users."""

import io
import json
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crunch_gateway.app import app
from crunch_gateway.auth import KeyStore, cache_salt
from crunch_gateway.config import Settings
from crunch_gateway.sandbox import ExecResult, safe_relpath
from crunch_gateway.usage import Ledger

PROMPTS = Path(__file__).resolve().parents[3] / "prompts"
KEYS = {"alice": "key-alice", "bob": "key-bob"}


class FakeSandboxes:
    def __init__(self):
        self.fs: dict[str, dict[str, bytes]] = {}
        self.baseline: dict[str, dict[str, bytes]] = {}
        self.owner: dict[str, str] = {}
        self.context: dict[str, dict[str, bytes]] = {}
        self.indexed: list[tuple[str, str]] = []

    async def create(self, user, session_id):
        cid = f"c-{user}-{session_id}"
        self.fs[cid], self.baseline[cid], self.owner[cid] = {}, {}, user
        return cid

    async def destroy(self, cid):
        self.fs.pop(cid, None)
        self.context.pop(cid, None)

    async def exec(self, cid, cmd, timeout=300):
        return ExecResult(0, f"ran in {cid}: {cmd}")

    async def read_file(self, cid, path):
        return self.fs[cid][safe_relpath(path)]

    async def write_file(self, cid, path, data):
        self.fs[cid][safe_relpath(path)] = data

    async def sync(self, cid, archive):
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
            files = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
        self.fs[cid] = dict(files)
        self.baseline[cid] = dict(files)
        return {"files": len(files), "deleted": 0}

    # /context, kept apart from the workspace files
    async def put_context(self, cid, root, archive, replace):
        ctx = self.context.setdefault(cid, {})
        if replace:
            for k in [k for k in ctx if k.startswith(f"{root}/")]:
                del ctx[k]
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
            files = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
        for name, data in files.items():
            ctx[f"{root}/{name}"] = data
        return len(files)

    async def clear_context(self, cid):
        self.context.pop(cid, None)

    async def index_context(self, cid, root):
        self.indexed.append((cid, root))

    async def patch(self, cid):
        changed = sorted(p for p, d in self.fs[cid].items() if self.baseline[cid].get(p) != d)
        return "".join(f"+++ b/{p}\n{self.fs[cid][p].decode()}\n" for p in changed)


class FakeLLM:
    """Plan phase: submit_plan echoing the task. Code phase: write a file containing the task, then finish."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def _prepare(self, user, payload):
        body = dict(payload)
        body["cache_salt"] = cache_salt("test-secret", user)
        return body

    async def chat(self, user, payload):
        body = self._prepare(user, payload)
        self.calls.append((user, body))
        tool_names = {t["function"]["name"] for t in body.get("tools", [])}
        task = body["messages"][1]["content"] if len(body.get("messages", [])) > 1 else ""
        n = len(body.get("messages", []))
        if "submit_plan" in tool_names:
            call = ("submit_plan", {"understanding": task, "approach": "x", "files_to_change": ["out.txt"]})
        elif body["messages"][-1]["role"] == "tool" and body["messages"][-1]["content"].startswith("wrote"):
            call = ("finish", {"summary": "done"})
        elif tool_names:
            call = ("write_file", {"path": "out.txt", "content": task})
        else:
            return {"choices": [{"message": {"role": "assistant", "content": "hi"}}], "usage": {}}
        return {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": f"call{n}", "type": "function",
                 "function": {"name": call[0], "arguments": json.dumps(call[1])}}]}}],
            "usage": {"prompt_tokens": 10},
        }

    async def healthy(self):
        return True


@pytest.fixture
def env(tmp_path):
    keys = tmp_path / "keys.yaml"
    keys.write_text("users:\n" + "".join(f"  {u}: {k}\n" for u, k in KEYS.items()))
    app.state.settings = Settings(keys_file=keys, prompts_dir=PROMPTS, cache_salt_secret="test-secret")
    app.state.keys = KeyStore(keys)
    app.state.llm = FakeLLM()
    app.state.sandboxes = FakeSandboxes()
    app.state.ledger = Ledger(tmp_path / "metrics.db")
    with TestClient(app) as client:
        yield client, app.state.llm, app.state.sandboxes
    for attr in ("settings", "keys", "llm", "sandboxes", "ledger"):
        delattr(app.state, attr)


def H(user):
    return {"Authorization": f"Bearer {KEYS[user]}"}


def tarball(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def run_job(client, user, task, files):
    sid = client.post("/v1/sessions", json={"label": f"/wt/{user}"}, headers=H(user)).json()["session_id"]
    assert client.post(f"/v1/sessions/{sid}/sync", content=tarball(files), headers=H(user)).status_code == 200
    job = client.post("/v1/jobs", json={"session_id": sid, "task": task}, headers=H(user)).json()
    j = client.get(f"/v1/jobs/{job['job_id']}/wait?timeout=10", headers=H(user)).json()
    assert j["state"] == "awaiting_approval", j
    client.post(f"/v1/jobs/{job['job_id']}/respond", json={"approve": True}, headers=H(user))
    j = client.get(f"/v1/jobs/{job['job_id']}/wait?timeout=10", headers=H(user)).json()
    assert j["state"] == "done", j
    return sid, job["job_id"]


def test_auth_required(env):
    client, *_ = env
    assert client.get("/v1/me").status_code == 401
    assert client.get("/v1/me", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/v1/me", headers=H("alice")).json()["user"] == "alice"


def test_full_flow_returns_patch(env):
    client, *_ = env
    sid, _ = run_job(client, "alice", "TASK-ALICE", {"a.py": "print(1)\n"})
    patch = client.get(f"/v1/sessions/{sid}/patch", headers=H("alice")).text
    assert "out.txt" in patch and "TASK-ALICE" in patch and "a.py" not in patch


def test_users_cannot_touch_each_others_sessions_or_jobs(env):
    client, *_ = env
    sid, jid = run_job(client, "alice", "SECRET-ALICE", {"a.py": "x"})
    bob = H("bob")
    for method, url, kw in [
        ("get", f"/v1/sessions/{sid}/patch", {}),
        ("post", f"/v1/sessions/{sid}/sync", {"content": tarball({"b": "b"})}),
        ("post", f"/v1/sessions/{sid}/exec", {"json": {"command": "cat out.txt"}}),
        ("delete", f"/v1/sessions/{sid}", {}),
        ("get", f"/v1/jobs/{jid}", {}),
        ("get", f"/v1/jobs/{jid}/wait?timeout=1", {}),
        ("post", f"/v1/jobs/{jid}/revise", {"json": {"message": "m"}}),
        ("post", f"/v1/jobs/{jid}/cancel", {}),
        ("post", "/v1/jobs", {"json": {"session_id": sid, "task": "steal"}}),
    ]:
        r = getattr(client, method)(url, headers=bob, **kw)
        assert r.status_code == 404, (method, url, r.status_code, r.text)
    assert "SECRET-ALICE" not in client.get("/v1/me", headers=bob).text
    # Same label from another user gets a different session and container.
    other = client.post("/v1/sessions", json={"label": "/wt/alice"}, headers=bob).json()
    assert other["session_id"] != sid and other["created"] is True


def test_llm_context_never_mixes_users(env):
    client, llm, sandboxes = env
    run_job(client, "alice", "MARKER-ALICE", {"a.py": "ALICE-FILE"})
    run_job(client, "bob", "MARKER-BOB", {"b.py": "BOB-FILE"})
    salts = {}
    for user, body in llm.calls:
        text = json.dumps(body["messages"])
        other = "BOB" if user == "alice" else "ALICE"
        assert f"MARKER-{other}" not in text and f"{other}-FILE" not in text
        salts.setdefault(user, set()).add(body["cache_salt"])
    assert len(salts["alice"]) == 1 and len(salts["bob"]) == 1 and salts["alice"] != salts["bob"]
    assert {sandboxes.owner[c] for c in sandboxes.fs} == {"alice", "bob"}


def test_one_open_job_per_session(env):
    client, *_ = env
    sid = client.post("/v1/sessions", json={"label": "wt"}, headers=H("alice")).json()["session_id"]
    client.post(f"/v1/sessions/{sid}/sync", content=tarball({"a": "a"}), headers=H("alice"))
    client.post("/v1/jobs", json={"session_id": sid, "task": "t1"}, headers=H("alice"))
    r = client.post("/v1/jobs", json={"session_id": sid, "task": "t2"}, headers=H("alice"))
    assert r.status_code == 409


def test_paths_cannot_escape_workspace():
    for bad in ["../etc/passwd", "/workspace/../root", ".git/config", ""]:
        with pytest.raises(Exception):
            safe_relpath(bad)
    assert safe_relpath("/workspace/src/a.ts") == "src/a.ts"
    assert safe_relpath("src/../src/a.ts") == "src/a.ts"
