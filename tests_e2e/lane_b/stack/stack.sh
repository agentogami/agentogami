#!/usr/bin/env bash
# Lane B stack control. Project name e2e-b; never touches any other project or container.
#   stack.sh build [REV]      image + UI from git archive of the worktree (build.sh)
#   stack.sh up               render inputs (make_stack.py) and start; waits for healthy
#   stack.sh down [-v]        stop and remove ONLY the e2e-b containers (-v also deletes its volumes)
#   stack.sh logs [svc]       stack.sh ps | restart <svc> | any `docker compose` subcommand
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
export E2E_B_HOME="${E2E_B_HOME:-$HOME/agentogami-temp/claude-gates/stage5/e2e-b}"
GEN="$E2E_B_HOME/stack/generated"
mkdir -p "$E2E_B_HOME/stack"
# the compose file reads ./gateway.py and ./generated relative to itself: mirror them into $E2E_B_HOME/stack
cp -f "$HERE/compose.yaml" "$HERE/gateway.py" "$E2E_B_HOME/stack/"
[ -f "$E2E_B_HOME/stack/rules.json" ] || echo '{"rules": [], "default": null}' > "$E2E_B_HOME/stack/rules.json"
mkdir -p "$E2E_B_HOME/stack/postgres-init"; [ -f "$E2E_B_HOME/stack/postgres-init/init.sql" ] || echo "SELECT 1;" > "$E2E_B_HOME/stack/postgres-init/init.sql"
PROFILE=(); [ -f "$GEN/delivered/summary.json" ] && PROFILE=(--profile delivered)
dc() { docker compose -p e2e-b "${PROFILE[@]}" --env-file "$GEN/stack.env" --env-file "$GEN/stack.mode.env" -f "$E2E_B_HOME/stack/compose.yaml" "$@"; }
cmd="${1:-ps}"; [ "$#" -gt 0 ] && shift
case "$cmd" in
  build) "$HERE/build.sh" "$@" ;;
  up) python3 "$HERE/make_stack.py"; [ -d "$E2E_B_HOME/delivered" ] && python3 "$HERE/make_delivered.py" >/dev/null || true
      PROFILE=(); [ -f "$GEN/delivered/summary.json" ] && PROFILE=(--profile delivered)
      dc() { docker compose -p e2e-b "${PROFILE[@]}" --env-file "$GEN/stack.env" --env-file "$GEN/stack.mode.env" -f "$E2E_B_HOME/stack/compose.yaml" "$@"; }
      dc up -d --wait "$@"
      # the operator's one step for the delivered knowledge assistant: embed its exported texts (`agentogami knowledge load`)
      if [ -f "$GEN/delivered/summary.json" ] && grep -q '"d2"' "$GEN/delivered/summary.json"; then
        docker exec e2e-b-d2-app-1 agentogami knowledge load --env dev || true
      fi ;;
  down) dc down "$@" ;;
  *) dc "$cmd" "$@" ;;
esac
