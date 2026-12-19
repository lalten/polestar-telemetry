#!/usr/bin/env bash
# Trigger period reports inside the collector container via Docker Compose (uses the API key from .env).
# Usage: report.sh [PERIOD-ID]   (2026-W47, 2026-11, 2026-Q4 or 2026; default: every last full week, month,
#                                 quarter and year that has no report yet; FORCE=1 replaces an existing report)
# Env: COMPOSE="docker compose" (or "podman compose"), COLLECTOR_SERVICE=collector, NOTIFY_URL=...
# Each failure is recorded (shown on the dashboard's Report tab) and notified, see notify.sh; the other periods
# still run, and the script exits non-zero at the end. Each stored report is then graded by a second model call
# (the dashboard's All view shows the best of each kind); a grading failure is only logged and retried next run.
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
. "$REPO_DIR/deploy/notify.sh"
read -ra COMPOSE_CMD <<< "${COMPOSE:-docker compose}"
SERVICE="${COLLECTOR_SERVICE:-collector}"
in_c() { (cd "$REPO_DIR" && "${COMPOSE_CMD[@]}" exec -T "$SERVICE" python "$@") </dev/null; }
in_c_in() { (cd "$REPO_DIR" && "${COMPOSE_CMD[@]}" exec -T "$SERVICE" python "$@"); }

fail() {   # fail ID WHY: record and notify, never data
  [ -z "$1" ] || printf '%s' "$2" | in_c_in -m polestar.report --failed "$1" >/dev/null 2>&1 || true
  notify "Polestar report failed" "${1:-reports}: $2"
}

grade() {  # grade ID: score the stored report; never fails the run
  local id="$1"
  in_c -m polestar.report --grade "$id" >/dev/null \
    || echo "warning: could not grade $id (retried on the next run)" >&2
}

one() {    # one ID: write and store the report for that period; returns non-zero on failure
  local id="$1" rc
  local args=(--generate --period "$id")
  if [ "${FORCE:-0}" = 1 ]; then
    args+=(--force)
  elif in_c -m polestar.report --exists "$id"; then
    echo "report for $id already stored"; return 0
  fi
  in_c -m polestar.report "${args[@]}" >/dev/null
  rc=$?
  if [ "$rc" -ne 0 ]; then
    fail "$id" "failed while generating the report (exit $rc)"
    return 1
  fi
  grade "$id"
}

ENABLED="$(in_c -c "from polestar import config; print(config.load()['report']['enabled'])")" \
  || { fail "" "failed while reading the config (is the collector running?)"; exit 1; }
if [ "$ENABLED" != True ]; then
  echo "Reports disabled ([report] enabled = false in config.toml)"; exit 0
fi
if [ -n "${1:-}" ]; then IDS="$1"
else IDS="$(in_c -m polestar.report --due)" || { fail "" "failed while finding the due periods"; exit 1; }
fi

status=0
while IFS= read -r id; do [ -z "$id" ] || one "$id" || status=1; done <<< "$IDS"
if [ -z "${1:-}" ]; then                     # catch up on reports that were never graded (or whose grading failed)
  while IFS= read -r id; do [ -z "$id" ] || grade "$id"; done < <(in_c -m polestar.report --ungraded)
fi
exit "$status"
