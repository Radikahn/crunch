"""Specs handed to a crunch-driver subagent, so the driver doesn't have to type them out again.

The planner writes the spec once, as the driver's prompt. A PreToolUse hook on the Agent tool saves that prompt
here, keyed by project and slug; the driver then calls `crunch_delegate(task="@prompt")` and the bridge loads it.
Output tokens are Claude's most expensive, and a spec retyped into a tool call costs as much as writing it.

`parse` splits a spec into what the gateway takes separately: the task, the test cases, the checks and the scope.
"""

import hashlib
import json
import re
import sys
from pathlib import Path

from .config import STATE_DIR

SPECS_DIR = STATE_DIR / "specs"
DRIVER = "crunch-driver"
PROMPT_REF = "@prompt"
HEADER = re.compile(r"^(project|slug|commit message):[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
SECTION = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)
BULLET = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+(.*\S)[ \t]*$")


def _norm_slug(slug: str) -> str:
    slug = (slug or "").strip().strip("`").strip()
    if not slug or slug.lower().startswith("in place") or slug.lower() in ("none", "-", '""'):
        return ""
    return slug.split()[0]


def key(project: str | Path, slug: str) -> str:
    try:
        root = str(Path(project).expanduser().resolve())
    except OSError:
        root = str(project)
    return hashlib.sha256(f"{root}\0{_norm_slug(slug)}".encode()).hexdigest()[:24]


def headers(prompt: str) -> dict[str, str]:
    """The `Project:`, `Slug:` and `Commit message:` lines of a driver prompt (first occurrence of each)."""
    out: dict[str, str] = {}
    for m in HEADER.finditer(prompt):
        out.setdefault(m.group(1).lower(), m.group(2).strip())
    return out


def save(prompt: str, specs_dir: Path | None = None) -> Path | None:
    h = headers(prompt)
    if not h.get("project"):
        return None
    d = specs_dir or SPECS_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{key(h['project'], h.get('slug', ''))}.md"
    path.write_text(prompt, encoding="utf-8")
    return path


def load(project: str | Path, slug: str, specs_dir: Path | None = None) -> str | None:
    path = (specs_dir or SPECS_DIR) / f"{key(project, slug)}.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def pre_agent_hook(stdin=None, specs_dir: Path | None = None) -> int:
    """Claude Code PreToolUse hook for the Agent tool: save a crunch-driver's prompt. Never blocks the call."""
    try:
        raw = (stdin or sys.stdin.buffer).read()
        data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        inp = data.get("tool_input") or {}
        if inp.get("subagent_type") == DRIVER and isinstance(inp.get("prompt"), str):
            save(inp["prompt"], specs_dir)
    except Exception:  # noqa: BLE001 - a hook must never get in the way of the session
        pass
    return 0


def _items(body: str) -> list[str]:
    """Bullet items of a section. A bullet with `code spans` gives each span (`a`, `b` -> a, b); one without
    gives its text. Non-bullet lines are ignored."""
    items = []
    for line in body.splitlines():
        m = BULLET.match(line)
        if not m:
            continue
        spans = [s.strip() for s in re.findall(r"`([^`]+)`", m.group(1))]
        items += [s for s in spans if s] if spans else [m.group(1).strip()]
    return items


def parse(spec: str) -> dict:
    """{"task", "test_cases", "checks", "scope"} from a spec in the crunch skill's template.

    The driver prompt's header lines are dropped; the Test cases, Checks and Scope sections move out of the task
    (the gateway adds them back in its own format). Missing sections come back empty."""
    first = SECTION.search(spec)
    cut = first.start() if first else len(spec)
    body = (HEADER.sub("", spec[:cut]) + spec[cut:]).strip()  # header lines only count before the first section
    sections = list(SECTION.finditer(body))
    found: dict[str, str] = {}
    keep: list[str] = [body[: sections[0].start()] if sections else body]
    for i, m in enumerate(sections):
        end = sections[i + 1].start() if i + 1 < len(sections) else len(body)
        name = m.group(1).strip().lower().rstrip(":")
        text = body[m.end():end].strip()
        if name in ("test cases", "checks", "scope") and name not in found:
            found[name] = text
        else:
            keep.append(body[m.start():end])
    return {
        "task": re.sub(r"\n{3,}", "\n\n", "".join(keep)).strip(),
        "test_cases": found.get("test cases", ""),
        "checks": _items(found.get("checks", "")),
        "scope": _items(found.get("scope", "")),
    }
