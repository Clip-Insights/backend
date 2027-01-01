#!/bin/sh
set -e

echo "🚀 Starting Application..."

DB_CERT_PATH="${DATABASE_CERT_PATH:-/app/root.crt}"
if [ -f "$DB_CERT_PATH" ]; then
    echo "✅ CockroachDB certificate found"
else
    echo "❌ Error: CockroachDB certificate not found at $DB_CERT_PATH"
    exit 1
fi

echo "🔥 Starting Granian on 0.0.0.0:${PORT:-8080}..."

# `--http auto` accepts HTTP/1.1 and cleartext HTTP/2 (h2c) on one port. Cloud Run
# needs h2c because cloudbuild.yaml deploys with --use-http2. Change both together:
# see "HTTP/2 to the container" in docs/RELEASE.md.
exec granian core.asgi:application \
    --interface asginl \
    --http auto \
    --no-ws \
    --host 0.0.0.0 \
    --port ${PORT:-8080} \
    --workers 1 \
    --workers-kill-timeout 10 \
    --log-level warning
