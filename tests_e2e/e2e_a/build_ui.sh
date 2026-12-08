#!/usr/bin/env bash
# Builds the Studio UI (ui/dist) from a git archive of the tree under test; the worktree's ui/ gets no build output.
# node_modules: $E2E_A_NODE (default: the rerun folder's own `npm ci` from the tree's lockfile), else the worktree's ui/node_modules.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TREE="$(cd "$HERE/../.." && pwd)"
OUT="${E2E_A_HOME:-$HOME/agentogami-temp/claude-gates/stage5/e2e-a-rerun/stack}"
rm -rf "$OUT/build/ui" "$OUT/build/packages" && mkdir -p "$OUT/build"
# ui/ imports ../packages/brand from  on; an older tree has no packages/brand, so it is added only when the tree has it.
REV="${E2E_A_TREE:-a9caf995}"
git -C "$TREE" archive "$REV" ui $(git -C "$TREE" cat-file -e "$REV:packages/brand" 2>/dev/null && echo packages/brand) | tar -x -C "$OUT/build"
NODE="${E2E_A_NODE:-$HOME/agentogami-temp/claude-gates/stage5/e2e-a-rerun/node/node_modules}"; [ -d "$NODE" ] || NODE="$TREE/ui/node_modules"
ln -s "$NODE" "$OUT/build/ui/node_modules"
cd "$OUT/build/ui" && npm run build 2>&1 | tail -15
ls "$OUT/build/ui/dist" | head
