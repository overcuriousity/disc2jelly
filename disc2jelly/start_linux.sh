#!/usr/bin/env bash
# Disc2Jelly launcher for Linux.
# Creates a virtual environment on first run, installs dependencies, starts the app.
set -e

cd "$(dirname "$0")"

REQ="requirements.txt"
if [ ! -f "$REQ" ] && [ -f "../requirements.txt" ]; then
    REQ="../requirements.txt"
fi

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    echo "Disc2Jelly needs Python 3.11 or newer (python3)." >&2
    exit 1
fi

# The stamp is a copy of the requirements it was installed from, so an update
# of Disc2Jelly reinstalls. The import check catches a distribution upgrade
# that replaced the Python the environment was built with.
STAMP=".venv/.deps_installed"
if cmp -s "$REQ" "$STAMP" \
    && .venv/bin/python -c 'import fastapi, requests, uvicorn' 2>/dev/null; then
    echo "Dependencies already installed — skipping (delete $STAMP to force)."
else
    echo "Creating virtual environment (.venv)…"
    python3 -m venv --clear .venv
    echo "Installing dependencies…"
    .venv/bin/python -m pip install --quiet --upgrade pip
    .venv/bin/python -m pip install --quiet -r "$REQ"
    cp "$REQ" "$STAMP"
fi

echo "Starting Disc2Jelly — your browser will open at http://127.0.0.1:8642"
exec .venv/bin/python -m app.main
