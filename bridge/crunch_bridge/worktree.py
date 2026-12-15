"""Packing a git worktree for upload and applying the sandbox's patch back onto it."""

import io
import os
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
