FROM python:3.12-slim

# Create non-root user
RUN useradd --create-home --shell /bin/bash app

WORKDIR /src

# Copy source files needed for building
COPY bridge/ bridge/
COPY skill/ skill/
COPY scripts/ scripts/
COPY updater/server.py updater/server.py
COPY updater/bootstrap updater/bootstrap

# Build the tarball
RUN python /src/updater/server.py --build /src /app/dist

# Runtime stage
FROM python:3.12-slim

# Create non-root user
RUN useradd --create-home --shell /bin/bash app

WORKDIR /app

# Copy the built tarball, server script and bootstrap scripts
COPY --from=0 /app/dist/crunch.tar.gz ./dist/crunch.tar.gz
COPY --from=0 /src/updater/server.py ./server.py
COPY --from=0 /src/updater/bootstrap ./bootstrap

# Set ownership to non-root user
RUN chown -R app:app /app

# Switch to non-root user
USER app

# Health check
HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; response = urllib.request.urlopen('http://localhost:8090/health'); print(response.read())"

CMD ["python", "/app/server.py"]