#!/usr/bin/env bash
# update.sh — one-command platform maintenance with health verification.
#   git pull -> pip install -> restart -> verify. Refuses to leave a broken
#   service silently: on failed health check it reports and prints the log
#   tail (rollback = git checkout of the previous commit + re-run).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV="$APP_DIR/venv"

echo ">> current: $(git -C "$APP_DIR" rev-parse --short HEAD)"
OLD=$(git -C "$APP_DIR" rev-parse HEAD)

echo ">> pulling"
git -C "$APP_DIR" pull --ff-only

if [ "$(git -C "$APP_DIR" rev-parse HEAD)" = "$OLD" ]; then
    echo ">> already up to date"
    exit 0
fi

"$VENV/bin/pip" -q install -r "$APP_DIR/requirements.txt"

echo ">> restarting"
systemctl restart solar-monitor

echo ">> verifying"
sleep 5
if curl -sf "http://127.0.0.1:8000/api/health" >/dev/null; then
    echo ">> updated to $(git -C "$APP_DIR" rev-parse --short HEAD) — healthy"
else
    echo "!! health check FAILED after update. Last log lines:"
    journalctl -u solar-monitor -n 25 --no-pager || true
    echo "!! to roll back:  git -C $APP_DIR checkout $OLD && systemctl restart solar-monitor"
    exit 1
fi
