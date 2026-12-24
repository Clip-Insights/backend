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

echo "🔥 Starting Uvicorn on 0.0.0.0:${PORT:-8080}..."

exec uvicorn core.asgi:application \
    --host 0.0.0.0 \
    --port ${PORT:-8080} \
    --workers 1 \
    --lifespan off \
    --timeout-keep-alive 300 \
    --timeout-graceful-shutdown 10 \
    --log-level warning
