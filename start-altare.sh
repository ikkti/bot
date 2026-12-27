#!/bin/sh
set -eu
# Run one worker: the existing bot stores conversation state in process memory and writes a JSON file.
# Initialize the connected DB before accepting updates. Log no connection URL or password.
if [ -n "${DATABASE_URL:-}" ]; then
    python -c 'from app import prepare_database; prepare_database()' || { echo "Postgres initialization failed." >&2; exit 1; }
fi
# Do not switch a Telegram bot to this host until the owner explicitly sets REGISTER_WEBHOOK=1.
if [ "${REGISTER_WEBHOOK:-0}" = "1" ] && [ "${ALTARE_ENV:-production}" != "preview" ]; then
    python -c 'from app import register_webhook; register_webhook()' || { echo "Telegram webhook registration failed; check private environment variables." >&2; }
fi
exec python -m gunicorn --bind "0.0.0.0:${PORT:-8080}" --workers 1 --threads 4 --timeout 120 --access-logfile - --config gunicorn-mail.conf.py app:app
