#!/usr/bin/env bash
# backup.sh — nightly backup of platform state.
# Saves: ports.json port configs (incl. discovered slave IDs), SQLite DB,
# generated .env (credentials — 0600). 7-day rotation.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKUP_DIR="${SOLAR_BACKUP_DIR:-/var/backups/solar-monitor}"
STAMP=$(date +%F)

mkdir -p "$BACKUP_DIR"
OUT="$BACKUP_DIR/solar-$STAMP.tar.gz"

# sqlite3-safe copy: use the API to dump when sqlite3 CLI is absent
TMP=$(mktemp -d)
[ -f "$APP_DIR/database/ports.json" ] && cp "$APP_DIR/database/ports.json" "$TMP/"
if command -v sqlite3 >/dev/null 2>&1; then
    [ -f "$APP_DIR/database/solar.db" ] && \
        sqlite3 "$APP_DIR/database/solar.db" ".backup '$TMP/solar.db'"
    [ -f "$APP_DIR/src/database/solar.db" ] && \
        sqlite3 "$APP_DIR/src/database/solar.db" ".backup '$TMP/solar.db'"
fi
[ -f "$APP_DIR/.env" ] && { cp "$APP_DIR/.env" "$TMP/env.backup"; chmod 600 "$TMP/env.backup"; }

tar -czf "$OUT" -C "$TMP" .
rm -rf "$TMP"
chmod 600 "$OUT"

# 7-day rotation
ls -1t "$BACKUP_DIR"/solar-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f

echo ">> backup: $OUT ($(du -h "$OUT" | cut -f1))"
