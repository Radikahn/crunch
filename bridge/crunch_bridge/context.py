"""Collect reference context from the engineer's machine and keep the sandbox's /context fresh while the session is hot.

Push: a background task uploads allowlisted roots (git history, ignored worktree files, installed deps, sibling repos,
configured extra roots) whenever their digest differs from what the gateway holds. The gateway wipes /context when the
session goes cold; a new generation (or an empty root map) makes us push everything again.

Pull: the same task long-polls the gateway for the local model's `request_context` calls and answers them from the
allowlisted roots only. The denylist applies to everything that leaves this machine.
"""

import asyncio
import fnmatch
import glob as globlib
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 2 * 1024 * 1024
REQUEST_MAX_FILE_BYTES = 10 * 1024 * 1024
PART_BYTES = 256 * 1024 * 1024
MAX_DIR_FILES = 5000
MAX_SEARCH_FILES = 200
MAX_DEPTH = 4

DENY_DIRS = {".ssh", ".aws", ".gnupg", ".kube", ".docker", ".azure", ".gcloud", "gcloud", ".password-store",
             ".terraform", ".git"}
DENY_GLOBS = [".env", ".env.*", "*.env", ".envrc", ".netrc", ".npmrc", ".pypirc", ".pgpass", ".git-credentials",
              "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx", "*.gpg", "id_rsa*", "id_dsa*",
              "id_ecdsa*", "id_ed25519*", "*credentials*", "*secret*", "*.tfstate*", "*.tfvars",
              "service-account*.json"]
SKIP_DIRS = {"__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".cache", ".next", ".turbo",
             ".parcel-cache"}
DEP_DIRS = {"node_modules", ".venv", "venv", "site-packages"}
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tiff", ".psd", ".mp3", ".mp4", ".mov", ".avi",
    ".wav", ".flac", ".ogg", ".webm", ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar", ".jar", ".war",
    ".whl", ".egg", ".so", ".dylib", ".dll", ".exe", ".o", ".a", ".lib", ".obj", ".class", ".pyc", ".pyo", ".pyd",
    ".node", ".wasm", ".bin", ".dat", ".db", ".sqlite", ".sqlite3", ".pdf", ".woff", ".woff2", ".ttf", ".otf",
    ".eot", ".dmg", ".iso", ".npy", ".npz", ".pt", ".pth", ".onnx", ".safetensors", ".parquet", ".pkl",
}
DEF_KEYWORDS = "def|class|function|func|fn|type|interface|struct|enum|trait|const|let|var"


def log(msg: str) -> None:
    print(f"crunch context: {msg}", file=sys.stderr, flush=True)


@dataclass
class ContextConfig:
    enabled: bool = True
    history: bool = True
    ignored: bool = True
    deps: bool = True
    siblings: bool = False      # every git repo next to the main checkout; opt-in (can be many unrelated repos)
    roots: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)


def load_context_config(data: dict) -> ContextConfig:
    known = {f.name for f in fields(ContextConfig)}
    return ContextConfig(**{k: v for k, v in (data or {}).items() if k in known})


def denied(rel: str, extra: list[str] | tuple[str, ...] = ()) -> bool:
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if not parts or any(p in DENY_DIRS for p in parts):
        return True
    base = parts[-1].lower()
    if any(fnmatch.fnmatch(base, g) for g in DENY_GLOBS):
        return True
    joined = "/".join(parts)
    return any(fnmatch.fnmatch(base, g) or fnmatch.fnmatch(joined, g) for g in extra)


@dataclass
class Root:
    name: str
    kind: str                                   # "files" | "history"
    entries: list[tuple[Path, str]] = field(default_factory=list)
    bases: list[Path] = field(default_factory=list)
    repo: Path | None = None

    def digest(self) -> str:
        h = hashlib.sha256()
        if self.kind == "history":
            for args in (("rev-parse", "HEAD"), ("show-ref",)):
                h.update(_git(self.repo, *args).stdout)
            return h.hexdigest()
        for src, arc in sorted(self.entries, key=lambda e: e[1]):
            try:
                st = src.stat()
            except OSError:
                continue
            h.update(f"{arc}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
        return h.hexdigest()


@dataclass
class Resolved:
    entries: list[tuple[Path, str]] = field(default_factory=list)
    denied: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


# ---- helpers -------------------------------------------------------------------

def _git(root: Path | None, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True)


def _git_files(root: Path, *args: str) -> list[str]:
    r = _git(root, "ls-files", *args, "-z")
    if r.returncode != 0:
        return []
    return sorted({p for p in r.stdout.decode("utf-8", errors="replace").split("\0") if p})


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.lower()).strip("-.") or "root"


def _walk(base: Path, limit: int | None = None) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in DENY_DIRS)
        rel_dir = os.path.relpath(dirpath, base)
        for f in sorted(filenames):
            out.append(f if rel_dir == "." else f"{rel_dir}/{f}".replace(os.sep, "/"))
            if limit and len(out) >= limit:
                return out
    return out


def _keep(path: Path, rel: str, arc: str, cfg: ContextConfig, max_bytes: int | None = None) -> bool:
    if denied(rel, cfg.deny) or denied(arc, cfg.deny):
        return False
    if any(p in SKIP_DIRS for p in rel.split("/")):
        return False
    if path.suffix.lower() in BINARY_EXTS:
        return False
    try:
        if path.is_symlink() or not path.is_file():
            return False
        return path.stat().st_size <= (MAX_FILE_BYTES if max_bytes is None else max_bytes)
    except OSError:
        return False


def _entries(base: Path, rels: list[str], cfg: ContextConfig, prefix: str = "") -> list[tuple[Path, str]]:
    out = []
    for rel in rels:
        arc = f"{prefix}{rel}"
        path = base / rel
        if _keep(path, rel, arc, cfg):
            out.append((path, arc))
    return out


def _find_dep_dirs(worktree: Path) -> tuple[list[Path], list[Path]]:
    """(venv dirs, node_modules dirs) under the worktree, depth <= MAX_DEPTH, not nested in node_modules/.git."""
    venvs, nodes = [], []
    for dirpath, dirnames, _ in os.walk(worktree, followlinks=False):
        here = Path(dirpath)
        depth = len(here.relative_to(worktree).parts)
        keep = []
        for d in sorted(dirnames):
            if d == "node_modules":
                nodes.append(here / d)
            elif d in (".venv", "venv"):
                venvs.append(here / d)
            elif d not in SKIP_DIRS and d not in DENY_DIRS and depth < MAX_DEPTH:
                keep.append(d)
        dirnames[:] = keep
    return venvs, nodes


def _rel_slug(worktree: Path, parent: Path) -> str:
    rel = parent.relative_to(worktree).as_posix()
    return "root" if rel in ("", ".") else slug(rel.replace("/", "-"))


def _main_checkout(worktree: Path) -> Path:
    r = _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if r.returncode != 0:
        return worktree
    common = Path(r.stdout.decode().strip())
    return common.parent if common.name == ".git" else worktree


def _go_modules(worktree: Path) -> list[tuple[str, Path]]:
    if not (worktree / "go.mod").is_file() or not shutil.which("go"):
        return []
    r = subprocess.run(["go", "list", "-m", "-f", "{{.Path}} {{.Dir}}", "all"], cwd=worktree, capture_output=True)
    mods = []
    for line in r.stdout.decode().splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2 and parts[1] and Path(parts[1]).is_dir() and Path(parts[1]) != worktree:
            mods.append((parts[0], Path(parts[1])))
    return mods


# ---- collection ----------------------------------------------------------------

def collect(worktree: Path, cfg: ContextConfig) -> list[Root]:
    worktree = worktree.resolve()
    roots: list[Root] = []
    names: set[str] = set()

    def add(root: Root) -> None:
        if root.kind != "history" and not root.entries:
            return
        base = root.name = root.name[:80]
        n = 2
        while root.name in names:
            root.name = f"{base[:76]}-{n}"
            n += 1
        names.add(root.name)
        roots.append(root)

    if cfg.history:
        add(Root("history", "history", repo=worktree))

    if cfg.ignored:
        rels = [r for r in _git_files(worktree, "-o", "-i", "--exclude-standard")
                if not any(p in DEP_DIRS or p in SKIP_DIRS for p in r.split("/"))]
        add(Root("ignored", "files", _entries(worktree, rels, cfg), [worktree]))

    if cfg.deps:
        venvs, nodes = _find_dep_dirs(worktree)
        for venv in venvs:
            pattern = "Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages"   # Windows venv layout
            for sp in sorted(venv.glob(pattern)):
                add(Root(f"deps-python-{_rel_slug(worktree, venv.parent)}", "files",
                         _entries(sp, _walk(sp), cfg), [sp]))
        for nm in nodes:
            add(Root(f"deps-node-{_rel_slug(worktree, nm.parent)}", "files", _entries(nm, _walk(nm), cfg), [nm]))
        mods = _go_modules(worktree)
        if mods:
            entries = [e for path, d in mods for e in _entries(d, _walk(d), cfg, prefix=f"{path}/")]
            add(Root("deps-go", "files", entries, [d for _, d in mods]))

    if cfg.siblings:
        main = _main_checkout(worktree)
        parent = main.parent
        try:
            children = sorted(p for p in parent.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            children = []
        for child in children:
            c = child.resolve()
            if c in (main.resolve(), worktree) or not (child / ".git").exists() or child.name in DENY_DIRS:
                continue
            rels = _git_files(child, "-co", "--exclude-standard")
            add(Root(f"sibling-{slug(child.name)}", "files", _entries(child, rels, cfg), [c]))

    for raw in cfg.roots:
        base = Path(raw).expanduser().resolve()
        if not base.is_dir():
            continue
        rels = _git_files(base, "-co", "--exclude-standard") if (base / ".git").exists() else _walk(base)
        add(Root(f"extra-{slug(base.name)}", "files", _entries(base, rels, cfg), [base]))

    return roots


# ---- packing -------------------------------------------------------------------

def _read_text_file(path: Path, max_bytes: int) -> bytes | None:
    try:
        if path.stat().st_size > max_bytes:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return None if b"\0" in data[:8192] else data


def _tar_add(tar: tarfile.TarFile, arc: str, data: bytes) -> None:
    info = tarfile.TarInfo(arc)
    info.size = len(data)
    info.mode = 0o644
    info.mtime = int(time.time())
    tar.addfile(info, io.BytesIO(data))


def pack_parts(root: Root, part_bytes: int = PART_BYTES, max_file_bytes: int | None = None) -> Iterator[bytes]:
    """tar.gz parts of at most `part_bytes` uncompressed. Always yields at least one part (maybe empty)."""
    if root.kind == "history":
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "repo.bundle"
            r = _git(root.repo, "bundle", "create", str(bundle), "--all")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                if r.returncode == 0 and bundle.is_file():
                    _tar_add(tar, "repo.bundle", bundle.read_bytes())
            yield buf.getvalue()
        return

    limit = max_file_bytes or max(MAX_FILE_BYTES, REQUEST_MAX_FILE_BYTES if root.name == "requested" else 0)
    buf = io.BytesIO()
    tar = tarfile.open(fileobj=buf, mode="w:gz")
    size = count = yielded = 0
    for src, arc in sorted(root.entries, key=lambda e: e[1]):
        data = _read_text_file(src, limit)
        if data is None:
            continue
        if count and size + len(data) > part_bytes:
            tar.close()
            yield buf.getvalue()
            yielded += 1
            buf = io.BytesIO()
            tar = tarfile.open(fileobj=buf, mode="w:gz")
            size = count = 0
        _tar_add(tar, arc, data)
        size += len(data)
        count += 1
    tar.close()
    if count or not yielded:
        yield buf.getvalue()


# ---- request resolution --------------------------------------------------------

def _bases(worktree: Path, roots: list[Root]) -> list[tuple[Path, str]]:
    out = [(worktree.resolve(), "worktree")]
    for r in roots:
        out += [(b.resolve(), r.name) for b in r.bases]
    return sorted(out, key=lambda b: len(b[0].parts), reverse=True)   # most specific first


def _locate(path: Path, bases: list[tuple[Path, str]]) -> tuple[Path, str] | None:
    for base, name in bases:
        if path == base or path.is_relative_to(base):
            return base, name
    return None


def _rg(pattern: str, fixed: bool, dirs: list[Path]) -> list[Path] | None:
    rg = shutil.which("rg")
    if not rg or not dirs:
        return None
    cmd = [rg, "-l", "--no-ignore", "--hidden", "-g", "!.git", "--max-filesize", str(REQUEST_MAX_FILE_BYTES)]
    cmd += ["-F"] if fixed else []
    cmd += ["-e", pattern, "--", *map(str, dirs)]
    r = subprocess.run(cmd, capture_output=True, timeout=120)
    return [Path(p) for p in r.stdout.decode("utf-8", errors="replace").splitlines() if p][:MAX_SEARCH_FILES * 5]


def _scan(pattern: str, fixed: bool, worktree: Path, roots: list[Root]) -> list[Path]:
    """Python fallback when ripgrep is missing: scan collected files plus the worktree's own files."""
    rx = re.compile(re.escape(pattern) if fixed else pattern)
    candidates = [src for r in roots for src, _ in r.entries]
    candidates += [worktree / p for p in _git_files(worktree, "-co", "--exclude-standard")]
    hits = []
    for src in candidates:
        data = _read_text_file(src, REQUEST_MAX_FILE_BYTES)
        if data is not None and rx.search(data.decode("utf-8", errors="replace")):
            hits.append(src)
            if len(hits) >= MAX_SEARCH_FILES * 5:
                break
    return hits


def resolve(req: dict, worktree: Path, roots: list[Root], cfg: ContextConfig) -> Resolved:
    worktree = worktree.resolve()
    bases = _bases(worktree, roots)
    res = Resolved()
    seen: set[str] = set()

    def take(path: Path, label: str) -> bool:
        loc = _locate(path, bases)
        if loc is None:
            res.denied.append(f"{label}: outside allowed roots")
            return False
        base, name = loc
        rel = path.relative_to(base).as_posix()
        arc = f"{name}/{rel}"
        if not _keep(path, rel, arc, cfg, REQUEST_MAX_FILE_BYTES) or _read_text_file(path, REQUEST_MAX_FILE_BYTES) is None:
            if denied(rel, cfg.deny):
                res.denied.append(f"{label}: denied")
            return False
        if arc not in seen:
            seen.add(arc)
            res.entries.append((path, arc))
        return True

    for raw in req.get("paths") or []:
        p = Path(os.path.expanduser(str(raw)))
        p = p if p.is_absolute() else worktree / p
        matches = [Path(m) for m in globlib.glob(str(p), recursive=True)] if any(c in str(raw) for c in "*?[") else [p]
        matches = [m.resolve() for m in matches if m.exists()]
        if not matches:
            res.missing.append(str(raw))
            continue
        for m in matches:
            if _locate(m, bases) is None:
                res.denied.append(f"{raw}: outside allowed roots")
                continue
            if m.is_dir():
                base, _ = _locate(m, bases)
                if denied(m.relative_to(base).as_posix() + "/x", cfg.deny) and m != base:
                    res.denied.append(f"{raw}: denied")
                    continue
                for rel in _walk(m, MAX_DIR_FILES):
                    take(m / rel, f"{raw}/{rel}")
            else:
                if denied(m.relative_to(_locate(m, bases)[0]).as_posix(), cfg.deny):
                    res.denied.append(f"{raw}: denied")
                    continue
                take(m, str(raw))

    searches = [(rf"\b({DEF_KEYWORDS})\s+{re.escape(s)}\b", False) for s in req.get("symbols") or [] if s]
    if req.get("query"):
        searches.append((str(req["query"]), True))
    dirs = [b for b, _ in bases]
    for pattern, fixed in searches:
        hits = _rg(pattern, fixed, dirs)
        if hits is None:
            hits = _scan(pattern, fixed, worktree, roots)
        added = 0
        for h in dict.fromkeys(p.resolve() for p in hits):
            if added >= MAX_SEARCH_FILES:
                break
            if take(h, str(h)):
                added += 1
        if not added:
            res.missing.append(f"no matches for {pattern!r}")
    res.denied = list(dict.fromkeys(res.denied))
    return res


# ---- background sync -----------------------------------------------------------

Call = Callable[..., Awaitable[Any]]


def _status_code(e: Exception) -> int | None:
    m = re.match(r"crunch server (\d{3})", str(e))
    return int(m.group(1)) if m else None


class ContextSync:
    def __init__(self, call: Call, cfg: ContextConfig, poll_wait: int = 25, rescan_seconds: int = 120,
                 push_pause: float = 30):
        self.call = call
        self.cfg = cfg
        self.poll_wait = poll_wait
        self.rescan_seconds = rescan_seconds
        self.push_pause = push_pause
        self._tasks: dict[str, asyncio.Task] = {}
        self._scans: dict[str, tuple[float, int, list[Root], dict[str, str]]] = {}

    def ensure(self, worktree: Path, session_id: str) -> None:
        if not self.cfg.enabled:
            return
        task = self._tasks.get(session_id)
        if task and not task.done():
            return
        self._tasks[session_id] = asyncio.get_running_loop().create_task(self._run(Path(worktree), session_id))

    async def _run(self, worktree: Path, sid: str) -> None:
        await asyncio.gather(self._loop(self.push_once, worktree, sid, self.push_pause),
                             self._loop(self.serve_once, worktree, sid, 1))
        self._scans.pop(sid, None)

    async def _loop(self, fn: Callable[[Path, str], Awaitable[bool]], worktree: Path, sid: str, pause: float) -> None:
        while True:
            try:
                if not await fn(worktree, sid):
                    return
            except Exception as e:  # noqa: BLE001 - keep syncing through transient errors
                log(f"{fn.__name__} failed for session {sid[:8]}: {e}")
                await asyncio.sleep(30)
                continue
            await asyncio.sleep(pause)

    async def _status(self, sid: str) -> dict | None:
        try:
            return await self.call("GET", f"/v1/sessions/{sid}/context")
        except RuntimeError as e:
            if _status_code(e) == 404:
                return None
            raise

    async def _roots(self, worktree: Path, sid: str, generation: int) -> tuple[list[Root], dict[str, str]]:
        cached = self._scans.get(sid)
        if cached and cached[1] == generation and time.monotonic() - cached[0] < self.rescan_seconds:
            return cached[2], cached[3]

        def scan() -> tuple[list[Root], dict[str, str]]:
            roots = collect(worktree, self.cfg)
            return roots, {r.name: r.digest() for r in roots}

        roots, digests = await asyncio.to_thread(scan)
        self._scans[sid] = (time.monotonic(), generation, roots, digests)
        return roots, digests

    async def _upload(self, sid: str, root: Root, digest: str, first_mode: str) -> None:
        parts = pack_parts(root)
        mode = first_mode
        while (part := await asyncio.to_thread(next, parts, None)) is not None:
            await self.call("PUT", f"/v1/sessions/{sid}/context/{root.name}",
                            params={"digest": digest, "mode": mode}, content=part,
                            headers={"Content-Type": "application/gzip"})
            mode = "merge"

    async def push_once(self, worktree: Path, sid: str) -> bool:
        st = await self._status(sid)
        if st is None or not st.get("hot"):
            return False
        roots, digests = await self._roots(worktree, sid, st.get("generation", 0))
        server = st.get("roots") or {}
        for root in roots:
            digest = digests[root.name]
            if (server.get(root.name) or {}).get("digest") == digest:
                continue
            try:
                await self._upload(sid, root, digest, "replace")
            except RuntimeError as e:
                if _status_code(e) in (404, 409):      # gone, or went cold mid-push
                    return False
                raise
        return True

    async def serve_once(self, worktree: Path, sid: str) -> bool:
        try:
            res = await self.call("GET", f"/v1/sessions/{sid}/context/requests", params={"wait": self.poll_wait})
        except RuntimeError as e:
            if _status_code(e) == 404:
                return False
            raise
        if not res.get("hot"):
            return False
        for req in res.get("requests") or []:
            roots, _ = await self._roots(worktree, sid, res.get("generation", 0))
            resolved = await asyncio.to_thread(resolve, req, worktree, roots, self.cfg)
            note = ""
            if resolved.entries:
                try:
                    await self._upload(sid, Root("requested", "files", resolved.entries), f"req-{req['id']}", "merge")
                except RuntimeError as e:
                    if _status_code(e) in (404, 409):
                        return False
                    raise
            else:
                note = "nothing found in the allowed roots"
            await self.call("POST", f"/v1/sessions/{sid}/context/requests/{req['id']}", json={
                "files": [arc for _, arc in resolved.entries],
                "denied": resolved.denied,
                "missing": resolved.missing,
                "note": note,
            })
        return True
