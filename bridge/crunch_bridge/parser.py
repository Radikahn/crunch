"""argparse with crunch's own help screen.

Parsing is plain argparse. Help, usage errors and the command list are rendered with Rich in the
`crunch` palette (see ui.py). Each sub-parser can carry presentation metadata set by `command()`:
the group it is listed under in `crunch --help`, examples, and whether it is hidden (internal).
The completion generator (completions.py) walks the same tree, so help and completions never drift.
"""

from __future__ import annotations

import argparse
import difflib
import io
import sys
from dataclasses import dataclass, field
from typing import NoReturn

from . import ui


@dataclass
class Meta:
    group: str = "Commands"
    examples: list[tuple[str, str]] = field(default_factory=list)  # (command line, what it does)
    hidden: bool = False
    complete: dict[str, str] = field(default_factory=dict)  # dest -> "file" | "dir" for completion of values


class CrunchParser(argparse.ArgumentParser):
    meta: Meta
    tagline: str | None = None
    version: str | None = None
    help_hint: str | None = None  # what to suggest on a usage error, when not `<prog> --help`

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("add_help", False)
        super().__init__(*args, **kwargs)
        self.meta = Meta()
        self.add_argument("-h", "--help", action="help", default=argparse.SUPPRESS, help="Show this help and exit")

    # ---- tree helpers ----------------------------------------------------------

    def subcommands(self) -> dict[str, tuple[CrunchParser, str]]:
        """name -> (parser, one-line help), in definition order, hidden ones included."""
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                helps = {a.dest: a.help or "" for a in action._choices_actions}
                return {name: (p, helps.get(name, "")) for name, p in action.choices.items()}
        return {}

    def visible_subcommands(self) -> dict[str, tuple[CrunchParser, str]]:
        return {n: v for n, v in self.subcommands().items() if not v[0].meta.hidden}

    def suggest(self, name: str) -> str | None:
        match = difflib.get_close_matches(name, list(self.visible_subcommands()), n=1, cutoff=0.6)
        return match[0] if match else None

    # ---- output ----------------------------------------------------------------

    def print_help(self, file=None) -> None:
        console = ui.err() if file is sys.stderr else ui.out()
        console.print(self._render(), soft_wrap=False)

    def format_help(self) -> str:
        from rich.console import Console

        c = Console(width=100, no_color=True, highlight=False, theme=ui._theme(), record=True, file=io.StringIO())
        c.print(self._render(), soft_wrap=False)
        return c.export_text()

    def error(self, message: str) -> NoReturn:
        ui.error(ui.esc(message.rstrip(".")), detail=f"Run {ui.cmd(self.help_hint or self.prog + ' --help')} for usage.")
        self.exit(2)

    # ---- rendering -------------------------------------------------------------

    def _usage_line(self) -> str:
        parts = [f"[cmd]{ui.esc(self.prog)}[/]"]
        if self.subcommands():
            parts.append("[flag]<command>[/]")
        for a in self._positionals._group_actions:
            if isinstance(a, argparse._SubParsersAction):
                continue
            name = "|".join(map(str, a.choices)) if a.choices else (a.metavar or a.dest)
            optional = a.nargs in ("?", "*")
            parts.append(f"[flag]{ui.esc(f'[{name}]' if optional else f'<{name}>')}[/]")
        if any(a.option_strings and a.dest != "help" for a in self._actions) or self.subcommands():
            parts.append("[muted]\\[options][/]")
        return " ".join(parts)

    @staticmethod
    def _invocation(a: argparse.Action) -> str:
        if not a.option_strings:
            return f"[flag]{ui.esc(a.metavar or a.dest)}[/]"
        flags = ", ".join(f"[flag]{f}[/]" for f in a.option_strings)
        if a.nargs == 0:
            return flags
        mv = a.metavar or ("{" + ",".join(map(str, a.choices)) + "}" if a.choices else a.dest.upper())
        return f"{flags} [metavar]{ui.esc(mv)}[/]"

    @staticmethod
    def _describe(a: argparse.Action) -> str:
        text = ui.esc(a.help or "")
        if not a.option_strings and a.choices:
            text += f" [muted]({ui.esc(' | '.join(map(str, a.choices)))})[/]"
        if a.option_strings and a.default not in (None, False, argparse.SUPPRESS) and a.nargs != 0:
            text += f" [muted](default: {ui.esc(a.default)})[/]"
        return text

    def _section(self, title: str, rows: list[tuple[str, str]]):
        from rich.console import Group
        from rich.padding import Padding
        from rich.table import Table
        from rich.text import Text

        grid = Table.grid(padding=(0, 3))
        grid.add_column(no_wrap=True)
        grid.add_column()
        for left, right in rows:
            grid.add_row(left, right)
        return Group(Text(title, style="heading"), Padding(grid, (0, 0, 1, 2), expand=False))

    def _render(self):
        from rich.console import Group
        from rich.text import Text

        out: list = [Text("")]
        if self.tagline:  # the root command
            head = Text.from_markup(f"[brand]{ui.esc(self.prog)}[/]  {ui.esc(self.tagline)}")
            if self.version:
                head.append(f"  {self.version}", style="muted")
            out += [head, Text("")]
        else:
            out += [Text.from_markup(f"[brand]{ui.esc(self.prog)}[/]")]
            if self.description:
                out += [Text(self.description)]
            out += [Text("")]

        out.append(Text.from_markup(f"[heading]Usage[/]  {self._usage_line()}"))
        out.append(Text(""))

        groups: dict[str, list[tuple[str, str]]] = {}
        for name, (p, help_) in self.visible_subcommands().items():
            groups.setdefault(p.meta.group, []).append((f"[cmd]{name}[/]", ui.esc(help_)))
        for title, rows in groups.items():
            out.append(self._section(title, rows))

        positionals = [a for a in self._positionals._group_actions if not isinstance(a, argparse._SubParsersAction)]
        if positionals:
            out.append(self._section("Arguments", [(self._invocation(a), self._describe(a)) for a in positionals]))
        options = [a for a in self._actions if a.option_strings and a.help != argparse.SUPPRESS]
        options.sort(key=lambda a: a.dest == "help")  # --help last
        if options:
            out.append(self._section("Options", [(self._invocation(a), self._describe(a)) for a in options]))

        if self.meta.examples:
            out.append(self._section("Examples", [(f"[muted]$[/] {ui.esc(c)}", f"[muted]{ui.esc(d)}[/]")
                                                  for c, d in self.meta.examples]))
        if self.epilog:
            out += [Text.from_markup(self.epilog), Text("")]
        if self.subcommands():
            out += [Text.from_markup(f"Run {ui.cmd(self.prog + ' <command> --help')} for details on a command."),
                    Text("")]
        return Group(*out)


def command(sub: argparse._SubParsersAction, name: str, help: str, *, group: str, description: str | None = None,
            examples: list[tuple[str, str]] | None = None, hidden: bool = False) -> CrunchParser:
    """Add a sub-command with its presentation metadata."""
    p: CrunchParser = sub.add_parser(name, help=help, description=description or help)
    p.meta.group = group
    p.meta.examples = examples or []
    p.meta.hidden = hidden
    return p


def add_version(parser: CrunchParser, version: str) -> None:
    parser.version = version
    parser.add_argument("-V", "--version", action="version", version=f"crunch {version}",
                        help="Show the version and exit")
