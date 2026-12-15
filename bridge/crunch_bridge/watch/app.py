"""The `crunch watch` TUI: threads on the left, the focused job's live timeline in the middle, metrics on the right."""

from typing import Any

from rich.syntax import Syntax
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Footer, Input, Label, ListItem, ListView, Sparkline, Static

from ..fmt import compact_number
from .client import GatewayClient, GatewayError
from .render import ACCENT, metrics_table, render_entry, state_text

ACTIVE = {"planning", "coding", "awaiting_approval"}


def _basename(label: str) -> str:
    return label.rstrip("/").rsplit("/", 1)[-1] or label


class ThreadItem(ListItem):
    def __init__(self, thread: dict, show_owner: bool, here: bool):
        super().__init__()
        self.thread = thread
        self.show_owner = show_owner
        self.here = here

    def compose(self) -> ComposeResult:
        t = self.thread
        top = Text.assemble(("● " if self.here else "  ", ACCENT), (_basename(t.get("label", "")), "bold"))
        sub = Text("  ")
        if self.show_owner:
            sub.append(f"{t.get('owner')} · ", style="dim")
        sub.append_text(state_text(str(t.get("state"))))
        sub.append(f" · {compact_number((t.get('usage') or {}).get('total_tokens', 0))} tok", style="dim")
        yield Label(top)
        yield Label(sub)


class DiffScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q,d", "app.pop_screen", "Close")]
    DEFAULT_CSS = """
    DiffScreen { align: center middle; }
    DiffScreen > VerticalScroll { width: 90%; height: 90%; border: round $accent; background: $surface; padding: 0 1; }
    """

    def __init__(self, title: str, diff: str):
        super().__init__()
        self.title_text, self.diff = title, diff

    def compose(self) -> ComposeResult:
        with VerticalScroll() as v:
            v.border_title = self.title_text
            yield Static(Syntax(self.diff or "No changes yet.", "diff", word_wrap=False, background_color="default"))


class WatchApp(App):
    TITLE = "crunch watch"
    CSS = """
    Screen { layout: vertical; }
    #header { height: 1; padding: 0 1; background: $panel; }
    #body { height: 1fr; }
    #left { width: 36; border-right: solid $panel-lighten-2; }
    #filter { margin: 0 1; }
    #threads { height: 1fr; }
    #threads > ListItem { padding: 0 1; height: 2; }
    #timeline { width: 1fr; padding: 0 1; }
    #timeline > Static { margin-bottom: 1; }
    #right { width: 38; border-left: solid $panel-lighten-2; padding: 0 1; }
    #spark-label { margin-top: 1; color: $text-muted; }
    #spark { height: 3; }
    #spark > .sparkline--max-color { color: #e0558f; }
    #spark > .sparkline--min-color { color: #6b2a45; }
    .empty { color: $text-muted; padding: 2 2; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("j", "next_job", "Next job"),
        Binding("a", "toggle_all", "All users"),
        Binding("space", "toggle_follow", "Pause"),
        Binding("e", "toggle_expand", "Expand output"),
        Binding("d", "show_diff", "Diff"),
        Binding("slash", "focus_filter", "Filter", key_display="/"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, client: GatewayClient, me: dict, *, all_users: bool = False, select: str | None = None,
                 here: str | None = None, poll_seconds: float = 5.0):
        super().__init__()
        self.client = client
        self.me = me
        self.all_users = all_users and bool(me.get("admin"))
        self.want = select          # session id to select first
        self.here = here            # current worktree label, marked with ●
        self.poll_seconds = poll_seconds
        self.threads: list[dict] = []
        self.thread: dict | None = None
        self.job_id: str | None = None
        self.job: dict | None = None
        self.entries: list[dict] = []
        self.results: dict[str, dict] = {}
        self.call_widgets: dict[str, tuple[Static, dict]] = {}
        self.follow = True
        self.picked_job = False     # the user chose an older job with `j`; don't jump to newer ones
        self.expanded = False
        self.filter = ""

    # ---- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(id="header")
        with Horizontal(id="body"):
            with Vertical(id="left"):
                yield Input(placeholder="/ filter threads", id="filter")
                yield ListView(id="threads")
            yield VerticalScroll(id="timeline")
            with Vertical(id="right"):
                yield Static(id="metrics")
                yield Label("Output tokens per turn", id="spark-label")
                yield Sparkline([], id="spark")
        yield Footer()

    def on_mount(self) -> None:
        self._header()
        self.query_one("#metrics", Static).update(metrics_table(None))
        self.query_one("#threads", ListView).focus()  # so single-key shortcuts work right away
        self.refresh_threads()
        self.set_interval(self.poll_seconds, self.refresh_threads)

    def _header(self) -> None:
        h = Text.assemble(("crunch watch", f"bold {ACCENT}"), ("  ·  ", "dim"), (self.me.get("user", "?"), "bold"))
        if self.me.get("admin"):
            h.append("  admin", style=ACCENT)
        h.append(f"  ·  {'all users' if self.all_users else 'my threads'}", style="dim")
        h.append(f"  ·  {self.client.cfg.url}", style="dim")
        if not self.follow:
            h.append("  ·  paused", style="yellow")
        self.query_one("#header", Static).update(h)

    # ---- thread list ------------------------------------------------------

    @work(exclusive=True, group="threads")
    async def refresh_threads(self) -> None:
        try:
            self.threads = await self.client.threads(all=self.all_users)
        except (GatewayError, Exception) as e:  # noqa: BLE001 - keep the TUI alive
            self.notify(f"Couldn't load threads: {e}", severity="error")
            return
        self._drop_closed_thread()
        self._render_threads()

    def _drop_closed_thread(self) -> None:
        """The selected thread is gone from the gateway (closed or reaped): say so and let the list pick another."""
        if not self.thread or any(t["session_id"] == self.thread["session_id"] for t in self.threads):
            return
        self.notify(f"Thread {_basename(self.thread.get('label', ''))} was closed.")
        self.workers.cancel_group(self, "stream")
        self.thread, self.job_id, self.job, self.picked_job = None, None, None, False
        self.entries, self.results, self.call_widgets = [], {}, {}
        self.query_one("#metrics", Static).update(metrics_table(None))
        self.query_one("#spark", Sparkline).data = []

    def _visible_threads(self) -> list[dict]:
        f = self.filter.lower()
        return [t for t in self.threads if not f or f in t.get("label", "").lower() or f in t.get("owner", "").lower()]

    def _render_threads(self) -> None:
        lv = self.query_one("#threads", ListView)
        visible = self._visible_threads()
        current = self.thread["session_id"] if self.thread else self.want
        lv.clear()
        for t in visible:
            lv.append(ThreadItem(t, self.all_users, here=bool(self.here) and t.get("label") == self.here))
        if not visible:
            self._empty("No active threads. Delegate work with crunch_delegate in Claude Code.")
            return
        idx = next((i for i, t in enumerate(visible) if t["session_id"] == current), None)
        if idx is None and self.here:
            idx = next((i for i, t in enumerate(visible) if t.get("label") == self.here), None)
        lv.index = idx if idx is not None else 0
        if self.thread is None or self.want:
            self.want = None
            self._select(visible[lv.index or 0])
        else:  # keep the selected thread's job list fresh (new jobs after a revise, state changes)
            fresh = next((t for t in self.threads if t["session_id"] == self.thread["session_id"]), None)
            if fresh:
                self.thread = fresh
                latest = (fresh.get("jobs") or [{}])[-1].get("job_id")
                if latest and latest != self.job_id and self.follow and not self.picked_job:
                    self._open_job(latest)  # a new job started in this thread (e.g. the next task)

    @on(ListView.Selected, "#threads")
    def _on_select(self, ev: ListView.Selected) -> None:
        if isinstance(ev.item, ThreadItem):
            self._select(ev.item.thread)

    def _select(self, thread: dict) -> None:
        if self.thread and thread["session_id"] == self.thread["session_id"] and self.job_id:
            return
        self.thread = thread
        self.picked_job = False
        jobs = thread.get("jobs") or []
        if not jobs:
            self.job_id, self.job = None, None
            self.query_one("#metrics", Static).update(metrics_table(None))
            self._empty("This thread has no jobs yet.")
            return
        self._open_job(jobs[-1]["job_id"])

    @on(Input.Changed, "#filter")
    def _on_filter(self, ev: Input.Changed) -> None:
        self.filter = ev.value
        self._render_threads()

    @on(Input.Submitted, "#filter")
    def _filter_done(self) -> None:
        self.query_one("#threads", ListView).focus()

    def on_key(self, event) -> None:
        if event.key == "escape" and self.focused is self.query_one("#filter", Input):
            self.query_one("#threads", ListView).focus()
            event.stop()

    # ---- timeline ---------------------------------------------------------

    def _empty(self, message: str) -> None:
        tl = self.query_one("#timeline", VerticalScroll)
        shown = tl.query_children(".empty")
        if len(tl.children) == 1 and shown:  # already showing a placeholder; remounting would flicker every poll
            shown.first(Static).update(message)
            return
        # No id on the placeholder: the removal below is deferred, so an id would clash with the outgoing one.
        tl.remove_children()
        tl.mount(Static(message, classes="empty"))

    def _open_job(self, job_id: str) -> None:
        self.job_id = job_id
        self.job = next((j for j in (self.thread or {}).get("jobs", []) if j.get("job_id") == job_id), None)
        self.entries, self.results, self.call_widgets = [], {}, {}
        self.query_one("#timeline", VerticalScroll).remove_children()
        self.query_one("#metrics", Static).update(metrics_table(self.job))
        self.query_one("#spark", Sparkline).data = []
        self.follow_job(job_id)

    @work(exclusive=True, group="stream")
    async def follow_job(self, job_id: str) -> None:
        try:
            async for event, data in self.client.stream(job_id):
                if job_id != self.job_id:
                    return
                if event == "entry":
                    self.add_entry(data)
                elif event == "job":
                    self.job = data
                    self.query_one("#metrics", Static).update(metrics_table(data))
                elif event == "end":  # the gateway dropped the job, i.e. its thread was closed or reaped
                    self.refresh_threads()  # update the list now instead of at the next poll
                    return
        except Exception as e:  # noqa: BLE001 - a bad event must not take the whole TUI down
            if job_id == self.job_id:
                self.notify(f"Live stream stopped: {e}", severity="error")

    def add_entry(self, e: dict) -> None:
        self.entries.append(e)
        tl = self.query_one("#timeline", VerticalScroll)
        if e.get("kind") == "tool_result":
            cid = e.get("tool_call_id", "")
            self.results[cid] = e
            if cid in self.call_widgets:
                widget, owner = self.call_widgets[cid]
                widget.update(render_entry(owner, self.results, self.expanded))
                self._scroll()
                return
        r = render_entry(e, self.results, self.expanded)
        if r is None:
            return
        widget = Static(r)
        tl.mount(widget)
        if e.get("kind") == "assistant":
            for call in e.get("tool_calls") or []:
                self.call_widgets[call.get("id", "")] = (widget, e)
            spark = [x.get("usage", {}).get("completion_tokens", 0) for x in self.entries if x.get("kind") == "assistant"]
            self.query_one("#spark", Sparkline).data = spark
        self._scroll()

    def _scroll(self) -> None:
        if self.follow:
            self.query_one("#timeline", VerticalScroll).scroll_end(animate=False)

    def _rerender(self) -> None:
        tl = self.query_one("#timeline", VerticalScroll)
        tl.remove_children()
        entries, self.entries, self.call_widgets = self.entries, [], {}
        for e in entries:
            self.add_entry(e)

    # ---- actions ----------------------------------------------------------

    def action_next_job(self) -> None:
        jobs = (self.thread or {}).get("jobs") or []
        if len(jobs) < 2:
            self.notify("This thread has only one job.")
            return
        ids = [j["job_id"] for j in jobs]
        nxt = ids[(ids.index(self.job_id) + 1) % len(ids)] if self.job_id in ids else ids[-1]
        self.picked_job = nxt != ids[-1]
        self._open_job(nxt)
        self.notify(f"Job {ids.index(nxt) + 1} of {len(ids)}")

    def action_toggle_all(self) -> None:
        if not self.me.get("admin"):
            self.notify("Only admins can see other users' threads.", severity="warning")
            return
        self.all_users = not self.all_users
        self._header()
        self.refresh_threads()

    def action_toggle_follow(self) -> None:
        self.follow = not self.follow
        self._header()
        self._scroll()

    def action_toggle_expand(self) -> None:
        self.expanded = not self.expanded
        self._rerender()

    def action_focus_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    def action_refresh(self) -> None:
        self.refresh_threads()

    @work(exclusive=True, group="diff")
    async def action_show_diff(self) -> None:
        if not self.thread:
            return
        try:
            diff = await self.client.diff(self.thread["session_id"])
        except Exception as e:  # noqa: BLE001
            self.notify(f"Couldn't load the diff: {e}", severity="error")
            return
        await self.push_screen(DiffScreen(_basename(self.thread.get("label", "")), diff))

    def get_job(self) -> dict | None:  # for tests
        return self.job

    def state_of(self) -> dict[str, Any]:  # for tests
        return {"threads": len(self.threads), "entries": len(self.entries), "job": self.job_id}
