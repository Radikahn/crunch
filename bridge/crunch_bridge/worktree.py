"""Packing a git worktree for upload and applying the sandbox's patch back onto it."""

import io
import os
import re
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

MAX_FILE_BYTES = 10 * 1024 * 1024


def _git(root: Path, *args: str, input: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, input=input, capture_output=True)


def toplevel(path: str) -> Path:
    p = Path(path).expanduser().resolve()
    r = _git(p, "rev-parse", "--show-toplevel")
    if r.returncode != 0:
        raise ValueError(f"{p} is not inside a git worktree")
    return Path(r.stdout.decode().strip())


@dataclass
class Packed:
    archive: bytes
    files: int
    skipped: list[str] = field(default_factory=list)


def _index_modes(root: Path) -> dict[str, int]:
    """Mode git records for each tracked file (100644, 100755, 120000 for symlinks)."""
    r = _git(root, "ls-files", "-s", "-z")
    modes = {}
    for entry in r.stdout.decode().split("\0"):
        if entry:
            meta, rel = entry.split("\t", 1)
            modes[rel] = int(meta.split()[0], 8)
    return modes


def _crlf_to_normalize(root: Path) -> set[str]:
    """Text files git checks out with CRLF (e.g. core.autocrlf on Windows) and stores as LF.

    These are uploaded as LF so the sandbox and the model see the repo's real line endings;
    `git apply` renormalizes when applying the patch back and writes CRLF again.
    """
    r = _git(root, "ls-files", "-co", "--exclude-standard", "--eol", "-z")
    autocrlf = _git(root, "config", "--get", "core.autocrlf").stdout.decode().strip().lower()
    converting = autocrlf in ("true", "input")
    out = set()
    for entry in r.stdout.decode().split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, rel = entry.split("\t", 1)
        info = dict(f.split("/", 1) for f in meta.split() if "/" in f)  # i/, w/, attr/
        attrs = meta.split("attr/", 1)[1].split() if "attr/" in meta else []
        if info.get("w") != "crlf" or info.get("i") == "crlf" or "-text" in attrs:
            continue
        text_attr = any(a == "text" or a.startswith(("text=", "eol=")) for a in attrs)
        if info.get("i") == "lf" or converting or text_attr:
            out.add(rel)
    return out


def pack(root: Path) -> Packed:
    """tar.gz of every non-ignored file (tracked or untracked), the same set the sandbox will diff.

    Portable across OSes: file modes come from git's index for tracked files (Windows has no
    executable bit), symlinks are skipped even when checked out as plain files, and CRLF
    checkouts of LF files are uploaded as LF.
    """
    r = _git(root, "ls-files", "-co", "--exclude-standard", "-z")
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode())
    files = sorted({p for p in r.stdout.decode().split("\0") if p})
    modes = _index_modes(root)
    normalize = _crlf_to_normalize(root)
    buf = io.BytesIO()
    count, skipped = 0, []
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in files:
            path = root / rel
            if path.is_symlink() or modes.get(rel) == 0o120000:
                skipped.append(f"{rel} (symlink)")
                continue
            if not path.is_file():
                continue
            if path.stat().st_size > MAX_FILE_BYTES:
                skipped.append(f"{rel} (>10MB)")
                continue
            data = path.read_bytes()
            if rel in normalize:
                data = data.replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mtime = int(path.stat().st_mtime)
            if rel in modes:
                info.mode = modes[rel] & 0o777
            elif os.name == "nt":
                info.mode = 0o644
            else:
                info.mode = path.stat().st_mode & 0o777
            tar.addfile(info, io.BytesIO(data))
            count += 1
    return Packed(buf.getvalue(), count, skipped)


@dataclass
class Applied:
    ok: bool
    stat: str
    detail: str = ""


def apply_patch(root: Path, patch: str, save_to: Path) -> Applied:
    if not patch.strip():
        return Applied(True, "no changes")
    save_to.parent.mkdir(parents=True, exist_ok=True)
    data = patch.encode()
    save_to.write_bytes(data)  # bytes: no newline translation or locale encoding on Windows
    stat = _git(root, "apply", "--stat", "--binary", "-", input=data).stdout.decode().strip()
    r = _git(root, "apply", "--binary", "--whitespace=nowarn", "-", input=data)
    if r.returncode == 0:
        return Applied(True, stat)
    # Apply what we can; conflicting hunks land in *.rej files next to their targets.
    rej = _git(root, "apply", "--binary", "--reject", "--whitespace=nowarn", "-", input=data)
    return Applied(
        False,
        stat,
        f"patch did not apply cleanly (did the worktree change during the job?). "
        f"Partial apply with .rej files: {'ok' if rej.returncode == 0 else 'some hunks rejected'}. "
        f"Full patch saved at {save_to}.\n{r.stderr.decode()[-2000:]}",
    )


# ---- task worktrees (created and cleaned up by the bridge, so Claude doesn't spend turns on git housekeeping) ----

SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def head(root: Path) -> str:
    r = _git(root, "rev-parse", "HEAD")
    return r.stdout.decode().strip() if r.returncode == 0 else ""


def create_task_worktree(project: Path, slug: str, base: str = "HEAD") -> Path:
    """`git worktree add .crunch/<slug> -b crunch/<slug> <base>` inside the project, with .crunch/ kept out of git.
    Reuses the worktree if it already exists (e.g. a second job for the same task)."""
    if not SLUG.match(slug):
        raise ValueError(f"invalid slug {slug!r}: use letters, digits, '.', '_' or '-'")
    dest = project / ".crunch" / slug
    exclude = Path(_git(project, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
                   .stdout.decode().strip())
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if ".crunch/" not in lines:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("\n".join(lines + [".crunch/"]) + "\n", encoding="utf-8")
    if dest.exists():
        return toplevel(str(dest))
    r = _git(project, "worktree", "add", str(dest), "-b", f"crunch/{slug}", base)
    if r.returncode != 0:  # the branch may exist from an earlier run: check it out instead
        r = _git(project, "worktree", "add", str(dest), f"crunch/{slug}")
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {r.stderr.decode().strip()}")
    return toplevel(str(dest))


@dataclass
class DiffStats:
    files: int
    added: int
    deleted: int


def diff_stats(root: Path, base: str) -> DiffStats | None:
    """The change in the worktree since `base`: commits, uncommitted edits and new untracked files."""
    if not base:
        return None
    r = _git(root, "diff", "--numstat", base)
    if r.returncode != 0:
        return None
    files, added, deleted = 0, 0, 0
    for line in r.stdout.decode(errors="replace").splitlines():
        a, d, _ = (line.split("\t", 2) + ["", ""])[:3]
        files += 1
        added += int(a) if a.isdigit() else 0
        deleted += int(d) if d.isdigit() else 0
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout.decode().split("\0")
    for rel in filter(None, untracked):
        try:
            data = (root / rel).read_bytes()
        except OSError:
            continue
        files += 1
        if b"\0" not in data[:8000]:
            added += data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
    return DiffStats(files, added, deleted)


def commit_all(root: Path, message: str) -> str | None:
    """Commit everything in the worktree. Returns the short sha, or None if there was nothing to commit."""
    _git(root, "add", "-A")
    if _git(root, "diff", "--cached", "--quiet").returncode == 0:
        return None
    r = _git(root, "commit", "-q", "-m", message)
    if r.returncode != 0:
        raise RuntimeError(f"git commit failed: {r.stderr.decode().strip() or r.stdout.decode().strip()}")
    return _git(root, "rev-parse", "--short", "HEAD").stdout.decode().strip()


def is_clean(root: Path) -> bool:
    return not _git(root, "status", "--porcelain").stdout.strip()


def remove_task_worktree(root: Path) -> bool:
    """Remove a bridge-created worktree under .crunch/ once it is clean (its branch stays). False if kept."""
    if root.parent.name != ".crunch" or not is_clean(root):
        return False
    main = root.parent.parent
    return _git(main, "worktree", "remove", str(root)).returncode == 0
