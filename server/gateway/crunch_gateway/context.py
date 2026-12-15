"""Context collected from the engineer's machine into the session sandbox's /context while the session is hot.

- The bridge pushes roots (`PUT .../context/{root}`) and long-polls for the model's `request_context` calls.
- A session is hot while a job is active or it was used within IDLE_SECONDS. When it goes cold the reaper deletes
  /context and resets the state here, so the bridge starts over.
- Nothing here calls `session.touch()`: the bridge's polling must not keep a session hot.
- State is keyed by container id (one per session) and every endpoint resolves the session through
  `Store.session(user, id)`, so other users get 404.
"""

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .auth import current_user
from .store import ACTIVE_STATES, NotFound, Session, Store, new_id

log = logging.getLogger("crunch.context")

IDLE_SECONDS = int(os.environ.get("CRUNCH_CONTEXT_IDLE_SECONDS", "900"))
MAX_UPLOAD_BYTES = int(os.environ.get("CRUNCH_MAX_CONTEXT_UPLOAD_BYTES", str(512 * 1024 * 1024)))
REQUEST_WAIT_SECONDS = float(os.environ.get("CRUNCH_CONTEXT_REQUEST_WAIT_SECONDS", "90"))
BRIDGE_ONLINE_SECONDS = 60
MAX_POLL_SECONDS = 60
ROOT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")


@dataclass
class ContextRequest:
    id: str
    paths: list[str]
    symbols: list[str]
    query: str
    reason: str
    delivered: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)
    result: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "paths": self.paths, "symbols": self.symbols, "query": self.query,
                "reason": self.reason}


@dataclass
class ContextState:
    container_id: str
    generation: int = 1
    roots: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: dict[str, ContextRequest] = field(default_factory=dict)
    used: bool = False                 # /context may hold data (uploads or a workspace index)
    last_poll: float = 0.0
    pollers: int = 0
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def notify(self) -> None:
        self.wake.set()
        self.wake = asyncio.Event()

    def undelivered(self) -> list[ContextRequest]:
        return [r for r in self.requests.values() if not r.delivered]

    def reset(self) -> None:
        """After /context was wiped: forget roots, fail pending requests, start a new generation."""
        self.roots = {}
        self.used = False
        self.last_poll = 0.0           # the bridge stops polling when cold; don't count it online until it's back
        self.generation += 1
        for r in self.requests.values():
            r.result = {"error": "session went cold"}
            r.done.set()
        self.requests = {}
        self.notify()


class ContextRegistry:
    def __init__(self) -> None:
        self._states: dict[str, ContextState] = {}

    def get(self, container_id: str) -> ContextState:
        st = self._states.get(container_id)
        if st is None:
            st = self._states[container_id] = ContextState(container_id)
        return st

    def peek(self, container_id: str) -> ContextState | None:
        return self._states.get(container_id)

    def drop(self, container_id: str) -> None:
        st = self._states.pop(container_id, None)
        if st:
            st.reset()

    def container_ids(self) -> list[str]:
        return list(self._states)

    def mark_used(self, container_id: str) -> None:
        self.get(container_id).used = True

    def bridge_online(self, container_id: str) -> bool:
        st = self._states.get(container_id)
        return bool(st) and (st.pollers > 0 or time.time() - st.last_poll < BRIDGE_ONLINE_SECONDS)

    async def request(self, container_id: str, paths: list[str], symbols: list[str], query: str, reason: str,
                      timeout: float | None = None) -> dict[str, Any] | None:
        """Relay a request to the bridge and wait for its answer. None when the bridge is offline or too slow."""
        if not self.bridge_online(container_id):
            return None
        st = self.get(container_id)
        req = ContextRequest(new_id(), paths, symbols, query, reason)
        st.requests[req.id] = req
        st.used = True
        st.notify()
        try:
            await asyncio.wait_for(req.done.wait(), REQUEST_WAIT_SECONDS if timeout is None else timeout)
        except TimeoutError:
            return None
        finally:
            st.requests.pop(req.id, None)
        return req.result


REGISTRY = ContextRegistry()


def is_hot(store: Store, sess: Session, now: float | None = None) -> bool:
    if any(j.state in ACTIVE_STATES for j in store.jobs_in_session(sess.id)):
        return True
    return (now or time.time()) - sess.last_used < IDLE_SECONDS


async def reap(app: Any) -> None:
    """Wipe /context of cold sessions and forget state of sessions that no longer exist."""
    store: Store = app.state.store
    registry = REGISTRY
    now = time.time()
    live = set()
    for sess in store.all_sessions():
        live.add(sess.container_id)
        st = registry.peek(sess.container_id)
        if st is None or not (st.roots or st.requests or st.used) or is_hot(store, sess, now):
            continue
        async with st.lock:
            log.info("context of session %s of %s went cold; clearing", sess.id, sess.owner)
            await app.state.sandboxes.clear_context(sess.container_id)
            st.reset()
    for cid in registry.container_ids():
        if cid not in live:
            registry.drop(cid)


# ---- endpoints ------------------------------------------------------------------

router = APIRouter()


class RequestResult(BaseModel):
    files: list[str] = []
    denied: list[str] = []
    missing: list[str] = []
    note: str = ""


def _session(request: Request, user: str, session_id: str) -> tuple[Store, Session]:
    store: Store = request.app.state.store
    return store, store.session(user, session_id)


@router.get("/v1/sessions/{session_id}/context")
async def context_status(session_id: str, request: Request, user: str = Depends(current_user)):
    store, sess = _session(request, user, session_id)
    st = REGISTRY.get(sess.container_id)
    now = time.time()
    return {
        "hot": is_hot(store, sess, now),
        "generation": st.generation,
        "roots": st.roots,
        "bridge_online": REGISTRY.bridge_online(sess.container_id),
        "idle_seconds": int(now - sess.last_used),
        "idle_limit_seconds": IDLE_SECONDS,
    }


@router.put("/v1/sessions/{session_id}/context/{root}")
async def put_context(session_id: str, root: str, request: Request, digest: str = "", mode: str = "replace",
                      user: str = Depends(current_user)):
    """Body: a tar(.gz) whose members land under /context/<root>. mode=replace starts the root over."""
    store, sess = _session(request, user, session_id)
    if not ROOT_NAME.match(root):
        raise HTTPException(400, "invalid root name")
    if mode not in ("replace", "merge"):
        raise HTTPException(400, "mode must be replace or merge")
    if not is_hot(store, sess):
        raise HTTPException(409, "session is cold")
    body = await request.body()
    if len(body) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "upload too large")
    sandboxes = request.app.state.sandboxes
    st = REGISTRY.get(sess.container_id)
    async with st.lock:
        files = await sandboxes.put_context(sess.container_id, root, body, replace=mode == "replace")
        prev = st.roots.get(root)
        if mode == "merge" and prev:
            files += prev.get("files", 0)
        st.roots[root] = {"digest": digest, "files": files}
        st.used = True
        await sandboxes.index_context(sess.container_id, root)
    return {"root": root, "files": files, "generation": st.generation}


@router.get("/v1/sessions/{session_id}/context/requests")
async def poll_requests(session_id: str, request: Request, wait: float = 25, user: str = Depends(current_user)):
    """Long-poll for the model's requests that the bridge has not seen yet. Returns early when the session is cold."""
    store, sess = _session(request, user, session_id)
    st = REGISTRY.get(sess.container_id)
    deadline = time.monotonic() + min(max(wait, 0), MAX_POLL_SECONDS)
    st.pollers += 1
    st.last_poll = time.time()
    try:
        while True:
            hot = is_hot(store, sess)
            pending = st.undelivered()
            remaining = deadline - time.monotonic()
            if pending or not hot or remaining <= 0:
                break
            try:
                # Re-check hotness now and then, even without new requests.
                await asyncio.wait_for(st.wake.wait(), min(remaining, 5))
            except TimeoutError:
                pass
    finally:
        st.pollers -= 1
        st.last_poll = time.time()
    for r in pending:
        r.delivered = True
    return {"hot": hot, "generation": st.generation, "requests": [r.public() for r in pending]}


@router.post("/v1/sessions/{session_id}/context/requests/{request_id}")
async def answer_request(session_id: str, request_id: str, body: RequestResult, request: Request,
                         user: str = Depends(current_user)):
    _, sess = _session(request, user, session_id)
    st = REGISTRY.peek(sess.container_id)
    req = st.requests.get(request_id) if st else None
    if req is None:
        raise NotFound("request")
    req.result = body.model_dump()
    req.done.set()
    return {"ok": True}
