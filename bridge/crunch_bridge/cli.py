import argparse
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import httpx

from . import config, optin
from .upgrade import installed_version


def doctor() -> int:
    cfg = config.load()
    print(f"server: {cfg.url}")
    update_url = config.update_url()
    if update_url is not None:
        print(f"update server: {update_url} (installed {installed_version(config.SRC_DIR) or 'unknown'})")
    try:
        health = httpx.get(f"{cfg.url}/health", timeout=10).json()
        me = httpx.get(f"{cfg.url}/v1/me", headers={"Authorization": f"Bearer {cfg.key}"}, timeout=10)
    except httpx.HTTPError as e:
        print(f"cannot reach server: {e}")
        return 1
    print(f"health: {json.dumps(health)}")
    if me.status_code != 200:
        print(f"key rejected ({me.status_code}): {me.text}")
        return 1
    print(f"authenticated as: {me.json()['user']}")
    print(f"enabled in this repo: {'yes' if optin.is_enabled('.') else 'no (run `crunch enable`)'}")
    return 0 if health.get("vllm") == "ok" else 1


def _toggle(on: bool) -> int:
    try:
        if on:
            optin.enable(".")
            print("crunch enabled for this repository (all its worktrees). New Claude Code sessions here will use it;")
            print("in a session that is already open, ask Claude to use crunch.")
        else:
            removed = optin.disable(".")
            print("crunch disabled for this repository." if removed else "crunch was not enabled for this repository.")
    except ValueError as e:
        print(f"crunch: {e}", file=sys.stderr)
        return 1
    return 0


def _worktree(args) -> int:
    try:
        if args.mode is None:
            on = optin.worktree_mode(".")
            print(f"new worktree per task: {'on' if on else 'off (works in the current branch)'}")
            return 0
        value = {"on": True, "off": False, "default": None}[args.mode]
        optin.set_worktree_mode(value, None if args.all_repos else ".")
        scope = "all repositories (default)" if args.all_repos else "this repository"
        print(f"worktree mode {args.mode} for {scope}.")
    except ValueError as e:
        print(f"crunch: {e}", file=sys.stderr)
        return 1
    return 0


def git_toplevel(path: str | Path) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def resolve_target(threads: list[dict], target: str | None, here: str | None) -> tuple[str | None, str | None]:
    """Map a job id, session id or worktree path to (session_id, job_id). Without a target, prefer `here`."""
    if target:
        for t in threads:
            if t["session_id"] == target:
                return t["session_id"], None
            if any(j.get("job_id") == target for j in t.get("jobs") or []):
                return t["session_id"], target
        top = git_toplevel(target) if Path(target).exists() else None
        for label in filter(None, (top, str(Path(target).expanduser().resolve()) if Path(target).exists() else None, target)):
            for t in threads:
                if t.get("label") == label:
                    return t["session_id"], None
        return None, None
    if here:
        for t in threads:
            if t.get("label") == here:
                return t["session_id"], None
    return None, None


async def _watch(args) -> int:
    from .watch.client import GatewayClient, GatewayError

    cfg = config.load()
    client = GatewayClient(cfg)
    try:
        try:
            me = await client.me()
        except (httpx.HTTPError, GatewayError) as e:
            print(f"crunch watch: cannot reach {cfg.url} or key rejected: {e}", file=sys.stderr)
            return 1
        if args.all and not me.get("admin"):
            print("crunch watch: --all needs an admin key; showing your own threads.", file=sys.stderr)
        everyone = bool(args.all and me.get("admin"))
        threads = await client.threads(all=everyone)
        here = git_toplevel(Path.cwd())
        sid, job = resolve_target(threads, args.target, here)
        if args.target and not sid:
            print(f"crunch watch: no thread matches {args.target!r}", file=sys.stderr)
            return 1
        if args.raw:
            if not sid:
                live = [t for t in threads if t.get("jobs")]
                if not live:
                    print("crunch watch: no threads with jobs", file=sys.stderr)
                    return 1
                sid = live[0]["session_id"]
            thread = next(t for t in threads if t["session_id"] == sid)
            job = job or thread["jobs"][-1]["job_id"]
            async for event, data in client.stream(job):
                print(json.dumps({"event": event, "data": data}), flush=True)
                if event == "end":
                    break
            return 0
        from .watch.app import WatchApp

        await WatchApp(client, me, all_users=everyone, select=sid, here=here).run_async()
        return 0
    finally:
        await client.aclose()


def main() -> None:
    if sys.argv[1:2] == ["benchmark"]:
        from . import benchmark

        sys.exit(benchmark.main(sys.argv[2:]))
    parser = argparse.ArgumentParser(prog="crunch")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("mcp", help="run the MCP server (stdio) for Claude Code")
    sub.add_parser("doctor", help="check server reachability and your key")
    sub.add_parser("enable", help="opt this repository in: Claude uses crunch here by default")
    sub.add_parser("disable", help="opt this repository out again")
    sub.add_parser("status", help="show whether crunch is enabled for this repository")
    wt = sub.add_parser("worktree", help="whether crunch works in a new git worktree (on) or the current branch (off)")
    wt.add_argument("mode", nargs="?", choices=["on", "off", "default"], help="omit to show the current setting")
    wt.add_argument("--all-repos", action="store_true", help="set the default for every repo instead of this one")
    sub.add_parser("install-hook", help="register the SessionStart hook in ~/.claude/settings.json")
    hook = sub.add_parser("hook", help="Claude Code hook entry points (internal)")
    hook.add_argument("event", choices=["session-start"])
    sub.add_parser("benchmark", help="paired Claude-alone vs crunch runs to measure real savings (see --help)")
    w = sub.add_parser("watch", help="watch the local model work in your threads, live")
    w.add_argument("target", nargs="?", help="job id, session id or worktree path (default: pick in the UI)")
    w.add_argument("--all", action="store_true", help="admins: show every user's threads")
    w.add_argument("--raw", action="store_true", help="print the live stream as JSON lines instead of the UI")
    upgrade = sub.add_parser("upgrade", help="upgrade the crunch client from the update server")
    upgrade.add_argument("--check", action="store_true", help="check for updates without installing")
    upgrade.add_argument("--force", action="store_true", help="reinstall even if up to date")
    args = parser.parse_args()
    if args.cmd == "mcp":
        from .server import mcp

        mcp.run()
    elif args.cmd == "doctor":
        sys.exit(doctor())
    elif args.cmd in ("enable", "disable"):
        sys.exit(_toggle(args.cmd == "enable"))
    elif args.cmd == "status":
        on = optin.is_enabled(".")
        print("enabled" if on else "disabled")
        sys.exit(0 if on else 1)
    elif args.cmd == "worktree":
        sys.exit(_worktree(args))
    elif args.cmd == "install-hook":
        crunch_bin = shutil.which("crunch") or sys.argv[0]
        added = optin.install_hook(crunch_bin)
        print(f"{'added' if added else 'already present'}: SessionStart hook in {optin.CLAUDE_SETTINGS}")
    elif args.cmd == "hook":
        sys.exit(optin.session_start_hook())
    elif args.cmd == "watch":
        try:
            sys.exit(asyncio.run(_watch(args)))
        except KeyboardInterrupt:
            sys.exit(0)
    elif args.cmd == "upgrade":
        sys.exit(upgrade.run(args.check, args.force))
