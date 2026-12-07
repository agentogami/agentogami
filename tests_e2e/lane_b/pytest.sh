#!/usr/bin/env bash
# pytest for lane B python files, the way ~/agentogami-env/lane-pytest.sh runs a lane (shared stage-1 interpreter, the pgvector test
# Postgres on 127.0.0.1:55433, this worktree first on PYTHONPATH), without needing a .venv inside this worktree.
#   tests_e2e/lane_b/pytest.sh <pytest args>          log: $E2E_B_HOME/logs/pytest-<timestamp>.log
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
TREE="$(git -C "$HERE" rev-parse --show-toplevel)"
WT=~/Desktop/projects/agentogami/.claude/worktrees
export E2E_B_HOME="${E2E_B_HOME:-$HOME/agentogami-temp/claude-gates/stage5/e2e-b}"
mkdir -p "$E2E_B_HOME/logs"
set -a; . ~/agentogami-env/test-pg.env; set +a
export AGENTOGAMI_TEST_DATABASE_URL="postgresql+psycopg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@127.0.0.1:${AGENTOGAMI_PG_PORT:-55433}/${POSTGRES_DB}"
export AGENTOGAMI_DATABASE_URL="$AGENTOGAMI_TEST_DATABASE_URL" AGENTOGAMI_REQUIRE_POSTGRES=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1
unset POSTGRES_PASSWORD
export AGENTOGAMI_REQUIRE_DOCKER=1
export PYTHONPATH="$TREE:$WT/lane-16/docs/refactor/handoff/scripts:$HOME/agentogami-temp/f0448-pathspec-proposal-b17c3d/site-packages:$HOME/agentogami-temp/agentogami-gates/next-product-preparation-20261015:$HOME/agentogami-temp/b0497-sqlglot-27.29.0/site-packages"
cd "$TREE"
exec "$WT/stage-1/.venv/bin/python" -B -u -m pytest "$@" -p no:cacheprovider --basetemp="$(mktemp -d "$HOME/agentogami-temp/pt-e2e-b-XXXXXX")"
