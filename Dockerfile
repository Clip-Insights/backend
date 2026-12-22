# ============================================================
# Stage 1: Application dependencies
# ============================================================
FROM python:3.13.18-slim AS app-deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Download CockroachDB certificate
RUN curl --fail --max-time 60 --create-dirs -o /root/.postgresql/root.crt \
    "https://cockroachlabs.cloud/clusters/8b06e7de-f0ef-468b-a189-5914654f3c10/cert"

# Install uv
RUN pip install --no-cache-dir uv==0.13.15

WORKDIR /app

# Copy dependency files FIRST (cache layer - changes infrequently)
COPY pyproject.toml uv.lock ./

# Create virtual environment and install all dependencies.
# UV_PROJECT_ENVIRONMENT is required: without it `uv sync` installs into
# ./.venv and /opt/venv ships empty ("uvicorn: not found" at runtime).
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
RUN uv sync --frozen --no-dev

# Precompile dependency bytecode at build time. PYTHONDONTWRITEBYTECODE=1 means
# nothing is cached at runtime, so without this every cold start re-compiles
# every imported module. (|| true: some packages ship files that don't compile.)
RUN python -m compileall -q /opt/venv || true

# ============================================================
# Stage 2: Final production image
# ============================================================
FROM python:3.13.18-slim AS production

# The release workflow passes the verified Git SHA; scripts/release/qualify_image.py
# refuses an image whose label does not match the revision it is qualifying.
ARG SOURCE_REVISION=unknown
LABEL org.opencontainers.image.revision=$SOURCE_REVISION

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=core.settings

# Install minimal runtime dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy virtual environment from app-deps stage
COPY --from=app-deps /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy CockroachDB certificate to a path readable by appuser. The Cloud Run
# service sets DATABASE_CERT_PATH=/app/root.crt and settings.py passes it to
# libpq as sslrootcert (the /root/... default is unreadable for appuser).
COPY --from=app-deps /root/.postgresql/root.crt /app/root.crt

# Copy application code (this layer changes frequently - LAST)
COPY . .

# Pre-collect static files during build (not at runtime). No fallback: a
# failure here means the image is broken (e.g. deps missing) — fail the build.
RUN python manage.py collectstatic --noinput --clear

# Precompile the application code too (cold starts read .pyc instead of compiling)
RUN python -m compileall -q /app

# Copy optimized entrypoint. Strip any CR so a Windows-checked-out entrypoint
# (CRLF) doesn't turn the shebang into `/bin/sh\r` -> "no such file or directory".
COPY entrypoint.sh /app/entrypoint.sh
RUN sed -i 's/\r$//' /app/entrypoint.sh && chmod +x /app/entrypoint.sh

# Create non-root user for security
RUN groupadd -r appuser && useradd -r -g appuser -d /app -s /sbin/nologin appuser && \
    chown -R appuser:appuser /app
USER appuser

# Expose port
EXPOSE ${PORT:-8080}

# Health check for Cloud Run
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://localhost:{os.getenv(\"PORT\", \"8080\")}/health/', timeout=3)" || exit 1

# Use entrypoint
CMD ["/app/entrypoint.sh"]
