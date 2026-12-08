#!/usr/bin/env bash
# Run lane A's Playwright specs against the running stack:   run.sh <spec file or grep args...>   e.g.  run.sh 10-journey.spec.ts --project desktop-en
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE" && exec node node_modules/@playwright/test/cli.js test -c playwright.config.ts "$@"
