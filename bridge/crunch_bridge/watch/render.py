"""Rich renderables for trace entries. Pure functions, so they are easy to test without a terminal."""

import json
import time
from typing import Any

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from ..fmt import as_list, compact_number, duration, usd

ACCENT = "#e0558f"
ICON = {"read_file": "📄", "search": "🔎", "run": "▶", "edit_file": "✎", "write_file": "✎", "list_files": "🗂",
        "delete_file": "🗑", "install_runtime": "📦", "check_runtimes": "📦", "symbols": "⌘"}
STATE_STYLE = {"planning": "cyan", "awaiting_approval": "yellow", "coding": ACCENT, "done": "green",
               "failed": "red", "cancelled": "dim", "idle": "dim"}
STATE_LABEL = {"awaiting_approval": "awaiting approval"}
PLANNER = {"approve": "approved the plan", "replan": "asked to re-plan", "revise": "requested a revision"}


def clock(ts: Any) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "--:--:--"


def state_text(state: str) -> Text:
    return Text(STATE_LABEL.get(state, state or "?"), style=STATE_STYLE.get(state, ""))


def parse_args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {"value": v}
    except (json.JSONDecodeError, TypeError):
        return {"raw": raw}


def call_summary(name: str, args: dict) -> str:
    if name == "run":
        s = str(args.get("command", ""))
    elif name == "search":
        s = str(args.get("pattern", "")) + (f"  in {args['path']}" if args.get("path") not in (None, "", ".") else "")
    elif name == "install_runtime":
        s = "project runtimes" if args.get("project") else f"{args.get('tool', '')} {args.get('version', '')}".strip()
    else:
        s = str(args.get("path", ""))
    return s if len(s) <= 100 else s[:97] + "…"


def group_tool_results(entries: list[dict]) -> tuple[list[dict], dict[str, dict]]:
    """Return (entries without tool_results, {tool_call_id: tool_result}) in seq order."""
    results: dict[str, dict] = {}
    rest = []
    for e in sorted(entries, key=lambda e: e.get("seq", 0)):
        if e.get("kind") == "tool_result":
            results[e.get("tool_call_id", "")] = e
        else:
            rest.append(e)
    return rest, results


def _lang(path: str) -> str:
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return {"py": "python", "ts": "typescript", "tsx": "tsx", "js": "javascript", "json": "json", "md": "markdown",
            "yml": "yaml", "yaml": "yaml", "toml": "toml", "sh": "bash", "go": "go", "rs": "rust"}.get(ext, "text")


def _clip(text: str, lines: int | None) -> str:
    rows = text.splitlines()
    if lines is None or len(rows) <= lines:
        return text
    return "\n".join(rows[:lines]) + f"\n… {len(rows) - lines} more lines (press e to expand)"


def render_call(call: dict, result: dict | None, expanded: bool) -> RenderableType:
    name = call.get("name", "?")
    args = parse_args(call.get("arguments"))
    head = Text.assemble(("  " + ICON.get(name, "•") + " ", ""), (name, "bold"), ("  " + call_summary(name, args), "dim"))
    if result:
        out = str(result.get("output", ""))
        failed = out.startswith("error") or (out.startswith("[exit ") and not out.startswith("[exit 0]"))
        head.append(f"  {duration((result.get('duration_ms') or 0) / 1000)}", style="red" if failed else "dim")
        if failed:
            head.append("  failed", style="bold red")
    else:
        head.append("  running…", style=ACCENT)
    parts: list[RenderableType] = [head]
    limit = None if expanded else 12
    if name == "edit_file" and "old_string" in args:
        diff = Text()
        for ln in _clip(str(args.get("old_string", "")).rstrip("\n"), limit).splitlines():
            diff.append(f"      - {ln}\n", style="red")
        for ln in _clip(str(args.get("new_string", "")).rstrip("\n"), limit).splitlines():
            diff.append(f"      + {ln}\n", style="green")
        parts.append(diff)
    elif name == "write_file" and "content" in args:
        parts.append(Syntax(_clip(str(args["content"]), limit), _lang(str(args.get("path", ""))), line_numbers=True,
                            word_wrap=False, padding=(0, 0, 0, 6), background_color="default"))
    if result and (expanded or name in ("run", "search")):
        out = _clip(str(result.get("output", "")), limit)
        if result.get("truncated"):
            out += "\n…truncated by the gateway"
        parts.append(Text("\n".join("      " + ln for ln in out.splitlines()), style="dim"))
    return Group(*parts)


def render_entry(e: dict, results: dict[str, dict] | None = None, expanded: bool = False) -> RenderableType | None:
    kind, ts = e.get("kind"), clock(e.get("ts"))
    results = results or {}
    if kind == "task":
        return Panel(Text(_clip(str(e.get("text", "")), None if expanded else 12)), title=f"Task from Claude · {ts}",
                     title_align="left", border_style="cyan")
    if kind == "state":
        return Rule(Text.assemble(state_text(str(e.get("state"))), (f" · {ts}", "dim")), style="dim")
    if kind == "planner":
        who, what = ("Gateway ", "approved the plan (no questions, in scope)") if e.get("auto") else (
            "Claude ", PLANNER.get(str(e.get("action")), str(e.get("action"))))
        head = Text.assemble((who, "bold cyan"), (what, "cyan"), (f"  {ts}", "dim"))
        return Group(head, Text("  " + str(e.get("text", ""))) if e.get("text") else Text())
    if kind == "assistant":
        u = e.get("usage") or {}
        head = Text.assemble(("Local model ", f"bold {ACCENT}"), (ts, "dim"), (
            f"  in {compact_number(u.get('prompt_tokens', 0))} · out {compact_number(u.get('completion_tokens', 0))}"
            f" · cached {compact_number(u.get('cached_tokens', 0))} · {duration((e.get('latency_ms') or 0) / 1000)}", "dim"))
        parts: list[RenderableType] = [head]
        if e.get("text"):
            parts.append(Text("  " + str(e["text"]).replace("\n", "\n  ")))
        for call in e.get("tool_calls") or []:
            if call.get("name") in ("submit_plan", "finish"):
                continue
            parts.append(render_call(call, results.get(call.get("id", "")), expanded))
        return Group(*parts)
    if kind == "tool_result":  # orphan result (its call was trimmed from the trace)
        return Text(f"  ↳ {e.get('name')}: {str(e.get('output', ''))[:200]}", style="dim")
    if kind == "plan":
        return Panel(plan_view(e.get("plan") or {}), title="Plan submitted", title_align="left", border_style="yellow")
    if kind == "result":
        return Panel(result_view(e.get("result") or {}), title="Finished", title_align="left", border_style="green")
    if kind == "error":
        return Panel(Text(str(e.get("text", "")), style="red"), title="Failed", title_align="left", border_style="red")
    if kind == "verification":
        failed = [c for c in e.get("checks") or [] if c.get("exit_code")]
        if e.get("passed"):
            line = Text(f"  ✓ planner's checks passed (attempt {e.get('rounds')})", style="green")
        else:
            line = Text(f"  ✗ planner's checks failed (attempt {e.get('rounds')}): "
                        + ", ".join(f"{c.get('command')} [exit {c.get('exit_code')}]" for c in failed), style="red")
        notes = [f"restored approved tests: {', '.join(e['restored_tests'])}"] if e.get("restored_tests") else []
        notes += [f"outside scope: {', '.join(e['out_of_scope'])}"] if e.get("out_of_scope") else []
        return Group(line, *(Text(f"    {n}", style="dim") for n in notes))
    if kind == "nudge":
        return Text(f"  ⓘ nudged: {e.get('text', '')}", style="dim italic")
    if kind == "compaction":
        return Text(f"  ⓘ context compacted: {e.get('elided', 0)} older tool outputs elided", style="dim italic")
    return None


def _section(title: str, items: list[str]) -> list[RenderableType]:
    if not items:
        return []
    return [Text(title, style="bold"), Text("\n".join(f"  • {x}" for x in items))]


def plan_view(plan: dict) -> RenderableType:
    parts: list[RenderableType] = []
    for key, title in (("understanding", "Understanding"), ("approach", "Approach")):
        if plan.get(key):
            parts += [Text(title, style="bold"), Text(str(plan[key]))]
    for key, title in (("files_to_change", "Files to change"), ("questions", "Questions"), ("risks", "Risks")):
        parts += _section(title, as_list(plan.get(key)))
    return Group(*parts)


def result_view(result: dict) -> RenderableType:
    parts: list[RenderableType] = [Text(str(result.get("summary", "")))] if result.get("summary") else []
    for key, title in (("files_changed", "Files changed"), ("commands_run", "Checks run"), ("open_issues", "Open issues")):
        parts += _section(title, as_list(result.get(key)))
    return Group(*parts)


def metrics_table(job: dict | None) -> RenderableType:
    if not job:
        return Text("No job selected", style="dim")
    usage = job.get("usage") or {}
    t = usage.get("total") or {}
    plan, code = usage.get("plan") or {}, usage.get("code") or {}
    prompt, cached = t.get("prompt_tokens", 0), t.get("cached_tokens", 0)
    speed = t.get("completion_tokens", 0) / t["llm_seconds"] if t.get("llm_seconds") else 0
    tbl = Table.grid(padding=(0, 1), expand=True)
    tbl.add_column(style="dim")
    tbl.add_column(justify="right")
    rows = [
        ("State", state_text(str(job.get("state")))),
        ("At Claude prices", Text(usd(t.get("est_savings_usd", 0)), style=f"bold {ACCENT}")),
        ("Input", compact_number(prompt)),
        ("Cached", f"{compact_number(cached)} ({round(100 * cached / prompt) if prompt else 0}%)"),
        ("Output", compact_number(t.get("completion_tokens", 0))),
        ("Total", compact_number(t.get("total_tokens", 0))),
        ("Model calls", str(t.get("llm_calls", 0))),
        ("Tool calls", str(t.get("tool_calls", 0))),
        ("Speed", f"{round(speed)} tok/s"),
        ("Model time", duration(t.get("llm_seconds", 0))),
        ("Tool time", duration(t.get("tool_seconds", 0))),
    ]
    for k, v in rows:
        tbl.add_row(k, v)
    phases = Table(box=None, padding=(0, 1), expand=True, show_edge=False)
    phases.add_column("", style="dim")
    phases.add_column("plan", justify="right")
    phases.add_column("code", justify="right")
    phases.add_row("input", compact_number(plan.get("prompt_tokens", 0)), compact_number(code.get("prompt_tokens", 0)))
    phases.add_row("output", compact_number(plan.get("completion_tokens", 0)), compact_number(code.get("completion_tokens", 0)))
    phases.add_row("calls", str(plan.get("llm_calls", 0)), str(code.get("llm_calls", 0)))
    phases.add_row("@ Claude", usd(plan.get("est_savings_usd", 0)), usd(code.get("est_savings_usd", 0)))
    return Group(tbl, Text(""), Text("By phase", style="bold"), phases)
