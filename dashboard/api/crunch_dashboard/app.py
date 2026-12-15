"""Backend-for-frontend for the crunch dashboard.

Users log in with their crunch key. The key is checked against the gateway and kept server-side; the browser
gets an httpOnly cookie. Every /api route proxies to the gateway with the user's own key, so the gateway's
owner/admin rules apply unchanged.
"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from .config import Settings
from .sessions import Session, SessionStore

COOKIE = "crunch_dash"
FORWARDED_PARAMS = ("all", "days", "user", "since", "limit", "path")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s: Settings = getattr(app.state, "settings", None) or Settings()
    app.state.settings = s
    app.state.sessions = SessionStore(s.session_ttl_seconds)
    own_client = getattr(app.state, "gateway", None) is None
    if own_client:
        app.state.gateway = httpx.AsyncClient(base_url=s.crunch_url, timeout=httpx.Timeout(30, connect=5))
    yield
    if own_client:
        await app.state.gateway.aclose()
        del app.state.gateway


app = FastAPI(title="crunch dashboard", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def gw(request: Request) -> httpx.AsyncClient:
    return request.app.state.gateway


def session(request: Request) -> Session:
    s = request.app.state.sessions.get(request.cookies.get(COOKIE))
    if s is None:
        raise HTTPException(401, "not logged in")
    return s


def _auth(s: Session) -> dict[str, str]:
    return {"Authorization": f"Bearer {s.key}"}


def _params(request: Request) -> dict[str, str]:
    return {k: v for k, v in request.query_params.items() if k in FORWARDED_PARAMS}


def _expire(request: Request) -> None:
    request.app.state.sessions.delete(request.cookies.get(COOKIE))


async def proxy(request: Request, s: Session, path: str) -> Response:
    try:
        r = await gw(request).get(path, headers=_auth(s), params=_params(request))
    except httpx.HTTPError:
        raise HTTPException(502, "crunch gateway unreachable")
    if r.status_code == 401:
        _expire(request)
        raise HTTPException(401, "session expired")
    ctype = r.headers.get("content-type", "")
    if ctype.startswith("application/json"):
        return JSONResponse(r.json(), status_code=r.status_code)
    return Response(r.content, status_code=r.status_code, media_type=ctype.split(";")[0] or "text/plain")


# ---- auth -------------------------------------------------------------------

class Login(BaseModel):
    key: str = Field(min_length=1, max_length=512)


@app.post("/api/login")
async def login(body: Login, request: Request):
    key = body.key.strip()
    try:
        r = await gw(request).get("/v1/me", headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError:
        raise HTTPException(502, "crunch gateway unreachable")
    if r.status_code == 401:
        raise HTTPException(401, "invalid key")
    if r.status_code != 200:
        raise HTTPException(502, f"gateway returned {r.status_code}")
    me = r.json()
    user, admin = me["user"], bool(me.get("admin"))
    st = request.app.state
    _expire(request)
    token = st.sessions.create(key, user, admin)
    resp = JSONResponse({"user": user, "admin": admin})
    resp.set_cookie(COOKIE, token, max_age=st.settings.session_ttl_seconds, httponly=True,
                    samesite="lax", secure=st.settings.cookie_secure, path="/")
    return resp


@app.post("/api/logout")
async def logout(request: Request):
    _expire(request)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@app.get("/api/me")
async def me(s: Session = Depends(session)):
    return {"user": s.user, "admin": s.admin}


@app.get("/api/health")
async def health(request: Request):
    try:
        gateway: Any = (await gw(request).get("/health", timeout=5)).json()
    except (httpx.HTTPError, ValueError):
        gateway = "down"
    return {"dashboard": "ok", "gateway": gateway}


# ---- proxied reads ----------------------------------------------------------

@app.get("/api/threads")
async def threads(request: Request, s: Session = Depends(session)):
    return await proxy(request, s, "/v1/threads")


@app.get("/api/threads/{sid}")
async def thread(sid: str, request: Request, s: Session = Depends(session)):
    return await proxy(request, s, f"/v1/threads/{sid}")


@app.get("/api/threads/{sid}/diff")
async def diff(sid: str, request: Request, s: Session = Depends(session)):
    return await proxy(request, s, f"/v1/threads/{sid}/diff")


@app.get("/api/threads/{sid}/file")
async def file(sid: str, request: Request, s: Session = Depends(session)):
    return await proxy(request, s, f"/v1/threads/{sid}/file")


@app.get("/api/jobs/{job_id}/trace")
async def trace(job_id: str, request: Request, s: Session = Depends(session)):
    return await proxy(request, s, f"/v1/jobs/{job_id}/trace")


@app.get("/api/jobs/{job_id}/stream")
async def stream(job_id: str, request: Request, s: Session = Depends(session)):
    client = gw(request)
    req = client.build_request("GET", f"/v1/jobs/{job_id}/stream", headers=_auth(s), params=_params(request),
                               timeout=httpx.Timeout(None, connect=5))
    try:
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError:
        raise HTTPException(502, "crunch gateway unreachable")
    if upstream.status_code != 200:
        await upstream.aread()
        await upstream.aclose()
        if upstream.status_code == 401:
            _expire(request)
        raise HTTPException(upstream.status_code, upstream.text[:500] or "stream failed")
    return StreamingResponse(_relay(upstream), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                             background=BackgroundTask(upstream.aclose))


async def _relay(upstream: httpx.Response):
    """Pass the gateway's SSE through. If the gateway drops it mid-stream (restart, crash), end the response
    cleanly instead of erroring out; the browser reconnects with `since` and resumes where it left off."""
    try:
        async for chunk in upstream.aiter_bytes():
            yield chunk
    except httpx.HTTPError:
        pass
    finally:
        await upstream.aclose()


@app.get("/api/usage")
async def usage(request: Request, s: Session = Depends(session)):
    return await proxy(request, s, "/v1/usage")


@app.get("/api/admin/usage")
async def admin_usage(request: Request, s: Session = Depends(session)):
    return await proxy(request, s, "/v1/admin/usage")


@app.get("/api/admin/overview")
async def admin_overview(request: Request, s: Session = Depends(session)):
    return await proxy(request, s, "/v1/admin/overview")


@app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def api_not_found(rest: str):
    raise HTTPException(404, "not found")


# ---- web app ----------------------------------------------------------------

@app.get("/{path:path}", include_in_schema=False)
async def spa(path: str, request: Request):
    root: Path = request.app.state.settings.static_dir.resolve()
    if not (root / "index.html").is_file():
        raise HTTPException(404, "web app not built")
    target = (root / path).resolve()
    if path and target.is_file() and target.is_relative_to(root):
        cache = "public, max-age=31536000, immutable" if path.startswith("assets/") else "no-cache"
        return FileResponse(target, headers={"Cache-Control": cache})
    return FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})
