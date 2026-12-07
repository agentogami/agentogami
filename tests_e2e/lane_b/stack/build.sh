#!/usr/bin/env bash
# Lane B build step: image + UI of the tree under test, from `git archive` (the tree is never touched).
#   build.sh [REV]        REV defaults to HEAD of the worktree this file lives in.
# Outputs under $E2E_B_HOME (default ~/agentogami-temp/claude-gates/stage5/e2e-b): build/src, build/ui, build/image.sha
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TREE="$(git -C "$HERE" rev-parse --show-toplevel)"
REV="${1:-HEAD}"
HOME_DIR="${E2E_B_HOME:-$HOME/agentogami-temp/claude-gates/stage5/e2e-b}"
B="$HOME_DIR/build"; SHA="$(git -C "$TREE" rev-parse --short "$REV")"
mkdir -p "$B" "$HOME_DIR/logs"
rm -rf "$B/src" "$B/ui" "$B/packages"; mkdir -p "$B/src"
git -C "$TREE" archive "$REV" -- pyproject.toml README.md THIRD_PARTY_NOTICES.md agentogami clients | tar -x -C "$B/src"
git -C "$TREE" archive "$REV" ui packages/brand | tar -x -C "$B"   # ui/ imports ../packages/brand
# node_modules: a read-only link to any worktree whose ui/package-lock.json is byte-identical (npm ci is the alternative).
want="$(md5sum "$B/ui/package-lock.json" | cut -d' ' -f1)"
for cand in "$TREE/ui" $HOME/Desktop/projects/agentogami/.claude/worktrees/*/ui; do
  if [ -d "$cand/node_modules" ] && [ "$(md5sum "$cand/package-lock.json" | cut -d' ' -f1)" = "$want" ]; then ln -s "$cand/node_modules" "$B/ui/node_modules"; break; fi
done
[ -e "$B/ui/node_modules" ] || (cd "$B/ui" && npm ci)
(cd "$B/ui" && npm run build) > "$HOME_DIR/logs/ui-build.log" 2>&1
docker build -t "e2e-b-app:$SHA" -f "$HERE/Dockerfile" "$B" > "$HOME_DIR/logs/image-build.log" 2>&1
echo "$SHA" > "$B/image.sha"
echo "built e2e-b-app:$SHA and $B/ui/dist"
