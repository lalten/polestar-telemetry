#!/usr/bin/env bash
# Host-side backup of the telemetry database streamed from the collector container via Docker Compose.
# Uses SQLite's online backup (safe while the collector writes), gzips it and keeps the newest KEEP copies.
# The copies contain the VIN and positions: the folder is 700 and the files 600.
# Usage: backup.sh [DEST_DIR]
# Env: COMPOSE="docker compose" (or "podman compose"), COLLECTOR_SERVICE=collector, BACKUP_DIR, KEEP=14, NOTIFY_URL=...
set -euo pipefail
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
. "$REPO_DIR/deploy/notify.sh"
read -ra COMPOSE_CMD <<< "${COMPOSE:-docker compose}"
SERVICE="${COLLECTOR_SERVICE:-collector}"
DEST="${1:-${BACKUP_DIR:-$HOME/polestar-backups}}"
KEEP="${KEEP:-14}"

tmp=""
cleanup() {
  local rc=$?
  [ -z "$tmp" ] || rm -f -- "$tmp"
  [ "$rc" = 0 ] || notify "Polestar backup failed" "the database backup failed (exit $rc)"
}
trap cleanup EXIT
umask 077
mkdir -p "$DEST"
out="$DEST/telemetry-$(date +%Y%m%d-%H%M).db.gz"
tmp="$out.tmp"
(cd "$REPO_DIR" && "${COMPOSE_CMD[@]}" exec -T "$SERVICE" python -m polestar.backup --stdout) > "$tmp"
mv -f -- "$tmp" "$out"
tmp=""
chmod 600 "$out"
while IFS= read -r old; do rm -f -- "$old"; done < <(ls -1t "$DEST"/telemetry-*.db.gz | tail -n +"$((KEEP + 1))")
shopt -s nullglob; kept=("$DEST"/telemetry-*.db.gz)
echo "backup written: $out (${#kept[@]} kept)"
