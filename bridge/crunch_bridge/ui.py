"""Terminal output for the `crunch` CLI: one palette and one set of symbols, shared by every command.

The accent is the same pink as `crunch watch` and the dashboard. Rich is imported lazily so hot paths that
print nothing (the SessionStart hook, the MCP server) don't pay for it. Colour follows the usual rules:
off when the stream is not a terminal or NO_COLOR is set, forced with FORCE_COLOR.
"""

from __future__ import annotations

import sys
from functools import cache
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from rich.console import Console

ACCENT = "#e0558f"

STYLES = {
    "accent": ACCENT,
    "brand": f"bold {ACCENT}",
    "heading": "bold",
    "cmd": f"bold {ACCENT}",       # a command name in help and hints
    "flag": "cyan",                # an option or argument in help
    "metavar": "dim cyan",
    "muted": "dim",
    "ok": "green",
    "warn": "yellow",
    "err": "red",
    "value": "default",
}

# Symbols: one per kind of line, so output scans the same everywhere.
OK, FAIL, WARN, INFO, ARROW, BULLET = "✓", "✗", "!", "•", "→", "·"


@cache
def _theme():
    from rich.theme import Theme

    return Theme(STYLES)


def _make(stderr: bool) -> Console:
    from rich.console import Console

    return Console(theme=_theme(), stderr=stderr, highlight=False, soft_wrap=True)


@cache
def out() -> Console:
    return _make(stderr=False)


@cache
def err() -> Console:
    return _make(stderr=True)


def esc(value: object) -> str:
    """Escape a dynamic value for Rich markup."""
    from rich.markup import escape

    return escape(str(value))


def cmd(text: str) -> str:
    """Markup for a command the user can run, e.g. cmd('crunch enable')."""
    return f"[cmd]{esc(text)}[/]"


def is_tty(stderr: bool = False) -> bool:
    stream = sys.stderr if stderr else sys.stdout
    return bool(getattr(stream, "isatty", lambda: False)())


# ---- one-line messages --------------------------------------------------------

def success(msg: str, *, detail: str | None = None) -> None:
    out().print(f"[ok]{OK}[/] {msg}")
    if detail:
        hint(detail)


def info(msg: str, *, detail: str | None = None) -> None:
    out().print(f"[muted]{INFO}[/] {msg}")
    if detail:
        hint(detail)


def hint(msg: str, *, stderr: bool = False) -> None:
    (err() if stderr else out()).print(f"  [muted]{msg}[/]")


def warn(msg: str, *, detail: str | None = None) -> None:
    err().print(f"[warn]{WARN}[/] {msg}")
    if detail:
        hint(detail, stderr=True)


def error(msg: str, *, detail: str | None = None) -> None:
    """An error line on stderr; `detail` is a dim second line, usually what to do about it."""
    err().print(f"[err]{FAIL} error[/] {msg}")
    if detail:
        hint(detail, stderr=True)


def rows(items: Iterable[tuple[str, str, str]], *, stderr: bool = False) -> None:
    """Aligned status rows: (symbol markup, label, value markup)."""
    from rich.table import Table

    grid = Table.grid(padding=(0, 2))
    grid.add_column(no_wrap=True)
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column()
    for sym, label, value in items:
        grid.add_row(sym, label, value)
    (err() if stderr else out()).print(grid)


def status(msg: str, *, stderr: bool = True):
    """A spinner while something slow runs; a no-op context when the stream isn't a terminal."""
    from contextlib import nullcontext

    console = err() if stderr else out()
    if not console.is_terminal:
        return nullcontext()
    return console.status(msg, spinner="dots", spinner_style="accent")
