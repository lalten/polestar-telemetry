#!/usr/bin/env bash
# Write the Claude reports on the host: stats and storage run inside the collector container via Docker Compose,
# and the Claude Code CLI (subscription login) runs here, because the container has no CLI.
# Usage: report.sh [PERIOD-ID]   (2026-W47, 2026-11, 2026-Q4 or 2026; default: every last full week, month,
#                                 quarter and year that has no report yet; FORCE=1 replaces an existing report)
# Env: COMPOSE="docker compose" (or "podman compose"), COLLECTOR_SERVICE=collector, CLAUDE_BIN=claude, NOTIFY_URL=...
# Each failure is recorded (shown on the dashboard's Report tab) and notified, see notify.sh; the other periods
# still run, and the script exits non-zero at the end. Each stored report is then graded by a second Claude call
# (the dashboard's All view shows the best of each kind); a grading failure is only logged and retried next run.
set -uo pipefail
export PATH="$HOME/.local/bin:$PATH"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
. "$REPO_DIR/deploy/notify.sh"
read -ra COMPOSE_CMD <<< "${COMPOSE:-docker compose}"
SERVICE="${COLLECTOR_SERVICE:-collector}"
CLAUDE="${CLAUDE_BIN:-claude}"
in_c() { (cd "$REPO_DIR" && "${COMPOSE_CMD[@]}" exec -T "$SERVICE" python "$@") </dev/null; }
in_c_in() { (cd "$REPO_DIR" && "${COMPOSE_CMD[@]}" exec -T "$SERVICE" python "$@"); }

fail() {   # fail ID WHY: record and notify, never data
  [ -z "$1" ] || printf '%s' "$2" | in_c_in -m polestar.report --failed "$1" >/dev/null 2>&1 || true
  notify "Polestar report failed" "${1:-reports}: $2"
}

ask() {    # ask: the prompt on stdin, Claude's text answer on stdout, from a neutral directory (no project context)
  (cd "$WORK" && "$CLAUDE" -p --model "$MODEL" --tools "" --disable-slash-commands \
    --strict-mcp-config --no-session-persistence --output-format text)
}

grade() {  # grade ID: score the stored report; never fails the run
  local id="$1" answer
  answer="$(in_c -m polestar.report --judge-prompt "$id" | ask)" && [ -n "$answer" ] \
    && printf '%s' "$answer" | in_c_in -m polestar.report --store-grade "$id" \
    || echo "warning: could not grade $id (retried on the next run)" >&2
}

one() {    # one ID: write and store the report for that period; returns non-zero on failure
  local id="$1" prompt out
  if [ "${FORCE:-0}" != 1 ] && in_c -m polestar.report --exists "$id"; then
    echo "report for $id already stored"; return 0
  fi
  prompt="$(in_c -m polestar.report --prompt "$id")" || { fail "$id" "failed while reading the stats"; return 1; }
  out="$(printf '%s' "$prompt" | ask)" || { fail "$id" "failed while asking Claude (is the CLI logged in?)"; return 1; }
  [ -n "$out" ] || { fail "$id" "failed while reading Claude's answer (it was empty)"; return 1; }
  printf '%s' "$out" | in_c_in -m polestar.report --store "$id" --model "$MODEL" \
    || { fail "$id" "failed while storing the report"; return 1; }
  grade "$id"
}

ENABLED="$(in_c -c "from polestar import config; print(config.load()['report']['enabled'])")" \
  || { fail "" "failed while reading the config (is the collector running?)"; exit 1; }
if [ "$ENABLED" != True ]; then
  echo "Claude reports disabled ([report] enabled = false in config.toml)"; exit 0
fi
MODEL="$(in_c -c "from polestar import config; print(config.load()['report']['model'])")" \
  || { fail "" "failed while reading the config"; exit 1; }
if [ -n "${1:-}" ]; then IDS="$1"
else IDS="$(in_c -m polestar.report --due)" || { fail "" "failed while finding the due periods"; exit 1; }
fi

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
status=0
while IFS= read -r id; do [ -z "$id" ] || one "$id" || status=1; done <<< "$IDS"
if [ -z "${1:-}" ]; then                     # catch up on reports that were never graded (or whose grading failed)
  while IFS= read -r id; do [ -z "$id" ] || grade "$id"; done < <(in_c -m polestar.report --ungraded)
fi
exit "$status"
