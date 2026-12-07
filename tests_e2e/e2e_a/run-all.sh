#!/usr/bin/env bash
# Lane A, everything, on one FRESH stack (the tree as built by stack.sh: the build-card refresh route is in it, a finished self-test no longer holds
# the per-principal task cap, so no reset is needed between groups):
#   (1) journeys J01-J15 on desktop-en, phone-en, desktop-fa, phone-fa
#   (2) edge cases E01-E19 on the four projects (each case runs where it applies; E05/E06/E08/E09/E12 run in Persian too)
#   (3) re-test probes R1-R3 (40-rerun-probes.spec.ts)
#   (4) 30-base-tree (skips itself: the route exists)
# Logs: $E2E_A_HOME_DIR (default ~/agentogami-temp/claude-gates/stage5/e2e-a-rerun)/final. Screenshots: .../screens. Takes about 55 minutes.
# After the run the specs leave no build card waiting (edge cases deny theirs after each test).
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
LOGS="${E2E_A_HOME_DIR:-$HOME/agentogami-temp/claude-gates/stage5/e2e-a-rerun}"
mkdir -p "$LOGS/final"
"$HERE/stack.sh" down -v > "$LOGS/final/stack-down.log" 2>&1
"$HERE/stack.sh" up base > "$LOGS/final/stack-up.log" 2>&1; sleep 4
for spec in 10-journey 20-edge 40-rerun-probes; do
  for p in desktop-en phone-en desktop-fa phone-fa; do
    E2E_A_RESULTS="$spec-$p" "$HERE/run.sh" "$spec.spec.ts" --project "$p" > "$LOGS/final/$spec-$p.log" 2>&1; echo "$spec $p exit $?"
  done
done
"$HERE/run.sh" 30-base-tree.spec.ts --project desktop-en --project phone-en > "$LOGS/final/30-base-tree.log" 2>&1; echo "base-tree exit $?"
echo "done; screenshots in $LOGS/screens"
