FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml ./
COPY crunch_gateway ./crunch_gateway
RUN uv pip install --system --no-cache .
EXPOSE 8080
CMD ["uvicorn", "crunch_gateway.app:app", "--host", "0.0.0.0", "--port", "8080"]
