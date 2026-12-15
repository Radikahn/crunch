"""crunch-index runs inside the sandbox; here it runs against temp dirs via CRUNCH_CONTEXT_DIR / CRUNCH_WORKSPACE_DIR.

cd server/sandbox && uv run --no-project --with pytest --with 'tree-sitter-language-pack==0.13.0' pytest -q tests
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "crunch-index"


@pytest.fixture
def dirs(tmp_path):
    ctx, ws = tmp_path / "context", tmp_path / "workspace"
    (ctx / "deps-python-root" / "lib").mkdir(parents=True)
    (ctx / "deps-python-root" / "lib" / "mod.py").write_text(
        "class Widget:\n    def render(self):\n        return helper()\n\n\ndef helper():\n    return 1\n")
    (ctx / "deps-node-root" / "pkg").mkdir(parents=True)
    (ctx / "deps-node-root" / "pkg" / "index.ts").write_text(
        "export interface Widget { size: number }\nexport function makeWidget(): Widget { return { size: 1 } }\n")
    (ctx / "deps-node-root" / "pkg" / "blob.bin").write_bytes(b"\0\0\0Widget")
    ws.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    (ws / "app.py").write_text("from lib.mod import Widget\n\nw = Widget()\nw.render()\n")
    (ws / "main.go").write_text("package main\n\ntype Server struct{}\n\nfunc (s *Server) Start() {}\n")
    return ctx, ws


def run(dirs, *args):
    ctx, ws = dirs
    env = {**os.environ, "CRUNCH_CONTEXT_DIR": str(ctx), "CRUNCH_WORKSPACE_DIR": str(ws)}
    r = subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return [line for line in r.stdout.splitlines() if line.strip()]


def build_all(dirs):
    for root in ("deps-python-root", "deps-node-root"):
        run(dirs, "build", "--root", root)


def test_build_creates_per_root_db(dirs):
    build_all(dirs)
    ctx, _ = dirs
    assert (ctx / ".index" / "deps-python-root.sqlite").is_file()
    assert (ctx / ".index" / "deps-node-root.sqlite").is_file()


def test_definitions_across_context_and_workspace(dirs):
    build_all(dirs)
    ctx, ws = dirs
    hits = run(dirs, "def", "Widget")
    paths = [h.split(":", 1)[0] for h in hits]
    assert str(ctx / "deps-python-root" / "lib" / "mod.py") in paths
    assert str(ctx / "deps-node-root" / "pkg" / "index.ts") in paths
    assert not any("blob.bin" in p for p in paths)
    py = next(h for h in hits if h.startswith(str(ctx / "deps-python-root")))
    assert py.split(" ")[0].endswith("mod.py:1:7")    # 1-based line and column of the name
    assert "class" in py

    go = run(dirs, "def", "Start")
    assert any(h.startswith(f"{ws / 'main.go'}:5:") for h in go)
    assert run(dirs, "def", "NoSuchSymbol") == []


def test_references_put_workspace_first(dirs):
    build_all(dirs)
    _, ws = dirs
    refs = run(dirs, "refs", "Widget")
    assert refs and refs[0].startswith(str(ws / "app.py"))
    assert all(h.split(" ")[1] == "ref" and h.split(" ")[2] == "Widget" for h in refs)
    # the definition's own name is not a reference
    assert not any(h.startswith(str(dirs[0] / "deps-python-root" / "lib" / "mod.py") + ":1:") for h in refs)
    assert any(h.startswith(str(dirs[0] / "deps-python-root" / "lib" / "mod.py") + ":3:") for h in run(dirs, "refs", "helper"))


def test_limit(dirs):
    build_all(dirs)
    assert len(run(dirs, "refs", "Widget", "--limit", "1")) == 1


def test_workspace_index_is_incremental(dirs):
    _, ws = dirs
    assert run(dirs, "def", "later") == []
    time.sleep(0.01)
    (ws / "extra.py").write_text("def later():\n    pass\n")
    assert any(h.startswith(str(ws / "extra.py") + ":1:") for h in run(dirs, "def", "later"))
    (ws / "extra.py").unlink()
    assert run(dirs, "def", "later") == []


def test_rebuild_replaces_root(dirs):
    build_all(dirs)
    ctx, _ = dirs
    (ctx / "deps-python-root" / "lib" / "mod.py").write_text("def replaced():\n    pass\n")
    run(dirs, "build", "--root", "deps-python-root")
    assert run(dirs, "def", "helper") == []
    assert run(dirs, "def", "replaced")
