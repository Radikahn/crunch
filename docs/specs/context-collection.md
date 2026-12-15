# Spec: hot-session context collection

## Goal
While a session is **hot**, the engineer's bridge copies as much useful context as it can from the laptop into the
session's sandbox under `/context` (separate from `/workspace`), and the sandbox builds a tree-sitter symbol index over
`/workspace` and `/context`. The local model gets read tools over `/context`, `find_definition` / `find_references`,
and `request_context` to ask the bridge for more. When the session goes **cold**, `/context` is deleted and collection
starts over on the next activity.

## Decisions (agreed with the user)
- **Scope:** allowlisted roots plus a hard denylist for secrets. Default roots: git history (bundle), gitignored
  non-dependency files of the worktree, installed deps (`.venv` site-packages, `node_modules`, Go module dirs),
  sibling git repos of the main checkout (opt-in, `siblings = true`; off by default because it can be every repo in
  e.g. ~/Documents), and extra roots from `~/.config/crunch/config.toml`.
- **Push and pull:** the bridge pushes in the background while hot; the model can also call `request_context`, which
  is relayed to the bridge through the gateway. If the bridge is offline the tool says so immediately.
- **Index:** tree-sitter, built inside the sandbox (`crunch-index`). ctags `symbols` stays as is.
- **Hot/cold:** hot = a job in the session is active (planning/coding) **or** `now - session.last_used <
  CRUNCH_CONTEXT_IDLE_SECONDS` (default 900). Cold = otherwise. On cold, only `/context` (files + index) is deleted and
  the gateway's context state for the session is reset; `/workspace` and the container live on until the existing
  `SESSION_TTL_SECONDS`.
- **Isolation:** `/context` lives in the container's own filesystem. Never under `/opt/runtimes` (the per-user volume)
  and never under `/workspace` (it would end up in the patch). All endpoints go through `Store.session(user, id)` so
  other users get 404. Context state is keyed by container id, which is unique per session.
- **Context endpoints never call `session.touch()`.** Otherwise the bridge's polling would keep the session hot forever.

## Gateway (`server/gateway`)
Keep edits to `app.py`, `agent.py`, `store.py`, `config.py`, `auth.py` minimal (another branch is changing them).

### New module `crunch_gateway/context.py`
- Settings read from env here (not `config.py`): `CRUNCH_CONTEXT_IDLE_SECONDS` (900), `CRUNCH_MAX_CONTEXT_UPLOAD_BYTES`
  (512 MiB), `CRUNCH_CONTEXT_REQUEST_WAIT_SECONDS` (90). `CONTEXT_DIR = "/context"`. Bridge counts as online if it
  polled in the last 60 s or a poll is waiting right now.
- `ROOT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")`; `.index` can never match. Invalid name -> 400.
- `ContextRequest` (id, paths, symbols, query, reason, delivered flag, `done: asyncio.Event`, `result: dict | None`).
- `ContextState` (container_id, `generation: int = 1`, `roots: dict[str, dict]` name -> `{"digest", "files"}`,
  `requests: dict[str, ContextRequest]`, `last_poll: float`, `pollers: int`, an `asyncio.Event` that wakes pollers).
- `ContextRegistry` with `get(cid)` (create if missing), `peek(cid)`, `drop(cid)`, `bridge_online(cid) -> bool`,
  `async request(cid, paths, symbols, query, reason, timeout) -> dict | None` (None when offline or timed out; a
  timed-out request is removed). Module-level `REGISTRY = ContextRegistry()`; always access it as
  `context.REGISTRY` at call time (tests swap it), never `from .context import REGISTRY`.
- `is_hot(store, sess, now) -> bool` as defined above.
- `async reap(app)`: for every session in `app.state.store.all_sessions()` that is cold and whose state has roots or
  requests: `await app.state.sandboxes.clear_context(cid)`, set `roots = {}`, `generation += 1`, resolve pending
  requests with `{"error": "session went cold"}`. Also drop registry states whose container id belongs to no live
  session.
- `router = APIRouter()` with:
  - `GET /v1/sessions/{sid}/context` ->
    `{"hot", "generation", "roots", "bridge_online", "idle_seconds", "idle_limit_seconds"}`.
  - `PUT /v1/sessions/{sid}/context/{root}?digest=<str>&mode=replace|merge` with a tar(.gz) body. 400 bad root/mode,
    413 too large, 409 `"session is cold"`. Calls `sandboxes.put_context(cid, root, body, replace=mode == "replace")`
    (returns file count), records `roots[root] = {"digest": digest, "files": n}` (merge adds to the existing count),
    then `sandboxes.index_context(cid, root)`. Returns `{"root", "files", "generation"}`.
  - `GET /v1/sessions/{sid}/context/requests?wait=<s, max 60>` long-poll. Returns
    `{"hot": bool, "generation": int, "requests": [{"id","paths","symbols","query","reason"}]}` with requests not yet
    delivered (mark them delivered). Returns at once if there are undelivered requests or the session is cold.
  - `POST /v1/sessions/{sid}/context/requests/{rid}` body `{"files": [str], "denied": [str], "missing": [str],
    "note": str}` -> sets result and the done event. Unknown rid -> 404.
- Hooks in `app.py` (only these): `app.include_router(context.router)` after `app = FastAPI(...)`, and
  `await context.reap(app)` inside the `_reap` loop's `try` after the session loop.

### `crunch_gateway/sandbox.py` (DockerSandboxes, new methods)
- `safe_context_relpath(path) -> str`: like `safe_relpath` but relative to `/context` (accepts `/context/...` or a
  relative path; any other absolute path is rejected); rejects empty, `..` escapes and anything under `.index`.
- `async put_context(cid, root, archive: bytes, replace: bool) -> int`: validate every tar member (regular files and
  dirs only, names must be safe relative paths), `rm -rf /context/<root>` if replace, `mkdir -p`, `put_archive`. If
  root is `history` and `repo.bundle` exists, `git clone -q --bare repo.bundle repo.git` (replace an old repo.git).
  Returns the number of regular files.
- `async clear_context(cid)`: `rm -rf /context`.
- `async index_context(cid, root)`: start `crunch-index build --root <root>` detached in the container (`setsid nohup
  ... > /context/.index/<root>.log 2>&1 &`) and return immediately.

### `crunch_gateway/tools.py` new read tools (added to `READ_TOOLS`, so both phases get them)
`list_context(path=".")`, `read_context(path, start_line, end_line)`, `search_context(pattern, path, glob,
ignore_case)` (ripgrep in `/context`, skipping `.index`), `find_definition(symbol, limit=50)` and
`find_references(symbol, limit=200)` (run `crunch-index def|refs`), and `request_context(paths, symbols, query,
reason)` which calls `context.REGISTRY.request(self.cid, ...)` and returns a readable summary: the files added under
`/context/requested/...`, denied and missing items, or a clear "engineer's machine is offline / request timed out; use
what is already in /context" message. `list_context` starts with the roots and file counts from the registry.

### `server/sandbox/bin/crunch-index` (Python, shebang `#!/opt/crunch-index/bin/python`)
- `crunch-index build --root NAME`: index `$CRUNCH_CONTEXT_DIR/NAME` (default `/context`) into
  `$CRUNCH_CONTEXT_DIR/.index/NAME.sqlite`, rebuilt from scratch (write a temp file, then rename).
- `crunch-index def SYMBOL [--limit N]` / `refs SYMBOL [--limit N]`: first refresh
  `.index/workspace.sqlite` incrementally (files from `git ls-files -co --exclude-standard` in `$CRUNCH_WORKSPACE_DIR`,
  default `/workspace`; reparse only files whose mtime changed, drop deleted ones), then query every `*.sqlite` in
  `.index`. Output one line per hit: `<absolute path>:<line>:<col> <kind> <name>` (refs: kind `ref`), workspace hits
  first. Exit 0 with no output when nothing matches.
- Schema: `files(path PRIMARY KEY, mtime)`, `defs(name, kind, path, line, col)`, `refs(name, path, line, col)`,
  indexes on `defs(name)` and `refs(name)`. Lines and columns are 1-based.
- Languages via `tree_sitter_language_pack.get_parser`, chosen by extension (python, javascript, typescript, tsx, go,
  rust, java, ruby, c, cpp, c_sharp/csharp, php, kotlin, swift, scala, lua, bash). Unknown or failing languages are
  skipped silently. Skip files over 2 MB or containing NUL in the first 8 KB.
- Definition = a node with a `name` field whose type is in an explicit set (function/class/method/interface/type
  alias/enum/struct/trait/impl definitions and declarations across those languages, e.g. `function_definition`,
  `class_definition`, `function_declaration`, `method_definition`, `method_declaration`, `class_declaration`,
  `interface_declaration`, `type_alias_declaration`, `enum_declaration`, `struct_item`, `enum_item`, `trait_item`,
  `function_item`, `type_spec`, `module`, `method`, `class`) or whose type ends with `_definition`, `_declaration`,
  `_item` or `_spec`. `kind` = node type. Reference = an identifier-like leaf (`identifier`, `type_identifier`,
  `property_identifier`, `field_identifier`, `constant`, `shorthand_property_identifier`) that is not a definition's
  name node.
- Tests: `server/sandbox/tests/test_crunch_index.py`, run with
  `cd server/sandbox && uv run --no-project --with pytest --with 'tree-sitter-language-pack==0.13.0' pytest -q tests`.

### `server/sandbox/Dockerfile`
Before the big `ENV` block (so `UV_PYTHON_INSTALL_DIR` does not point at the per-user volume), create
`/opt/crunch-index` with uv (`UV_PYTHON_INSTALL_DIR=/opt/crunch-index/python uv venv --python 3.12 /opt/crunch-index`)
and install `tree-sitter` and `tree-sitter-language-pack` into it. Create `/context` in the image.

### `prompts/system.md`
Add a short section: `/context` holds read-only reference material from the engineer's machine (history bundle at
`/context/history/repo.git`, dependencies, sibling repos); it is never part of the patch; use `search_context`,
`read_context`, `find_definition`, `find_references` before guessing; use `request_context` when something is
missing; it can be empty early in a session or after a pause.

## Bridge (`bridge`)
### `crunch_bridge/config.py`
`Config` gains `context: dict` (the `[context]` table of `config.toml`, default `{}`).

### New module `crunch_bridge/context.py`
- `ContextConfig` dataclass: `enabled=True, history=True, ignored=True, deps=True, siblings=False,
  roots: list[str] = [], deny: list[str] = []`; `load_context_config(data: dict) -> ContextConfig`.
- `denied(rel: str, extra: list[str] = ()) -> bool`: True if any path component is in `DENY_DIRS` (`.ssh`, `.aws`,
  `.gnupg`, `.kube`, `.docker`, `.azure`, `.gcloud`, `gcloud`, `.password-store`, `.terraform`, `.git`) or the
  basename matches (case-insensitive fnmatch) a `DENY_GLOBS` entry (`.env`, `.env.*`, `*.env`, `.envrc`, `.netrc`,
  `.npmrc`, `.pypirc`, `.pgpass`, `.git-credentials`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`,
  `*.kdbx`, `*.gpg`, `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `*credentials*`, `*secret*`, `*.tfstate*`,
  `*.tfvars`, `service-account*.json`) or an `extra` glob.
- `Root` dataclass: `name: str`, `kind: str` (`"files"` or `"history"`), `entries: list[tuple[Path, str]]`
  (absolute source path, archive name), `bases: list[Path]`, `repo: Path | None`. `digest() -> str`: sha256 over
  sorted `(arcname, size, mtime_ns)`; for history over `git rev-parse HEAD` + `git show-ref`.
- `collect(worktree: Path, cfg: ContextConfig) -> list[Root]` (names are unique; `slug()` lowercases and maps
  `[^a-z0-9._-]+` to `-`):
  - `history`: kind history, repo = worktree.
  - `ignored`: gitignored files in the worktree (`git ls-files -o -i --exclude-standard`) except paths through
    `node_modules`, `.venv`, `venv`, `site-packages` or a `SKIP_DIRS` cache dir (`__pycache__`, `.mypy_cache`,
    `.pytest_cache`, `.ruff_cache`, `.tox`, `.cache`, `.next`, `.turbo`, `.parcel-cache`).
  - `deps-python-<slug>`: each `.venv`/`venv` dir under the worktree (depth <= 4, not inside `node_modules`/`.git`);
    entries from `lib/python*/site-packages`, arcnames relative to site-packages. Slug = relative parent dir, `root`
    for the worktree itself.
  - `deps-node-<slug>`: each `node_modules` dir (depth <= 4, not nested in another `node_modules`); arcnames relative
    to it.
  - `deps-go`: when `go.mod` exists and `go` is on PATH: `go list -m -f '{{.Path}} {{.Dir}}' all`; arcnames
    `<module path>/<rel>`.
  - `sibling-<slug>`: for every git repo dir next to the **main** checkout (parent of
    `git rev-parse --path-format=absolute --git-common-dir`), except the main checkout and the worktree itself; files
    from `git ls-files -co --exclude-standard`.
  - `extra-<slug>`: each `cfg.roots` path (`~` expanded); git ls-files if it is a repo, else a walk.
  - Every root: skip symlinks, files over `MAX_FILE_BYTES` (2 MiB), files with a `BINARY_EXTS` extension, and denied
    paths (checked on the arcname and on the path relative to the root's base). Skip roots with no entries
    (except history).
- `pack_parts(root: Root, part_bytes: int = PART_BYTES) -> Iterator[bytes]`: tar.gz parts of at most `part_bytes`
  uncompressed (256 MiB); skip files with NUL in the first 8 KB. History: one part with `repo.bundle` from
  `git bundle create <tmp> --all`.
- `Resolved` dataclass `(entries, denied, missing)`; `resolve(req: dict, worktree: Path, roots: list[Root],
  cfg: ContextConfig) -> Resolved`. Allowed bases = worktree + every root's `bases`. `paths`: `~`-expand, relative
  paths are relative to the worktree, globs allowed; a path outside every allowed base goes to `denied` with reason
  "outside allowed roots", a denied path to `denied`, a missing one to `missing`; directories expand to their files
  (cap 5000). `symbols`: `rg -l` (fallback: Python scan of root entries) for definition-like patterns
  (`(def|class|function|func|fn|type|interface|struct|enum|trait|const|let|var)\s+NAME\b`); `query`: fixed-string
  search. Always run rg with `--no-ignore --hidden` (deps live in gitignored dirs) and drop denied hits.
  Cap 200 files per search, files up to `REQUEST_MAX_FILE_BYTES` (10 MiB). Arcnames:
  `<root name or "worktree">/<path relative to base>`.
- `ContextSync(call, cfg, poll_wait=25, rescan_seconds=120)` where `call` is `server._call`:
  - `ensure(worktree, session_id)`: no-op if `cfg.enabled` is false; otherwise start (once per session id, restart if
    the previous task ended) a background task running the pusher and the request server concurrently.
  - `async push_once(worktree, sid) -> bool`: GET status; on 404 or `hot == false` return False. Rescan (in a thread)
    when due or the generation changed. Upload each root whose digest differs from the server's: first part
    `mode=replace`, later parts `mode=merge`, `PUT /v1/sessions/{sid}/context/{name}?digest=..&mode=..`, gzip body.
    Returns True.
  - `async serve_once(worktree, sid) -> bool`: long-poll requests; False on 404 or not hot. For each request:
    resolve in a thread, upload files as root `requested` (`mode=merge`, arcnames as above), POST the result.
  - Both loops stop when their `*_once` returns False; errors are logged to stderr and retried after a pause.
- HTTP call shapes (tests depend on them): status `call("GET", f"/v1/sessions/{sid}/context")`; upload
  `call("PUT", f"/v1/sessions/{sid}/context/{name}", params={"digest": d, "mode": m}, content=part,
  headers={"Content-Type": "application/gzip"})`; poll `call("GET", f"/v1/sessions/{sid}/context/requests",
  params={"wait": poll_wait})`; result `call("POST", f"/v1/sessions/{sid}/context/requests/{rid}", json={...})`.
  A request that resolves to no files skips the upload but still posts its result.
- `server.py`: a lazily built module-level `ContextSync`; call `ensure(root, sid)` in `crunch_delegate`,
  `crunch_revise`, `crunch_exec` and `crunch_wait` (from `jobs.json`) after the session is known. Status codes reach
  the sync through `RuntimeError("crunch server 404: ...")` from `_call`.

## Acceptance
- `cd server/gateway && uv run pytest -q` (incl. `tests/test_context.py`)
- `cd bridge && uv run pytest -q` (incl. `tests/test_context.py`)
- `cd server/sandbox && uv run --no-project --with pytest --with 'tree-sitter-language-pack==0.13.0' pytest -q tests`

## Out of scope
Changing what `/v1/sessions/{id}/sync` uploads; persisting context across cold periods; dashboards.
