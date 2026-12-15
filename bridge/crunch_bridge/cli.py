import argparse
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import httpx

from . import config, optin, ui
from .parser import CrunchParser, add_version, command
from .upgrade import installed_version

TAGLINE = "Claude plans and reviews; a local model writes the code."


def version() -> str:
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as pkg_version

    try:
        v = pkg_version("crunch-bridge")
    except PackageNotFoundError:
        v = "dev"
    build = installed_version(config.SRC_DIR)
    return f"{v} ({build})" if build else v


# ---- commands -------------------------------------------------------------------

def doctor(_args=None) -> int:
    cfg = config.load()
    rows: list[tuple[str, str, str]] = []
    ok, fail, warn, info = f"[ok]{ui.OK}[/]", f"[err]{ui.FAIL}[/]", f"[warn]{ui.WARN}[/]", f"[muted]{ui.INFO}[/]"

    def done(code: int) -> int:
        ui.out().print()
        ui.rows(rows)
        ui.out().print()
        return code

    update_url = config.update_url()
    try:
        with ui.status(f"Checking {cfg.url}…"):
            health = httpx.get(f"{cfg.url}/health", timeout=10).json()
            me = httpx.get(f"{cfg.url}/v1/me", headers={"Authorization": f"Bearer {cfg.key}"}, timeout=10)
    except httpx.HTTPError as e:
        rows.append((fail, "Server", f"{ui.esc(cfg.url)}  [err]unreachable[/] [muted]{ui.esc(e)}[/]"))
        return done(1)
    rows.append((ok, "Server", ui.esc(cfg.url)))
    healthy = health.get("vllm") == "ok"
    parts = [f"{ui.esc(k)} [{'ok' if v == 'ok' else 'err'}]{ui.esc(v)}[/]" if isinstance(v, str) else
             f"{ui.esc(k)} [muted]{ui.esc(json.dumps(v))}[/]" for k, v in health.items()]
    rows.append((ok if healthy else fail, "Health", f" [muted]{ui.BULLET}[/] ".join(parts) or "[muted]no data[/]"))
    if me.status_code != 200:
        rows.append((fail, "Key", f"[err]rejected ({me.status_code})[/] [muted]{ui.esc(me.text.strip())}[/]"))
        return done(1)
    user = me.json()
    admin = "  [accent]admin[/]" if user.get("admin") else ""
    rows.append((ok, "Signed in", f"[heading]{ui.esc(user['user'])}[/]{admin}"))
    if update_url is not None:
        build = installed_version(config.SRC_DIR) or "unknown"
        rows.append((info, "Updates", f"{ui.esc(update_url)} [muted]{ui.BULLET} installed {ui.esc(build)}[/]"))
    if optin.is_enabled("."):
        rows.append((ok, "This repo", "enabled"))
    else:
        rows.append((warn if optin._common_dir(".") else info, "This repo",
                     f"not enabled [muted]{ui.BULLET} run[/] {ui.cmd('crunch enable')}"))
    rows.append((info, "Worktrees", "new worktree per task" if optin.worktree_mode(".") else "current branch"))
    return done(0 if healthy else 1)


def _toggle(on: bool) -> int:
    try:
        if on:
            optin.enable(".")
            ui.success("crunch [ok]enabled[/] for this repository and all its worktrees.",
                       detail="New Claude Code sessions here will use it. In an open session, ask Claude to use crunch.")
        elif optin.disable("."):
            ui.success("crunch disabled for this repository.")
        else:
            ui.info("crunch was not enabled for this repository.")
    except ValueError as e:
        ui.error(ui.esc(e), detail=f"Run {ui.cmd('crunch ' + ('enable' if on else 'disable'))} inside a git repository.")
        return 1
    return 0


def _status(_args) -> int:
    on = optin.is_enabled(".")
    if not ui.is_tty():  # scripts: keep the bare word
        print("enabled" if on else "disabled")
        return 0 if on else 1
    if on:
        ui.out().print("[ok]●[/] crunch is [ok]enabled[/] in this repository")
    else:
        ui.out().print("[muted]○[/] crunch is [heading]disabled[/] in this repository")
        ui.hint(f"Turn it on with {ui.cmd('crunch enable')}")
    return 0 if on else 1


WORKTREE_LABEL = {True: "[heading]on[/] [muted]· a new git worktree per task[/]",
                  False: "[heading]off[/] [muted]· the current branch[/]"}


def _worktree(args) -> int:
    try:
        if args.mode is None:
            ui.out().print(f"[muted]Worktree mode[/]  {WORKTREE_LABEL[optin.worktree_mode('.')]}")
            return 0
        value = {"on": True, "off": False, "default": None}[args.mode]
        optin.set_worktree_mode(value, None if args.all_repos else ".")
        scope = "every repository (global default)" if args.all_repos else "this repository"
        if value is None:
            ui.success(f"Worktree mode reset for {scope}.",
                       detail=f"Now: {'on' if optin.worktree_mode('.') else 'off'} (inherited)")
        else:
            ui.success(f"Worktree mode [heading]{args.mode}[/] for {scope}.")
    except ValueError as e:
        ui.error(ui.esc(e), detail=f"Use {ui.cmd('--all-repos')} to set the default outside a repository.")
        return 1
    return 0


def _install_hook(_args) -> int:
    crunch_bin = shutil.which("crunch") or sys.argv[0]
    where = ui.esc(str(optin.CLAUDE_SETTINGS).replace(str(Path.home()), "~"))
    if optin.install_hook(crunch_bin):
        ui.success(f"Added crunch's hooks (SessionStart, PreToolUse on Agent) to {where}")
    else:
        ui.info(f"crunch's hooks are already in {where}")
    agent = optin.install_agent()
    agent_where = ui.esc(str(optin.CLAUDE_AGENTS / optin.DRIVER_AGENT.name).replace(str(Path.home()), "~"))
    if agent == "missing":
        ui.error(f"crunch-driver agent not found at {ui.esc(optin.DRIVER_AGENT)}")
        return 1
    ui.info(f"crunch-driver subagent {agent} at {agent_where}")
    return 0


def _completions(args) -> int:
    from . import completions

    parser = build_parser()
    if args.refresh:
        for path in completions.refresh(parser):
            ui.success(f"Refreshed {ui.esc(_tilde(path))}")
        return 0
    shell = args.shell or completions.detect_shell()
    if shell is None:
        ui.error("could not tell your shell from $SHELL.", detail=f"Name it: {ui.cmd('crunch completions zsh')}")
        return 1
    if not args.install:
        sys.stdout.write(completions.generate(shell, parser))
        return 0
    path = completions.install(shell, parser)
    ui.success(f"Installed {shell} completions to {ui.esc(_tilde(path))}")
    if shell == "zsh" and completions.zsh_needs_fpath(path.parent):
        ui.out().print("\n  Add this to [heading]~/.zshrc[/] before [cmd]compinit[/] (or before oh-my-zsh is sourced):\n")
        ui.out().print(f"    [accent]fpath=({ui.esc(_tilde(path.parent))} $fpath)[/]\n")
    hint = {"zsh": "exec zsh", "bash": "exec bash", "fish": "exec fish"}[shell]
    ui.hint(f"Open a new shell, or run {ui.cmd(hint)}, to use them.")
    if shell == "bash" and not any(Path(p).exists() for p in ("/usr/share/bash-completion/bash_completion",
                                                                  "/opt/homebrew/etc/profile.d/bash_completion.sh",
                                                                  "/usr/local/etc/profile.d/bash_completion.sh")):
        ui.hint(f"bash-completion was not found; without it, add {ui.cmd(f'source {_tilde(path)}')} to ~/.bashrc.")
    return 0


def _tilde(p: Path) -> str:
    return str(p).replace(str(Path.home()), "~", 1)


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
            ui.error(f"cannot reach {ui.esc(cfg.url)}, or the key was rejected.", detail=ui.esc(e))
            return 1
        if args.all and not me.get("admin"):
            ui.warn(f"{ui.cmd('--all')} needs an admin key; showing your own threads.")
        everyone = bool(args.all and me.get("admin"))
        threads = await client.threads(all=everyone)
        here = git_toplevel(Path.cwd())
        sid, job = resolve_target(threads, args.target, here)
        if args.target and not sid:
            ui.error(f"no thread matches [heading]{ui.esc(args.target)}[/].",
                     detail=f"Run {ui.cmd('crunch watch')} to pick one.")
            return 1
        if args.raw:
            if not sid:
                live = [t for t in threads if t.get("jobs")]
                if not live:
                    ui.error("no threads with jobs yet.")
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


def _mcp(_args) -> int:
    from .server import mcp

    mcp.run()
    return 0


def _hook(args) -> int:
    if args.event == "pre-agent":
        from . import specs

        return specs.pre_agent_hook()
    return optin.session_start_hook()


def _upgrade(args) -> int:
    from . import upgrade

    return upgrade.run(args.check, args.force)


def _benchmark(args) -> int:
    from . import benchmark

    return benchmark.run(args)


def _watch_sync(args) -> int:
    try:
        return asyncio.run(_watch(args))
    except KeyboardInterrupt:
        return 0


# ---- parser -----------------------------------------------------------------------

REPO, OBSERVE, SETUP = "Repository", "Observe", "Setup"


def build_parser() -> CrunchParser:
    parser = CrunchParser(prog="crunch")
    parser.tagline = TAGLINE
    add_version(parser, version())
    sub = parser.add_subparsers(dest="cmd", metavar="<command>")

    command(sub, "enable", "Opt this repository in: Claude uses crunch here by default", group=REPO,
            description="Opt this repository in. New Claude Code sessions in it, and in all its worktrees, hand "
                        "code writing to the local model. The flag lives in the git dir, so it is never committed.",
            examples=[("crunch enable", "turn crunch on for the repo you're in")]).set_defaults(func=lambda a: _toggle(True))
    command(sub, "disable", "Opt this repository out again", group=REPO).set_defaults(func=lambda a: _toggle(False))
    command(sub, "status", "Show whether crunch is enabled in this repository", group=REPO,
            description="Show whether crunch is enabled in this repository. Exits 0 when enabled, 1 when not, "
                        "so scripts can test it.",
            examples=[("crunch status && echo on", "use it in a script")]).set_defaults(func=_status)
    wt = command(sub, "worktree", "Work in a new git worktree per task, or in the current branch", group=REPO,
                 description="Choose where crunch does its work: a new git worktree per task (on, the default) or "
                             "the branch the Claude Code session is already on (off).",
                 examples=[("crunch worktree", "show the current setting"),
                           ("crunch worktree off", "use the current branch in this repo"),
                           ("crunch worktree on --all-repos", "set the default for every repo"),
                           ("crunch worktree default", "drop this repo's override")])
    wt.add_argument("mode", nargs="?", choices=["on", "off", "default"], help="Omit to show the current setting")
    wt.add_argument("--all-repos", action="store_true", help="Set the default for every repository instead of this one")
    wt.set_defaults(func=_worktree)

    w = command(sub, "watch", "Watch the local model work in your threads, live", group=OBSERVE,
                description="Open a live view of your threads: what Claude asked for, the local model's plan, every "
                            "tool call, diffs and token usage.",
                examples=[("crunch watch", "pick a thread (this repo's is selected)"),
                          ("crunch watch .crunch/add-pagination", "jump to the thread for a worktree"),
                          ("crunch watch --raw | jq .event", "stream events as JSON lines")])
    w.add_argument("target", nargs="?", metavar="target", help="Job id, session id or worktree path")
    w.add_argument("--all", action="store_true", help="Admins: show every user's threads")
    w.add_argument("--raw", action="store_true", help="Print the live stream as JSON lines instead of the UI")
    w.meta.complete["target"] = "dir"
    w.set_defaults(func=_watch_sync)

    from .benchmark import add_arguments as bench_args
    from .benchmark import DESCRIPTION as BENCH_DESC

    b = command(sub, "benchmark", "Measure real savings: paired Claude-alone vs crunch runs", group=OBSERVE,
                description=BENCH_DESC,
                examples=[("crunch benchmark tasks.json", "run every task in both arms"),
                          ("crunch benchmark tasks.json --only pagination --repeat 3", "one task, three times"),
                          ("crunch benchmark tasks.json --summarize", "rebuild the summary from runs.jsonl")])
    bench_args(b)
    b.set_defaults(func=_benchmark)

    command(sub, "doctor", "Check the server, your key and this repository", group=SETUP).set_defaults(func=doctor)
    up = command(sub, "upgrade", "Upgrade the crunch client from the update server", group=SETUP,
                 examples=[("crunch upgrade --check", "see if there is a newer version")])
    up.add_argument("--check", action="store_true", help="Check for an update without installing it")
    up.add_argument("--force", action="store_true", help="Reinstall even if up to date")
    up.set_defaults(func=_upgrade)
    comp = command(sub, "completions", "Print or install shell completions (bash, zsh, fish)", group=SETUP,
                   description="Print a completion script for your shell, or install it where the shell loads it. "
                               "The shell is taken from $SHELL when you leave it out.",
                   examples=[("crunch completions --install", "install for your current shell"),
                             ("crunch completions zsh > ~/.zfunc/_crunch", "write it yourself"),
                             ("crunch completions fish | source", "try it in this fish session")])
    comp.add_argument("shell", nargs="?", choices=["bash", "zsh", "fish"], help="Shell to generate for")
    comp.add_argument("--install", action="store_true", help="Write the script to your shell's completion directory")
    comp.add_argument("--refresh", action="store_true", help=argparse.SUPPRESS)  # used by `crunch upgrade`
    comp.set_defaults(func=_completions)
    command(sub, "install-hook", "Register the SessionStart hook and the crunch-driver subagent",
            group=SETUP).set_defaults(func=_install_hook)
    command(sub, "mcp", "Run the MCP server (stdio) that Claude Code talks to", group=SETUP).set_defaults(func=_mcp)

    hook = command(sub, "hook", "Claude Code hook entry points (internal)", group=SETUP, hidden=True)
    hook.add_argument("event", choices=["session-start", "pre-agent"])
    hook.set_defaults(func=_hook)
    return parser


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    if not argv:
        parser.print_help()
        sys.exit(0)
    first = argv[0]
    if not first.startswith("-") and first not in parser.subcommands():
        guess = parser.suggest(first)
        ui.error(f"unknown command [heading]{ui.esc(first)}[/].",
                 detail=f"Did you mean {ui.cmd('crunch ' + guess)}?" if guess else
                 f"Run {ui.cmd('crunch --help')} to see all commands.")
        sys.exit(2)
    if first in parser.subcommands():
        parser.help_hint = f"crunch {first} --help"  # argparse reports sub-command errors through the root
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        sys.exit(0)
    try:
        sys.exit(args.func(args))
    except SystemExit as e:
        if isinstance(e.code, str):  # config.load() and friends exit with a message
            ui.error(ui.esc(e.code.removeprefix("crunch: ")))
            sys.exit(1)
        raise
