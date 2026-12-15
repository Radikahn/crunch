# Build context: dashboard/
FROM node:22-alpine AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY api/pyproject.toml api/uv.lock ./
COPY api/crunch_dashboard ./crunch_dashboard
RUN uv pip install --system --no-cache .
COPY --from=web /web/dist /app/static
ENV DASHBOARD_STATIC_DIR=/app/static
EXPOSE 8090
USER nobody
CMD ["uvicorn", "crunch_dashboard.app:app", "--host", "0.0.0.0", "--port", "8090", "--proxy-headers"]
