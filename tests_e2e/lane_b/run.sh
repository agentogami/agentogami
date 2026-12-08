#!/usr/bin/env bash
# Lane B browser specs against the running e2e-b stack.   run.sh [playwright args, e.g. -g "1.1" or specs/10-runs.spec.ts]
# Uses the Playwright of the ui/ lockfile (read through $E2E_B_HOME/build/ui/node_modules, a link made by stack/build.sh).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
export E2E_B_HOME="${E2E_B_HOME:-$HOME/agentogami-temp/claude-gates/stage5/e2e-b}"
NM="$E2E_B_HOME/build/ui/node_modules"
export NODE_PATH="$NM"
cd "$HERE"
exec node "$NM/@playwright/test/cli.js" test --config "$HERE/playwright.config.ts" "$@"
