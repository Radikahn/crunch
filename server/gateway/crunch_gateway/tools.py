"""Tools the local model can call. All of them act on the caller's own sandbox only."""

import json
import shlex
from typing import Any

from . import context
from .sandbox import CONTEXT_DIR, DockerSandboxes, SandboxError, safe_context_relpath, safe_relpath


def _fn(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


_S = {"type": "string"}
_I = {"type": "integer"}
_B = {"type": "boolean"}
_LIST = {"type": "array", "items": {"type": "string"}}

READ_TOOLS = [
    _fn("list_files", "List project files (respects .gitignore). Optionally limited to a directory.",
        {"path": {**_S, "description": "Directory relative to the project root. Default: root."}}, []),
    _fn("read_file", "Read a text file. Use start_line/end_line for large files.",
        {"path": _S, "start_line": _I, "end_line": _I}, ["path"]),
    _fn("search", "Search file contents with ripgrep (regex). Returns matching lines with line numbers.",
        {"pattern": _S, "path": _S, "glob": {**_S, "description": "e.g. '*.ts'"}, "ignore_case": _B}, ["pattern"]),
    _fn("symbols", "Outline of the classes, functions, methods, types and variables defined in a file or directory.",
        {"path": _S}, ["path"]),
    _fn("check_runtimes", "Show which runtimes/package managers the project asks for and which are already installed.",
        {}, []),
    _fn("install_runtime", "Install a runtime (persisted for future sessions). tool: node, python, bun, go, pnpm, ...; "
        "or set project=true to install everything the project's version files ask for.",
        {"tool": _S, "version": _S, "project": _B}, []),
    _fn("run", "Run a shell command in the project root inside your sandbox (bash). You are free to install "
        "packages, run builds, type checkers, linters or tests here.",
        {"command": _S, "timeout_seconds": {**_I, "description": "Default 300, max 1800."}}, ["command"]),
]

# Reference material collected from the engineer's machine (see context.py). Read-only, never part of the patch.
CONTEXT_TOOLS = [
    _fn("list_context", "List reference files collected from the engineer's machine under /context: git history, "
        "installed dependencies, other repos. Read-only and never part of your patch. Starts with the collected roots.",
        {"path": {**_S, "description": "Directory relative to /context. Default: all."}}, []),
    _fn("read_context", "Read a file under /context (path relative to /context, or absolute /context/...).",
        {"path": _S, "start_line": _I, "end_line": _I}, ["path"]),
    _fn("search_context", "Search /context with ripgrep (regex), e.g. dependency sources or other repos.",
        {"pattern": _S, "path": _S, "glob": {**_S, "description": "e.g. '*.d.ts'"}, "ignore_case": _B}, ["pattern"]),
    _fn("find_definition", "Find where a symbol (function, class, type, method...) is defined, in the project and in "
        "/context, using a tree-sitter index. Project hits come first.",
        {"symbol": _S, "limit": {**_I, "description": "Default 50."}}, ["symbol"]),
    _fn("find_references", "Find where a symbol is used, in the project and in /context. Project hits come first.",
        {"symbol": _S, "limit": {**_I, "description": "Default 200."}}, ["symbol"]),
    _fn("request_context", "Ask the engineer's machine for files that are not in /context yet: paths (relative to the "
        "project root or absolute on their machine; globs allowed), symbols whose definitions you need, or a text "
        "query. Search /context first. Results land under /context/requested/. Secrets and paths outside the "
        "engineer's allowlist are never sent. May take up to a minute and a half.",
        {"paths": _LIST, "symbols": _LIST, "query": _S,
         "reason": {**_S, "description": "Why you need it, in a few words."}}, []),
]
READ_TOOLS += CONTEXT_TOOLS

WRITE_TOOLS = [
    _fn("write_file", "Create or overwrite a file with the full content.", {"path": _S, "content": _S}, ["path", "content"]),
    _fn("edit_file", "Replace an exact string in a file. old_string must match exactly once unless replace_all is true. "
        "Include enough surrounding lines to make it unique.",
        {"path": _S, "old_string": _S, "new_string": _S, "replace_all": _B}, ["path", "old_string", "new_string"]),
    _fn("delete_file", "Delete a file.", {"path": _S}, ["path"]),
]

SUBMIT_PLAN = _fn(
    "submit_plan",
    "Finish the planning phase. Restate the task in your own words and say exactly what you will change. "
    "This pauses you until the planner approves or answers your questions.",
    {
        "understanding": {**_S, "description": "The task restated in your own words."},
        "approach": {**_S, "description": "How you will implement it, step by step."},
        "files_to_change": {**_LIST, "description": "Paths you will create, edit or delete."},
        "questions": {**_LIST, "description": "Ambiguities that block you. Empty if none."},
        "risks": {**_LIST, "description": "Anything that may break or that you are unsure about."},
    },
    ["understanding", "approach", "files_to_change"],
)

FINISH = _fn(
    "finish",
    "Finish the coding phase once all changes are written.",
    {
        "summary": {**_S, "description": "What you changed and why, briefly."},
        "files_changed": _LIST,
        "commands_run": {**_LIST, "description": "Checks you ran (type check, lint, tests) and their outcome."},
        "open_issues": {**_LIST, "description": "Anything incomplete, deviations from the plan, or follow-ups."},
    },
    ["summary"],
)

PLAN_PHASE_TOOLS = READ_TOOLS + [SUBMIT_PLAN]
# Tests-first planning: the model writes the planner's test cases as real tests before submitting its plan.
TESTS_PHASE_TOOLS = READ_TOOLS + WRITE_TOOLS + [SUBMIT_PLAN]
CODE_PHASE_TOOLS = READ_TOOLS + WRITE_TOOLS + [FINISH]


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - limit} chars truncated ...]\n{text[-tail:]}"


class ToolExecutor:
    def __init__(self, sandboxes: DockerSandboxes, container_id: str, output_limit: int):
        self.sb = sandboxes
        self.cid = container_id
        self.limit = output_limit

    async def call(self, name: str, raw_args: str | dict) -> str:
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
        except json.JSONDecodeError as e:
            return f"error: arguments were not valid JSON ({e})"
        handler = getattr(self, f"t_{name}", None)
        if handler is None:
            return f"error: unknown tool {name!r}"
        try:
            return _truncate(await handler(**args), self.limit)
        except TypeError as e:
            return f"error: bad arguments for {name}: {e}"
        except SandboxError as e:
            return f"error: {e}"

    async def _sh(self, cmd: str, timeout: int = 120) -> str:
        r = await self.sb.exec(self.cid, cmd, timeout)
        return r.output if r.exit_code == 0 else f"[exit {r.exit_code}]\n{r.output}"

    async def t_list_files(self, path: str = ".") -> str:
        p = "." if path in ("", ".", "/") else safe_relpath(path)
        out = await self._sh(f"git ls-files -co --exclude-standard -- {shlex.quote(p)} | head -n 3000")
        return out or "(no files)"

    async def t_read_file(self, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
        data = await self.sb.read_file(self.cid, path)
        if b"\0" in data[:8000]:
            return f"{path}: binary file ({len(data)} bytes)"
        lines = data.decode("utf-8", errors="replace").splitlines(keepends=True)
        start = max(1, start_line or 1)
        end = min(len(lines), end_line or len(lines))
        body = "".join(lines[start - 1:end])
        return f"[{path} lines {start}-{end} of {len(lines)}]\n{body}"

    async def t_search(self, pattern: str, path: str = ".", glob: str | None = None, ignore_case: bool = False) -> str:
        p = "." if path in ("", ".", "/") else safe_relpath(path)
        cmd = ["rg", "-n", "--no-heading", "--max-columns=300", "--max-count=50"]
        if ignore_case:
            cmd.append("-i")
        if glob:
            cmd += ["-g", glob]
        cmd += ["-e", pattern, "--", p]
        r = await self.sb.exec(self.cid, " ".join(shlex.quote(c) for c in cmd) + " | head -n 400", 60)
        return r.output or "(no matches)"

    async def t_symbols(self, path: str) -> str:
        p = safe_relpath(path)
        r = await self.sb.exec(
            self.cid,
            f"ctags -R --output-format=json --fields=+nKS -f - {shlex.quote(p)} 2>/dev/null | head -n 1500",
            60,
        )
        rows = []
        for line in r.output.splitlines():
            try:
                t = json.loads(line)
            except json.JSONDecodeError:
                continue
            scope = f"{t['scope']}." if t.get("scope") else ""
            sig = t.get("signature", "")
            rows.append(f"{t.get('path')}:{t.get('line')} {t.get('kind')} {scope}{t.get('name')}{sig}")
        return "\n".join(rows) or "(no symbols found)"

    async def t_check_runtimes(self) -> str:
        return await self._sh("crunch-runtimes", 60)

    async def t_install_runtime(self, tool: str | None = None, version: str | None = None, project: bool = False) -> str:
        if project:
            return await self._sh("crunch-install --project", 1800)
        if not tool:
            return "error: pass tool (and optionally version), or project=true"
        return await self._sh(f"crunch-install {shlex.quote(tool)} {shlex.quote(version or 'latest')}", 1800)

    async def t_run(self, command: str, timeout_seconds: int = 300) -> str:
        r = await self.sb.exec(self.cid, command, max(1, min(int(timeout_seconds), 1800)))
        return f"[exit {r.exit_code}]\n{r.output}"

    async def t_write_file(self, path: str, content: str) -> str:
        if content and not content.endswith("\n") and await self._ends_with_newline(path):
            content += "\n"  # models often drop the final newline; reviewers then spend a turn on it
        await self.sb.write_file(self.cid, path, content.encode())
        return f"wrote {path} ({content.count(chr(10)) + (0 if content.endswith(chr(10)) else 1)} lines)"

    async def _ends_with_newline(self, path: str) -> bool:
        """Whether a file written to `path` should end with a newline: yes for new files, else as it was."""
        try:
            old = await self.sb.read_file(self.cid, path)
        except Exception:  # noqa: BLE001 - a new file
            return True
        return not old or old.endswith(b"\n")

    async def t_edit_file(self, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        text = (await self.sb.read_file(self.cid, path)).decode("utf-8", errors="replace")
        count = text.count(old_string)
        if not old_string or count == 0:
            return f"error: old_string not found in {path}. Re-read the file and copy the text exactly."
        if count > 1 and not replace_all:
            return f"error: old_string matches {count} times in {path}. Add more context or set replace_all."
        had_newline = text.endswith("\n")
        text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
        if had_newline and text and not text.endswith("\n"):
            text += "\n"  # an edit at the end of the file shouldn't drop its final newline
        await self.sb.write_file(self.cid, path, text.encode())
        return f"edited {path} ({count if replace_all else 1} replacement)"

    async def t_delete_file(self, path: str) -> str:
        return await self._sh(f"rm -f -- {shlex.quote(safe_relpath(path))} && echo deleted {shlex.quote(path)}")

    # ---- /context --------------------------------------------------------------

    async def t_list_context(self, path: str = ".") -> str:
        p = "." if path.strip().rstrip("/") in ("", ".", CONTEXT_DIR) else safe_context_relpath(path)
        st = context.REGISTRY.peek(self.cid)
        if st and st.roots:
            head = "roots: " + ", ".join(f"{n} ({r.get('files', 0)} files)" for n, r in sorted(st.roots.items()))
        else:
            head = ("/context is empty so far (collection may still be running, or the session was idle). "
                    "Use request_context to ask for specific files.")
        r = await self.sb.exec(
            self.cid,
            f"cd {CONTEXT_DIR} 2>/dev/null && find {shlex.quote(p)} \\( -name .index -o -name repo.git \\) -prune "
            f"-o -type f -print 2>/dev/null | sed 's|^\\./||' | head -n 3000",
            60,
        )
        return f"{head}\n{r.output}".rstrip() or head

    async def t_read_context(self, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
        rel = safe_context_relpath(path)
        r = await self.sb.exec(self.cid, f"cat -- {shlex.quote(f'{CONTEXT_DIR}/{rel}')}", 60)
        if r.exit_code != 0:
            return f"error: cannot read /context/{rel}: {r.output.strip()}"
        if "\0" in r.output[:8000]:
            return f"/context/{rel}: binary file"
        lines = r.output.splitlines(keepends=True)
        start = max(1, start_line or 1)
        end = min(len(lines), end_line or len(lines))
        return f"[/context/{rel} lines {start}-{end} of {len(lines)}]\n{''.join(lines[start - 1:end])}"

    async def t_search_context(self, pattern: str, path: str = ".", glob: str | None = None,
                               ignore_case: bool = False) -> str:
        p = "." if path.strip().rstrip("/") in ("", ".", CONTEXT_DIR) else safe_context_relpath(path)
        cmd = ["rg", "-n", "--no-heading", "--max-columns=300", "--max-count=20", "--hidden", "--no-ignore",
               "-g", "!.index", "-g", "!repo.git"]
        if ignore_case:
            cmd.append("-i")
        if glob:
            cmd += ["-g", glob]
        cmd += ["-e", pattern, "--", p]
        r = await self.sb.exec(self.cid, f"cd {CONTEXT_DIR} && " + " ".join(shlex.quote(c) for c in cmd) + " | head -n 400", 60)
        return r.output or "(no matches)"

    async def _index_query(self, what: str, symbol: str, limit: int) -> str:
        context.REGISTRY.mark_used(self.cid)       # the workspace index lives in /context/.index
        r = await self.sb.exec(
            self.cid, f"crunch-index {what} {shlex.quote(symbol)} --limit {max(1, min(int(limit), 2000))}", 300)
        if r.exit_code != 0:
            return f"[exit {r.exit_code}]\n{r.output}"
        return r.output or f"(no {'definitions' if what == 'def' else 'references'} of {symbol!r} found)"

    async def t_find_definition(self, symbol: str, limit: int = 50) -> str:
        return await self._index_query("def", symbol, limit)

    async def t_find_references(self, symbol: str, limit: int = 200) -> str:
        return await self._index_query("refs", symbol, limit)

    async def t_request_context(self, paths: list[str] | None = None, symbols: list[str] | None = None,
                                query: str = "", reason: str = "") -> str:
        paths = [str(p) for p in paths or [] if str(p).strip()]
        symbols = [str(s) for s in symbols or [] if str(s).strip()]
        if not (paths or symbols or query):
            return "error: pass paths, symbols or query"
        registry = context.REGISTRY
        if not registry.bridge_online(self.cid):
            return ("The engineer's machine is offline (their Claude Code is not open), so nothing new can be "
                    "collected. Use what is already in /context: list_context, search_context, find_definition.")
        result = await registry.request(self.cid, paths, symbols, query, reason)
        if result is None:
            return "The request timed out. Use what is already in /context, or continue without it."
        if result.get("error"):
            return f"request failed: {result['error']}"
        files = result.get("files") or []
        lines = ([f"added {len(files)} files under /context/requested/:"] + [f"  /context/requested/{f}" for f in files]
                 if files else ["no files were added"])
        for key in ("denied", "missing"):
            if result.get(key):
                lines += [f"{key}:"] + [f"  - {x}" for x in result[key]]
        if result.get("note"):
            lines.append(f"note: {result['note']}")
        return "\n".join(lines)
