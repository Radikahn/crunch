"""Read-only gateway client for `crunch watch` (routes and shapes: docs/observability.md)."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Any

import httpx

from ..config import Config


def parse_sse(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Turn SSE lines into (event, data) pairs. Comments (`: ping`) are skipped; multi-line data is joined."""
    event, data = "message", []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    if data:
        yield event, "\n".join(data)


class GatewayError(Exception):
    pass


class GatewayClient:
    def __init__(self, cfg: Config, http: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.http = http or httpx.AsyncClient(
            base_url=cfg.url, headers={"Authorization": f"Bearer {cfg.key}"}, timeout=httpx.Timeout(30, connect=10))

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _get(self, path: str, **params: Any) -> httpx.Response:
        r = await self.http.get(path, params={k: v for k, v in params.items() if v is not None})
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise GatewayError(f"{r.status_code}: {detail}")
        return r

    async def me(self) -> dict:
        return (await self._get("/v1/me")).json()

    async def threads(self, all: bool = False) -> list[dict]:
        return (await self._get("/v1/threads", all="true" if all else None)).json()["threads"]

    async def thread(self, sid: str) -> dict:
        return (await self._get(f"/v1/threads/{sid}")).json()

    async def diff(self, sid: str) -> str:
        return (await self._get(f"/v1/threads/{sid}/diff")).text

    async def trace(self, job_id: str, since: int = 0) -> dict:
        return (await self._get(f"/v1/jobs/{job_id}/trace", since=since)).json()

    async def stream(self, job_id: str, since: int = 0, retry_seconds: float = 2.0) -> AsyncIterator[tuple[str, dict]]:
        """Yield ("entry", TraceEntry) / ("job", JobSummary) / ("end", {}) forever, reconnecting after errors."""
        cursor = since
        while True:
            try:
                async with self.http.stream("GET", f"/v1/jobs/{job_id}/stream", params={"since": cursor},
                                            timeout=httpx.Timeout(None, connect=10)) as r:
                    if r.status_code == 404:
                        yield "end", {}
                        return
                    if r.status_code >= 400:
                        raise GatewayError(f"stream {r.status_code}")
                    buf: list[str] = []
                    async for line in r.aiter_lines():
                        buf.append(line)
                        if line:
                            continue
                        for event, data in parse_sse(buf):
                            payload = json.loads(data) if data else {}
                            if event == "entry":
                                cursor = payload["seq"] + 1
                            yield event, payload
                            if event == "end":
                                return
                        buf = []
            except (httpx.HTTPError, GatewayError):
                pass
            await asyncio.sleep(retry_seconds)
