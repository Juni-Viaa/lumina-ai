#!/bin/sh
set -e

if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
  echo "[entrypoint] Applying database migrations..."
  python manage.py migrate --noinput

  echo "[entrypoint] Collecting static files..."
  python manage.py collectstatic --noinput --clear
fi

if [ "${RUN_WARMUP:-0}" = "1" ]; then
  echo "[entrypoint] Running model warmup..."
  python warmup.py
  echo "[entrypoint] Warmup completed."
fi

echo "[entrypoint] Executing: $@"
exec "$@"
