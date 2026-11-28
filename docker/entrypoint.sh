#!/bin/sh
set -eu

mkdir -p "${FFPANEL_CONFIG_DIR:-/config}" "${FFPANEL_CACHE_DIR:-/cache}"
alembic upgrade head
log_level="$(printf '%s' "${FFPANEL_LOG_LEVEL:-INFO}" | tr '[:upper:]' '[:lower:]')"
exec uvicorn ffpanel.main:app --host "${FFPANEL_HOST:-0.0.0.0}" --port "${FFPANEL_PORT:-8090}" --workers 1 --log-level "$log_level"

