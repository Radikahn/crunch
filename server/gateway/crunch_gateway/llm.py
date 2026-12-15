import asyncio
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx

from .auth import cache_salt
from .config import Settings


class FairQueue:
    """One shared pool of GPU slots. Waiting users are served round-robin, so one busy user can't starve the rest.

    `capacity` is the total number of requests in flight on the GPU; `per_user` caps any single user's share.
    """

    def __init__(self, capacity: int, per_user: int):
        self.capacity = max(1, capacity)
        self.per_user = max(1, per_user)
        self._running: dict[str, int] = {}
        self._waiting: "OrderedDict[str, deque[asyncio.Future[None]]]" = OrderedDict()
        self._last_served: dict[str, int] = {}
        self._tick = 0

    def _grant(self, user: str) -> None:
        self._running[user] = self._running.get(user, 0) + 1
        self._tick += 1
        self._last_served[user] = self._tick

    @property
    def in_flight(self) -> int:
        return sum(self._running.values())

    def queued(self) -> int:
        return sum(len(q) for q in self._waiting.values())

    def position(self, user: str) -> int:
        return len(self._waiting.get(user, ()))

    def _can_run(self, user: str) -> bool:
        return self.in_flight < self.capacity and self._running.get(user, 0) < self.per_user

    def _dispatch(self) -> None:
        # The waiting user served least recently goes next, so a user with a backlog can't starve newcomers.
        while self.in_flight < self.capacity:
            for user in list(self._waiting):
                q = self._waiting[user]
                while q and q[0].done():  # cancelled waiters
                    q.popleft()
                if not q:
                    del self._waiting[user]
            eligible = [u for u in self._waiting if self._running.get(u, 0) < self.per_user]
            if not eligible:
                return
            user = min(eligible, key=lambda u: self._last_served.get(u, 0))
            q = self._waiting[user]
            self._grant(user)
            q.popleft().set_result(None)
            if not q:
                del self._waiting[user]

    def _release(self, user: str) -> None:
        self._running[user] -= 1
        if not self._running[user]:
            del self._running[user]
        self._dispatch()

    @asynccontextmanager
    async def slot(self, user: str):
        if not self._waiting and self._can_run(user):
            self._grant(user)
        else:
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._waiting.setdefault(user, deque()).append(fut)
            self._dispatch()
            try:
                await fut
            except asyncio.CancelledError:
                if fut.done() and not fut.cancelled():
                    self._release(user)  # granted just as we were cancelled
                raise
        try:
            yield
        finally:
            self._release(user)


class LLMClient:
    """All traffic to vLLM goes through here, so per-user salting and fairness can't be skipped."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._http = httpx.AsyncClient(base_url=settings.vllm_url, timeout=httpx.Timeout(900, connect=10))
        self.queue = FairQueue(settings.max_llm_concurrency, settings.max_llm_concurrency_per_user)

    def _prepare(self, user: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = dict(payload)
        body["model"] = self.settings.served_model
        body["cache_salt"] = cache_salt(self.settings.cache_salt_secret, user)
        body.pop("user", None)
        return body

    async def chat(self, user: str, payload: dict[str, Any]) -> dict[str, Any]:
        async with self.queue.slot(user):
            resp = await self._http.post("/v1/chat/completions", json=self._prepare(user, payload))
        resp.raise_for_status()
        return resp.json()

    async def chat_stream(self, user: str, payload: dict[str, Any]) -> AsyncIterator[bytes]:
        async with self.queue.slot(user):
            async with self._http.stream("POST", "/v1/chat/completions", json=self._prepare(user, payload)) as resp:
                resp.raise_for_status()
                async for chunk in resp.aiter_raw():
                    yield chunk

    async def models(self) -> dict[str, Any]:
        resp = await self._http.get("/v1/models")
        resp.raise_for_status()
        return resp.json()

    async def healthy(self) -> bool:
        try:
            return (await self._http.get("/health", timeout=5)).status_code == 200
        except httpx.HTTPError:
            return False

    async def aclose(self) -> None:
        await self._http.aclose()
