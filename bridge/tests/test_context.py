import asyncio
import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from crunch_bridge import context
from crunch_bridge.context import ContextConfig, ContextSync, collect, denied, pack_parts, resolve


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def commit(root):
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")


def write(path: Path, text: str | bytes = "x\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())


@pytest.fixture
def layout(tmp_path):
    """tmp/proj (main repo), tmp/other (sibling repo), tmp/notrepo (plain dir)."""
    proj = tmp_path / "proj"
    proj.mkdir()
    git(proj, "init", "-q")
    write(proj / ".gitignore", "node_modules/\n.venv/\ngen/\n.env\n__pycache__/\n")
    write(proj / "app.py", "from lib.mod import Widget\n")
    write(proj / ".env", "TOKEN=hunter2\n")
    write(proj / "gen" / "out.py", "GENERATED = 1\n")
    write(proj / "gen" / "__pycache__" / "out.cpython-312.pyc", b"\0\0")
    write(proj / "node_modules" / "pkg" / "index.d.ts", "export interface Widget {}\n")
    write(proj / "node_modules" / "pkg" / ".env", "SECRET=1\n")
    write(proj / "node_modules" / "pkg" / "logo.png", b"\x89PNG\0\0")
    write(proj / ".venv" / "lib" / "python3.12" / "site-packages" / "lib" / "mod.py", "class Widget:\n    pass\n")
    write(proj / ".venv" / "lib" / "python3.12" / "site-packages" / "lib" / "server.key", "-----BEGIN-----\n")
    write(proj / "big.txt", "")
    commit(proj)

    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    write(other / "shared.py", "def util():\n    return 'MARKER-SHARED'\n")
    write(other / "id_rsa", "PRIVATE\n")
    commit(other)

    write(tmp_path / "notrepo" / "x.py", "x = 1\n")
    return proj


def by_name(roots):
    return {r.name: r for r in roots}


def arcnames(root):
    return {a for _, a in root.entries}


@pytest.mark.parametrize("path", [
    ".env", "a/.env.local", "config/prod.env", ".envrc", "x/id_rsa", "x/id_ed25519.pub", "k.pem", "tls/server.KEY",
    ".ssh/config", "home/.aws/credentials", "x/.git/config", "conf/secrets.yaml", "aws_credentials.json",
    "infra/terraform.tfstate", ".npmrc", ".netrc", "service-account-prod.json",
])
def test_denied(path):
    assert denied(path)


@pytest.mark.parametrize("path", ["src/app.py", "pkg/index.d.ts", "docs/environment.md", "lib/keyboard.py", "id.py"])
def test_allowed(path):
    assert not denied(path)


def test_extra_deny_globs():
    assert denied("data/dump.sql", ["*.sql"])
    assert not denied("data/dump.sql")


def test_collect_default_roots(layout):
    assert "sibling-other" not in by_name(collect(layout, ContextConfig()))   # siblings are opt-in
    roots = by_name(collect(layout, ContextConfig(siblings=True)))
    assert "history" in roots and roots["history"].kind == "history"

    assert arcnames(roots["ignored"]) == {"gen/out.py"}

    node = roots["deps-node-root"]
    assert "pkg/index.d.ts" in arcnames(node)
    assert not any(a.endswith(".env") or a.endswith(".png") for a in arcnames(node))

    py = roots["deps-python-root"]
    assert arcnames(py) == {"lib/mod.py"}

    sib = roots["sibling-other"]
    assert arcnames(sib) == {"shared.py"}
    assert not any(n.startswith("sibling-proj") or n == "sibling-notrepo" for n in roots)

    for r in roots.values():
        for src, arc in r.entries:
            assert src.is_absolute() and src.is_file() and not src.is_symlink()
            assert not arc.startswith("/") and ".." not in arc.split("/")


def test_collect_respects_config(layout, tmp_path):
    extra = tmp_path / "notrepo"
    cfg = ContextConfig(history=False, siblings=False, deps=False, roots=[str(extra)], deny=["*.d.ts"])
    roots = by_name(collect(layout, cfg))
    assert set(roots) == {"ignored", "extra-notrepo"}
    assert arcnames(roots["extra-notrepo"]) == {"x.py"}


def test_collect_from_a_linked_worktree_sees_siblings_of_main_checkout(layout, tmp_path):
    wt = tmp_path / "worktrees" / "proj-feature"
    git(layout, "worktree", "add", "-q", str(wt), "-b", "feature")
    roots = by_name(collect(wt, ContextConfig(deps=False, siblings=True)))
    assert "sibling-other" in roots
    assert not any(n in ("sibling-proj", "sibling-worktrees") for n in roots)


def test_skips_large_files_and_symlinks(layout, monkeypatch):
    monkeypatch.setattr(context, "MAX_FILE_BYTES", 50)
    write(layout / "gen" / "huge.py", "y" * 100)
    os.symlink(layout / "app.py", layout / "gen" / "link.py")
    roots = by_name(collect(layout, ContextConfig()))
    assert arcnames(roots["ignored"]) == {"gen/out.py"}


def test_digest_changes_when_files_change(layout):
    r1 = by_name(collect(layout, ContextConfig()))["ignored"].digest()
    assert by_name(collect(layout, ContextConfig()))["ignored"].digest() == r1
    write(layout / "gen" / "out.py", "GENERATED = 2  # longer\n")
    assert by_name(collect(layout, ContextConfig()))["ignored"].digest() != r1


def test_history_digest_follows_commits(layout):
    d1 = by_name(collect(layout, ContextConfig()))["history"].digest()
    write(layout / "new.py")
    commit(layout)
    assert by_name(collect(layout, ContextConfig()))["history"].digest() != d1


def untar(part: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(part), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


def test_pack_parts_roundtrip_and_split(layout):
    roots = by_name(collect(layout, ContextConfig()))
    [part] = list(pack_parts(roots["deps-node-root"]))
    assert untar(part)["pkg/index.d.ts"] == b"export interface Widget {}\n"

    write(layout / "gen" / "a.py", "a" * 600)
    write(layout / "gen" / "b.py", "b" * 600)
    ignored = by_name(collect(layout, ContextConfig()))["ignored"]
    parts = list(pack_parts(ignored, part_bytes=1000))
    assert len(parts) >= 2
    merged = {k: v for p in parts for k, v in untar(p).items()}
    assert set(merged) == {"gen/out.py", "gen/a.py", "gen/b.py"}


def test_pack_skips_files_with_nul_bytes(layout):
    write(layout / "gen" / "blob.txt", b"abc\0def")
    ignored = by_name(collect(layout, ContextConfig()))["ignored"]
    names = {k for p in pack_parts(ignored) for k in untar(p)}
    assert "gen/blob.txt" not in names


def test_history_pack_is_a_valid_bundle(layout, tmp_path):
    [part] = list(pack_parts(by_name(collect(layout, ContextConfig()))["history"]))
    files = untar(part)
    bundle = tmp_path / "repo.bundle"
    bundle.write_bytes(files["repo.bundle"])
    subprocess.run(["git", "bundle", "verify", str(bundle)], cwd=layout, check=True, capture_output=True)


def test_resolve_paths_symbols_and_query(layout, tmp_path):
    cfg = ContextConfig(siblings=True)
    roots = collect(layout, cfg)
    write(tmp_path / ".ssh" / "id_rsa", "PRIVATE\n")
    req = {
        "paths": ["node_modules/pkg/index.d.ts", str(tmp_path / "other" / "id_rsa"), "/etc/passwd",
                  str(tmp_path / ".ssh" / "id_rsa"), "does/not/exist.py", "gen"],
        "symbols": ["Widget"],
        "query": "MARKER-SHARED",
    }
    res = resolve(req, layout, roots, cfg)
    arcs = {a for _, a in res.entries}
    assert "deps-node-root/pkg/index.d.ts" in arcs
    assert "worktree/gen/out.py" in arcs                 # directory expanded
    assert "deps-python-root/lib/mod.py" in arcs         # symbol definition found in deps
    assert "sibling-other/shared.py" in arcs             # query match in sibling
    assert not any("id_rsa" in a or "passwd" in a for a in arcs)
    assert any("passwd" in d for d in res.denied)
    assert any("id_rsa" in d for d in res.denied)
    assert any("exist.py" in m for m in res.missing)


class FakeServer:
    def __init__(self):
        self.status = {"hot": True, "generation": 1, "roots": {}}
        self.puts: list[tuple[str, str, str]] = []
        self.requests: list[dict] = []
        self.results: dict[str, dict] = {}
        self.gone = False

    async def call(self, method, path, **kw):
        if self.gone:
            raise RuntimeError("crunch server 404: session not found")
        if method == "GET" and path.endswith("/context"):
            return self.status
        if method == "PUT":
            name = path.rsplit("/", 1)[1]
            params = kw.get("params") or {}
            self.puts.append((name, params.get("mode"), params.get("digest")))
            self.status["roots"][name] = {"digest": params.get("digest"), "files": 1}
            self.last_body = kw.get("content")
            return {"root": name, "files": 1, "generation": 1}
        if method == "GET" and path.endswith("/context/requests"):
            reqs, self.requests = self.requests, []
            return {"hot": self.status["hot"], "generation": 1, "requests": reqs}
        if method == "POST" and "/context/requests/" in path:
            self.results[path.rsplit("/", 1)[1]] = kw["json"]
            return {"ok": True}
        raise AssertionError((method, path))


def test_push_once_uploads_changed_roots_only(layout):
    srv = FakeServer()
    sync = ContextSync(srv.call, ContextConfig(siblings=False))
    assert asyncio.run(sync.push_once(layout, "s1")) is True
    names = {n for n, _, _ in srv.puts}
    assert {"history", "ignored", "deps-node-root", "deps-python-root"} <= names
    assert all(mode == "replace" for _, mode, _ in srv.puts)

    srv.puts.clear()
    asyncio.run(sync.push_once(layout, "s1"))
    assert srv.puts == []

    srv.status["roots"] = {}          # server went cold and came back: everything again
    srv.status["generation"] = 2
    asyncio.run(sync.push_once(layout, "s1"))
    assert {n for n, _, _ in srv.puts} == names


def test_push_once_stops_when_cold_or_gone(layout):
    srv = FakeServer()
    srv.status["hot"] = False
    sync = ContextSync(srv.call, ContextConfig())
    assert asyncio.run(sync.push_once(layout, "s1")) is False and srv.puts == []
    srv.gone = True
    assert asyncio.run(sync.push_once(layout, "s1")) is False


def test_serve_once_answers_requests(layout):
    srv = FakeServer()
    srv.requests = [{"id": "r1", "paths": ["../other/shared.py", "../other/id_rsa"], "symbols": [], "query": "",
                     "reason": ""}]
    sync = ContextSync(srv.call, ContextConfig(siblings=True))
    assert asyncio.run(sync.serve_once(layout, "s1")) is True
    assert ("requested", "merge") == srv.puts[0][:2]
    assert "sibling-other/shared.py" in untar(srv.last_body)
    res = srv.results["r1"]
    assert res["files"] == ["sibling-other/shared.py"]
    assert any("id_rsa" in d for d in res["denied"])

    srv.status["hot"] = False
    assert asyncio.run(sync.serve_once(layout, "s1")) is False


def test_disabled_config_starts_nothing(layout):
    srv = FakeServer()
    sync = ContextSync(srv.call, ContextConfig(enabled=False))

    async def go():
        sync.ensure(layout, "s1")
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert srv.puts == []


def test_load_context_config():
    cfg = context.load_context_config({"siblings": False, "roots": ["~/x"], "deny": ["*.sql"]})
    assert cfg.siblings is False and cfg.roots == ["~/x"] and cfg.deny == ["*.sql"] and cfg.history is True
    assert context.load_context_config({}) == ContextConfig()
