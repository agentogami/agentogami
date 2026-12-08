#!/usr/bin/env bash
# Builds e2e-a-app:<tag> from a git archive of the tree under test (default: HEAD of this worktree).
#   build_image.sh                     -> e2e-a-app:<sha>
#   build_image.sh --with-refresh-route -> e2e-a-app:<sha>-refresh : the same tree plus the backend commit 5bb109d7
#                                         (POST .../composition/build-card/refresh), which is NOT in the tree under test.
# Work dir: $E2E_A_HOME (default ~/agentogami-temp/claude-gates/stage5/e2e-a/stack).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
TREE="$(cd "$HERE/../.." && pwd)"
OUT="${E2E_A_HOME:-$HOME/agentogami-temp/claude-gates/stage5/e2e-a-rerun/stack}"
REFRESH_COMMIT=5bb109d7
mkdir -p "$OUT/build"
SHA="$(git -C "$TREE" rev-parse --short=8 "${E2E_A_TREE:-a9caf995}")"
TAG="$SHA"
rm -rf "$OUT/build/src" && mkdir -p "$OUT/build/src"
git -C "$TREE" archive "${E2E_A_TREE:-a9caf995}" -- pyproject.toml README.md THIRD_PARTY_NOTICES.md agentogami clients | tar -x -C "$OUT/build/src"
if [ "${1:-}" = "--with-refresh-route" ]; then
  TAG="$SHA-refresh"
  git -C "$TREE" show "$REFRESH_COMMIT" -- agentogami/ | patch -p1 -d "$OUT/build/src"
fi
cp "$HERE/Dockerfile" "$OUT/build/Dockerfile"
docker build -t "e2e-a-app:$TAG" -f "$OUT/build/Dockerfile" "$OUT/build"
echo "$TAG" > "$OUT/build/image.tag"
echo "built e2e-a-app:$TAG"
