"""Per-repo opt-in. Crunch is off unless the engineer runs `crunch enable` in a repo.

The flag is a file in the repo's git common dir, so it is never committed, stays local to
this clone, and covers every worktree of the repo (crunch works in worktrees it creates).
A SessionStart hook tells Claude when the session's repo has crunch enabled.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

MARKER = "crunch-enabled"
HOOK_ARGS = "hook session-start"
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
WORKTREE_MARKER = "crunch-worktree"  # per-repo override in the git common dir: "on" or "off"
GLOBAL_WORKTREE_FILE = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "crunch" / "worktree"

ENABLED_CONTEXT = (
    "crunch is enabled for this repository (`crunch enable`). For implementation work, use the "
    "crunch skill: plan and review yourself, and hand code writing to the local model through the "
    "crunch_* MCP tools, unless the user says to write the code yourself or the change is a few lines."
)
WORKTREE_ON_CONTEXT = " Worktree mode is ON: do crunch work in a new git worktree per task, created under .crunch/<slug> inside the project folder the session started in (never outside it)."
WORKTREE_OFF_CONTEXT = (
    " Worktree mode is OFF: do NOT create a git worktree. Work in the checkout and branch the session is "
    "already in, and pass that path to crunch_delegate. If the user asks to turn it back on, run `crunch worktree on`."
)


def _common_dir(path: str | Path) -> Path | None:
    r = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=Path(path).expanduser(),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def _marker(path: str | Path) -> Path:
    common = _common_dir(path)
    if common is None:
        raise ValueError(f"{path} is not inside a git repository")
    return common / MARKER


def is_enabled(path: str | Path) -> bool:
    try:
        return _marker(path).exists()
    except (ValueError, OSError):
        return False


def enable(path: str | Path) -> Path:
    marker = _marker(path)
    marker.write_text("crunch is enabled for this repository. Remove with `crunch disable`.\n", encoding="utf-8")
    return marker


def disable(path: str | Path) -> bool:
    marker = _marker(path)
    if marker.exists():
        marker.unlink()
        return True
    return False


def _read_mode(file: Path) -> bool | None:
    try:
        v = file.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return {"on": True, "off": False}.get(v)


def worktree_mode(path: str | Path, global_file: Path | None = None) -> bool:
    """Whether crunch should work in a new worktree: repo override, else global default, else yes."""
    try:
        repo = _read_mode(_common_dir(path) / WORKTREE_MARKER) if _common_dir(path) else None
    except OSError:
        repo = None
    if repo is not None:
        return repo
    g = _read_mode(global_file or GLOBAL_WORKTREE_FILE)
    return True if g is None else g


def set_worktree_mode(value: bool | None, path: str | Path | None = None, global_file: Path | None = None) -> None:
    """Set the repo override (path given) or the global default (path None). value None clears it."""
    f = global_file or GLOBAL_WORKTREE_FILE if path is None else _marker(path).with_name(WORKTREE_MARKER)
    if value is None:
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("on\n" if value else "off\n", encoding="utf-8")


def session_start_hook(stdin=None, stdout=sys.stdout) -> int:
    """Claude Code SessionStart hook: add context only when the session's repo opted in.

    Never fails the session: any problem means "not enabled" and no output.
    stdin is read as bytes and decoded as UTF-8 (the Windows console code page would mangle paths).
    """
    try:
        raw = (stdin or sys.stdin.buffer).read()
        cwd = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw).get("cwd") or "."
    except (ValueError, AttributeError):
        cwd = "."
    if is_enabled(cwd):
        ctx = ENABLED_CONTEXT + (WORKTREE_ON_CONTEXT if worktree_mode(cwd) else WORKTREE_OFF_CONTEXT)
        json.dump(
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}},
            stdout,
        )
    return 0


def hook_command(crunch_bin: str) -> str:
    """Shell command for the hook. On Windows the hook may run under Git Bash, where backslashes
    are escapes, or cmd: forward slashes and double quotes work in both."""
    exe = crunch_bin.replace("\\", "/")
    if any(c in exe for c in " '\"()&;"):
        exe = f'"{exe}"'
    return f"{exe} {HOOK_ARGS}"


def _is_crunch_hook(command: str) -> bool:
    exe = command.removesuffix(f" {HOOK_ARGS}").strip('"').replace("\\", "/").rsplit("/", 1)[-1].lower()
    return command.endswith(f" {HOOK_ARGS}") and exe in ("crunch", "crunch.exe")


def install_hook(crunch_bin: str, settings_file: Path = CLAUDE_SETTINGS) -> bool:
    """Add the SessionStart hook to Claude Code's user settings. Returns False if already there."""
    settings = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.exists() else {}
    groups = settings.setdefault("hooks", {}).setdefault("SessionStart", [])
    hooks = [h for g in groups for h in g.get("hooks", [])]
    if any(_is_crunch_hook(str(h.get("command", ""))) for h in hooks):
        return False
    groups.append({"hooks": [{"type": "command", "command": hook_command(crunch_bin)}]})
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True
