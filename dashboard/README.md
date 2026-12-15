# crunch dashboard

A web app for watching crunch. Log in with your crunch key (`crk-…`).

- **Engineers** see their own threads live: the local model's messages, tool calls and output, the code diff,
  and token usage with estimated savings. It is the web version of `crunch watch`.
- **Admins** (listed under `admins:` in the gateway's `keys.yaml`) also see every user's threads, plus
  organisation-wide usage, cost and savings, and a per-user breakdown.

| Path | What |
|---|---|
| `api/` | FastAPI backend-for-frontend: login, cookie sessions, proxy to the gateway, serves the built web app |
| `web/` | Vite + React + TanStack Router/Query/Table single-page app |
| `docker-compose.yml` | Runs the dashboard next to the gateway; the `demo` profile adds a demo gateway |

API contract: [`docs/observability.md`](../docs/observability.md).

## Try it locally (no GPU server needed)

```bash
cd dashboard
CRUNCH_URL=http://demo-gateway:8080 docker compose --profile demo up --build
```
Open http://localhost:8090 and log in with a demo key. `crk-demo-alice` is an admin. `crk-demo-bob` and
`crk-demo-carol` are engineers. The demo gateway runs the real gateway code with a scripted model, so
threads keep progressing live, and 30 days of usage history are seeded.

### Without Docker (for development)
```bash
cd server/gateway && uv run uvicorn crunch_gateway.demo:app --port 8080       # demo gateway
cd dashboard/api && uv run uvicorn crunch_dashboard.app:app --port 8090 --reload
cd dashboard/web && npm install && npm run dev                                 # http://localhost:5173, proxies /api to :8090
```

## Run it on the GPU server
The gateway (`server/docker-compose.yml`) publishes `:8080` on the host. The dashboard reaches it via
`host.docker.internal`.
```bash
cd ~/crunch/dashboard
cp .env.example .env          # set DASHBOARD_COOKIE_SECURE=true once it's behind HTTPS
docker compose up -d --build
```
Make someone an admin by adding them to `admins:` in `server/keys.yaml`. This takes effect without a restart.

## Security
- The crunch key is sent once, at login, and stays on the dashboard server. The browser only gets an opaque,
  httpOnly, SameSite=Lax session cookie.
- Every request is proxied with the user's own key, so the gateway enforces who can see what. Engineers get
  404 for other users' threads, and admin routes return 403 for engineers.
- Sessions live in memory, so restarting the dashboard logs everyone out.
- Serve it over HTTPS (a TLS proxy in front) and set `DASHBOARD_COOKIE_SECURE=true`.

## Tests
```bash
cd dashboard/api && uv run pytest -q
cd dashboard/web && npm test
```
