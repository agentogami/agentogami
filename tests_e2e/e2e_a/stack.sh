#!/usr/bin/env bash
# Lane A stack control (compose project e2e-a; every port on 127.0.0.1; touches no other project's containers).
#   stack.sh build                 build the app image and the UI from the tree this folder lives in
#   stack.sh build-refresh         the same tree + backend commit 5bb109d7 (the build-card refresh route), image tag <sha>-refresh
#   stack.sh up [base|refresh]     render inputs and start: postgres, gateway, migrate, app, ui   (default: base = the tree as is)
#   stack.sh down [-v]             stop (-v also wipes the database and the workspaces)
#   stack.sh ps | logs <service> | any other `docker compose` subcommand
# Ports: ui 18290 (open this), app 18210, scripted gateway 19210 (test controls under /__e2e/), postgres 55471.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${E2E_A_HOME:-$HOME/agentogami-temp/claude-gates/stage5/e2e-a-rerun/stack}"
export E2E_A_HOME="$OUT"
dc() { docker compose -p e2e-a --project-directory "$OUT" --env-file "$OUT/generated/stack.env" --env-file "$OUT/generated/stack.mode.env" -f "$HERE/compose.yaml" "$@"; }
cmd="${1:-ps}"; [ "$#" -gt 0 ] && shift
case "$cmd" in
  build) "$HERE/build_image.sh"; "$HERE/build_ui.sh" ;;
  build-refresh) "$HERE/build_image.sh" --with-refresh-route ;;
  up) variant="${1:-base}"
      sha="$(git -C "$HERE" rev-parse --short=8 "${E2E_A_TREE:-a9caf995}")"
      tag="$sha"; [ "$variant" = "refresh" ] && tag="$sha-refresh"
      python3 "$HERE/make_stack.py" --image-tag "$tag"
      dc up -d --wait
      dc restart gateway >/dev/null      # the gateway file is bind-mounted: a changed script needs a restart to be read
      ;;
  down) dc down "$@" ;;
  *) dc "$cmd" "$@" ;;
esac
