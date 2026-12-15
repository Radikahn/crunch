"""One Docker container per (user, session). Nothing is shared between users except the image.

- /workspace lives in the container's own filesystem and disappears with the session.
- /opt/runtimes is a per-user volume (crunch-rt-<user>) so installed runtimes survive sessions.
- /context (also in the container's own filesystem, never in the runtime volume) holds reference material the
  engineer's bridge collects while the session is hot; it is wiped when the session goes cold.
- Containers sit on a bridge network with inter-container traffic disabled.
"""

import asyncio
import io
import posixpath
import shlex
import tarfile
from dataclasses import dataclass

import docker
from docker.errors import NotFound

from .config import Settings

LABEL = "crunch.managed"
INSTANCE_LABEL = "crunch.instance"
WORKSPACE = "/workspace"
CONTEXT_DIR = "/context"


@dataclass
class ExecResult:
    exit_code: int
    output: str


class SandboxError(Exception):
    pass


def safe_relpath(path: str) -> str:
    """Normalize a workspace-relative path and reject anything that escapes /workspace."""
    p = posixpath.normpath(path.strip().lstrip("/") if not path.startswith(WORKSPACE) else posixpath.relpath(path, WORKSPACE))
    if p in ("", ".") or p.startswith("..") or p.split("/")[0] == ".git":
        raise SandboxError(f"invalid path: {path!r}")
    return p


def safe_context_relpath(path: str) -> str:
    """Normalize a /context-relative path; reject escapes, other absolute paths and the index dir."""
    p = path.strip()
    if p.startswith("/"):
        if p != CONTEXT_DIR and not p.startswith(CONTEXT_DIR + "/"):
            raise SandboxError(f"invalid context path: {path!r}")
        p = posixpath.relpath(p, CONTEXT_DIR)
    p = posixpath.normpath(p) if p else ""
    if p in ("", ".") or p.startswith("..") or p.split("/")[0] == ".index":
        raise SandboxError(f"invalid context path: {path!r}")
    return p


def _check_context_archive(archive: bytes) -> int:
    """Only regular files and dirs with safe relative names. Returns the number of files."""
    files = 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        for m in tar.getmembers():
            if not (m.isfile() or m.isdir()):
                raise SandboxError(f"unsupported entry in context upload: {m.name}")
            if m.isdir() and posixpath.normpath(m.name) == ".":
                continue
            if m.name.startswith("/"):
                raise SandboxError(f"invalid path in context upload: {m.name}")
            safe_context_relpath(m.name)
            files += m.isfile()
    return files


class DockerSandboxes:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = docker.from_env()

    # ---- lifecycle -------------------------------------------------------

    def _ensure_network(self) -> None:
        if not self.client.networks.list(names=[self.settings.sandbox_network]):
            self.client.networks.create(
                self.settings.sandbox_network,
                driver="bridge",
                options={"com.docker.network.bridge.enable_icc": "false"},
                labels={LABEL: "true"},
            )

    def _prefix(self) -> str:
        return f"crunch-{self.settings.instance}-" if self.settings.instance else "crunch-"

    def remove_orphans(self) -> int:
        """Sessions are in-memory; after a gateway restart any leftover containers of this instance are orphans.
        Containers of other gateway instances on the same host are left alone."""
        removed = 0
        for c in self.client.containers.list(all=True, filters={"label": f"{LABEL}=true"}):
            if (c.labels or {}).get(INSTANCE_LABEL, "") != self.settings.instance:
                continue
            c.remove(force=True)
            removed += 1
        return removed

    def _create(self, user: str, session_id: str) -> str:
        self._ensure_network()
        container = self.client.containers.run(
            self.settings.sandbox_image,
            detach=True,
            name=f"{self._prefix()}{user}-{session_id[:12]}",
            hostname="sandbox",
            labels={LABEL: "true", INSTANCE_LABEL: self.settings.instance, "crunch.user": user,
                    "crunch.session": session_id},
            volumes={f"{self._prefix()}rt-{user}": {"bind": "/opt/runtimes", "mode": "rw"}},
            network=self.settings.sandbox_network,
            mem_limit=self.settings.sandbox_memory,
            nano_cpus=int(self.settings.sandbox_cpus * 1e9),
            pids_limit=4096,
            init=True,
        )
        return container.id

    async def create(self, user: str, session_id: str) -> str:
        return await asyncio.to_thread(self._create, user, session_id)

    def _destroy(self, container_id: str) -> None:
        try:
            self.client.containers.get(container_id).remove(force=True)
        except NotFound:
            pass

    async def destroy(self, container_id: str) -> None:
        await asyncio.to_thread(self._destroy, container_id)

    # ---- commands --------------------------------------------------------

    def _exec(self, container_id: str, cmd: str, timeout: int) -> ExecResult:
        container = self.client.containers.get(container_id)
        argv = ["timeout", "-k", "5", str(timeout), "bash", "-lc", cmd]
        code, out = container.exec_run(argv, workdir=WORKSPACE, demux=False)
        text = (out or b"").decode("utf-8", errors="replace")
        if code == 124:
            text += f"\n[crunch: command timed out after {timeout}s]"
        return ExecResult(code, text)

    async def exec(self, container_id: str, cmd: str, timeout: int = 300) -> ExecResult:
        return await asyncio.to_thread(self._exec, container_id, cmd, timeout)

    # ---- files -----------------------------------------------------------

    def _read(self, container_id: str, rel: str) -> bytes:
        container = self.client.containers.get(container_id)
        try:
            stream, stat = container.get_archive(posixpath.join(WORKSPACE, rel))
        except NotFound:
            raise SandboxError(f"no such file: {rel}")
        buf = io.BytesIO(b"".join(stream))
        with tarfile.open(fileobj=buf) as tar:
            member = tar.next()
            if member is None or not member.isfile():
                raise SandboxError(f"not a regular file: {rel}")
            return tar.extractfile(member).read()

    async def read_file(self, container_id: str, path: str) -> bytes:
        return await asyncio.to_thread(self._read, container_id, safe_relpath(path))

    def _write(self, container_id: str, rel: str, data: bytes) -> None:
        container = self.client.containers.get(container_id)
        parent = posixpath.dirname(posixpath.join(WORKSPACE, rel))
        container.exec_run(["mkdir", "-p", parent])
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(posixpath.basename(rel))
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        if not container.put_archive(parent, buf.getvalue()):
            raise SandboxError(f"write failed: {rel}")

    async def write_file(self, container_id: str, path: str, data: bytes) -> None:
        await asyncio.to_thread(self._write, container_id, safe_relpath(path), data)

    # ---- /context ---------------------------------------------------------

    def _put_context(self, container_id: str, root: str, archive: bytes, replace: bool) -> int:
        if not root or "/" in root or root.startswith("."):
            raise SandboxError(f"invalid context root: {root!r}")
        files = _check_context_archive(archive)
        target = f"{CONTEXT_DIR}/{root}"
        prep = f"mkdir -p {shlex.quote(target)} {CONTEXT_DIR}/.index"
        if replace:
            prep = f"rm -rf {shlex.quote(target)} && {prep}"
        r = self._exec(container_id, prep, 300)
        if r.exit_code != 0:
            raise SandboxError(f"preparing {target} failed: {r.output}")
        if not self.client.containers.get(container_id).put_archive(target, archive):
            raise SandboxError(f"context upload extraction failed: {root}")
        if root == "history":
            self._exec(container_id, f"cd {shlex.quote(target)} && if [ -f repo.bundle ]; then rm -rf repo.git && "
                                     "git clone -q --bare repo.bundle repo.git; fi", 900)
        return files

    async def put_context(self, container_id: str, root: str, archive: bytes, replace: bool) -> int:
        return await asyncio.to_thread(self._put_context, container_id, root, archive, replace)

    async def clear_context(self, container_id: str) -> None:
        await self.exec(container_id, f"rm -rf {CONTEXT_DIR} && mkdir -p {CONTEXT_DIR}", 300)

    async def index_context(self, container_id: str, root: str) -> None:
        """Rebuild the root's symbol index in the background inside the container."""
        q = shlex.quote(root)
        await self.exec(container_id, f"mkdir -p {CONTEXT_DIR}/.index && (setsid nohup crunch-index build --root {q} "
                                      f"> {CONTEXT_DIR}/.index/{q}.log 2>&1 &)", 30)

    # ---- sync with the user's worktree ------------------------------------

    def _sync(self, container_id: str, archive: bytes) -> dict:
        """Make /workspace mirror the uploaded worktree, keeping ignored files (node_modules, .venv...).

        Afterwards the workspace is committed as a baseline so `patch()` returns only the
        changes made since this upload.
        """
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
            names = set()
            for m in tar.getmembers():
                if not (m.isfile() or m.isdir()):
                    raise SandboxError(f"unsupported entry in upload: {m.name}")
                if m.isfile():
                    names.add(safe_relpath(m.name))

        container = self.client.containers.get(container_id)
        git_init = "[ -d .git ] || { git init -q && git commit -q --allow-empty -m init; }"
        r = self._exec(container_id, git_init, 60)
        if r.exit_code != 0:
            raise SandboxError(f"git init failed: {r.output}")

        listing = container.exec_run(["git", "ls-files", "-co", "--exclude-standard", "-z"], workdir=WORKSPACE)
        current = {p for p in listing.output.decode("utf-8", errors="replace").split("\0") if p}
        stale = sorted(current - names)
        if stale:
            self._exec(container_id, "rm -f -- " + " ".join(shlex.quote(p) for p in stale), 60)

        if not container.put_archive(WORKSPACE, archive):
            raise SandboxError("upload extraction failed")
        r = self._exec(container_id, "git add -A && git commit -q --allow-empty -m baseline", 120)
        if r.exit_code != 0:
            raise SandboxError(f"baseline commit failed: {r.output}")
        return {"files": len(names), "deleted": len(stale)}

    async def sync(self, container_id: str, archive: bytes) -> dict:
        return await asyncio.to_thread(self._sync, container_id, archive)

    async def changed_files(self, container_id: str) -> list[str]:
        """Paths changed in /workspace since the last sync (added, modified or deleted)."""
        r = await self.exec(container_id, "git add -A 2>/dev/null && git diff --cached --name-only -z HEAD", 120)
        if r.exit_code != 0:
            raise SandboxError(f"diff failed: {r.output}")
        return sorted(p for p in r.output.split("\0") if p.strip())

    async def patch(self, container_id: str) -> str:
        r = await self.exec(container_id, "git add -A 2>/dev/null && git diff --cached --binary HEAD 2>/dev/null", 120)
        if r.exit_code != 0:
            raise SandboxError(f"diff failed: {r.output}")
        return r.output
