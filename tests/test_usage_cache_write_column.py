"""j — the usage ledger stores cache-write tokens (G7-R7's DECISION-NEEDED, marker 4).

The owner's decisions on the honesty checkpoint (2026-10-04), next round item j, as planned in
docs/reports/2026-10-04-bridge-honesty-scores-checkpoint.md ("j. The cache-write column
migration"): ``usage_deltas`` gains a ``cache_write_tokens`` column; a migration adds it to an
existing ledger with default 0; each run stores the field and the aggregates sum it; the marker
is removed. Rows written before the column (``schema`` 1) never recorded the field, so a replay
of such a run is still the same record; a row written with it (``schema`` 2) is compared whole.
The legacy single-tenant fold (``billing-cumulative.json``) keeps its exact shape.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from brain.ext.workspace import WorkspaceError, WorkspaceStore

ROOT = Path(__file__).resolve().parents[1]

# The ledger's schema as merged at 6746bd1, before the column (a literal copy, so the test does
# not depend on the code under test to build the old shape).
OLD_SCHEMA = """
CREATE TABLE usage_run_intents (
    schema INTEGER NOT NULL, run_ref TEXT PRIMARY KEY, account_id TEXT NOT NULL,
    workspace_id TEXT, agent_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('client', 'brain')), started_at TEXT NOT NULL);
CREATE TABLE usage_deltas (
    schema INTEGER NOT NULL, run_ref TEXT PRIMARY KEY, account_id TEXT NOT NULL,
    workspace_id TEXT, agent_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('client', 'brain')),
    recorded_at TEXT NOT NULL, day_utc TEXT NOT NULL,
    cost_usd REAL NOT NULL CHECK (cost_usd >= 0),
    prompt_tokens INTEGER NOT NULL CHECK (prompt_tokens >= 0),
    completion_tokens INTEGER NOT NULL CHECK (completion_tokens >= 0),
    cache_read_tokens INTEGER NOT NULL CHECK (cache_read_tokens >= 0),
    turns INTEGER NOT NULL CHECK (turns >= 0),
    runs INTEGER NOT NULL CHECK (runs >= 0));
"""
AT = "2026-10-04T10:00:00Z"


def _base(**extra) -> dict:
    return {"cost_usd": 0.02, "prompt_tokens": 2, "completion_tokens": 900,
            "cache_read_tokens": 5, "turns": 1, **extra}


def _record(store, ws_id, usage, ref):
    return store.record_usage_delta(
        run_ref=ref, account_id="u_a", workspace_id=ws_id, agent_id="client-a",
        source="client", usage=usage, recorded_at=AT)


def _columns(db: Path) -> list[str]:
    with sqlite3.connect(db) as conn:
        return [row[1] for row in conn.execute("PRAGMA table_info(usage_deltas)")]


def _rows(db: Path) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT * FROM usage_deltas ORDER BY run_ref").fetchall()


@pytest.fixture()
def old_ledger(tmp_path):
    """A workspace store whose ledger was written before the column, with two runs."""
    store = WorkspaceStore(tmp_path / "w")
    ws_id = store.create("u_a")
    db = store.root / ".platform" / "usage.sqlite3"
    db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.executescript(OLD_SCHEMA)
        for ref, cost in (("old-1", 0.5), ("old-2", 0.25)):
            conn.execute("INSERT INTO usage_deltas VALUES "
                         "(1, ?, 'u_a', ?, 'client-a', 'client', ?, ?, ?, 10, 20, 30, 1, 1)",
                         (ref, ws_id, AT, AT[:10], cost))
    return tmp_path / "w", ws_id, db


def test_an_old_ledger_opens_migrates_and_keeps_its_rows(old_ledger) -> None:
    root, ws_id, db = old_ledger
    before = _rows(db)
    assert "cache_write_tokens" not in _columns(db)
    store = WorkspaceStore(root)
    totals = store.usage_totals(workspace_id=ws_id)
    assert _columns(db).count("cache_write_tokens") == 1
    assert [r[:-1] for r in _rows(db)] == before           # the old rows, unchanged
    assert [r[-1] for r in _rows(db)] == [0, 0]             # the new column, default 0
    assert totals["usage_total"] == {"cost_usd": pytest.approx(0.75), "prompt_tokens": 20,
                                     "completion_tokens": 40, "cache_read_tokens": 60,
                                     "turns": 2, "cache_write_tokens": 0}
    assert totals["run_count"] == 2


def test_a_second_open_does_not_migrate_again(old_ledger) -> None:
    root, ws_id, db = old_ledger
    WorkspaceStore(root).usage_totals(workspace_id=ws_id)
    after_first = (_columns(db), _rows(db))
    WorkspaceStore(root).usage_totals(workspace_id=ws_id)   # a second ALTER would raise
    assert (_columns(db), _rows(db)) == after_first


def test_two_stores_opening_an_old_ledger_at_once_both_succeed(old_ledger) -> None:
    root, ws_id, db = old_ledger
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def open_it() -> None:
        try:
            store = WorkspaceStore(root)
            barrier.wait()
            store.usage_totals(workspace_id=ws_id)
        except BaseException as exc:       # noqa: BLE001 — collected for the assert
            errors.append(exc)

    threads = [threading.Thread(target=open_it) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert _columns(db).count("cache_write_tokens") == 1


def test_a_new_run_stores_the_field_and_every_aggregate_sums_it(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "w")
    ws_id = store.create("u_a")
    assert _record(store, ws_id, _base(cache_write_tokens=16_700), "run-a") is True
    assert _record(store, ws_id, _base(cache_write_tokens=300), "run-b") is True
    assert _record(store, ws_id, _base(), "run-c") is True                 # absent = 0
    totals = store.usage_totals(workspace_id=ws_id)
    assert totals["usage_total"]["cache_write_tokens"] == 17_000
    assert [a["usage"]["cache_write_tokens"] for a in totals["by_agent"]] == [17_000]
    assert [w["usage"]["cache_write_tokens"] for w in totals["by_workspace"]] == [17_000]
    assert [a["usage"]["cache_write_tokens"] for a in totals["by_account"]] == [17_000]
    assert store.usage_totals(account_id="u_a")["usage_total"]["cache_write_tokens"] == 17_000
    db = store.root / ".platform" / "usage.sqlite3"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT run_ref, schema, cache_write_tokens FROM usage_deltas "
                            "ORDER BY run_ref").fetchall() == [
            ("run-a", 2, 16_700), ("run-b", 2, 300), ("run-c", 2, 0)]


def test_a_replay_with_a_different_write_count_is_refused(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "w")
    ws_id = store.create("u_a")
    assert _record(store, ws_id, _base(cache_write_tokens=16_700), "run-a") is True
    assert _record(store, ws_id, _base(cache_write_tokens=16_700), "run-a") is False
    with pytest.raises(WorkspaceError, match="different content"):
        _record(store, ws_id, _base(cache_write_tokens=1), "run-a")
    with pytest.raises(WorkspaceError, match="different content"):
        _record(store, ws_id, _base(), "run-a")


def test_a_replay_of_a_run_recorded_before_the_column_is_the_same_record(old_ledger) -> None:
    # Before j the ledger accepted the field and did not store it; such a row cannot tell what
    # the run's count was, so its replay is not refused for it. Every other field still counts.
    root, ws_id, db = old_ledger
    store = WorkspaceStore(root)
    old = {"cost_usd": 0.5, "prompt_tokens": 10, "completion_tokens": 20,
           "cache_read_tokens": 30, "turns": 1}
    assert _record(store, ws_id, {**old, "cache_write_tokens": 16_700}, "old-1") is False
    assert _record(store, ws_id, old, "old-1") is False
    with pytest.raises(WorkspaceError, match="different content"):
        _record(store, ws_id, {**old, "turns": 2}, "old-1")
    assert [r[-1] for r in _rows(db)] == [0, 0]             # nothing rewritten


@pytest.mark.parametrize("bad", [-1, True, 1.5, "10", None])
def test_a_malformed_write_count_is_still_refused_and_nothing_is_stored(tmp_path, bad) -> None:
    store = WorkspaceStore(tmp_path / "w")
    ws_id = store.create("u_a")
    with pytest.raises(WorkspaceError, match="cache_write_tokens"):
        _record(store, ws_id, _base(cache_write_tokens=bad), "run-bad")
    assert store.usage_totals(workspace_id=ws_id)["run_count"] == 0


def test_the_legacy_fold_keeps_its_exact_shape(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "w")
    ws_id = store.create("u_a")
    store.accrue_usage(ws_id, _base(cache_write_tokens=16_700))
    assert set(store.cumulative_usage(ws_id)) == {
        "cost_usd", "prompt_tokens", "completion_tokens", "cache_read_tokens", "turns"}


def test_the_decision_needed_marker_is_gone() -> None:
    text = (ROOT / "clients" / "brain" / "src" / "brain" / "ext" / "workspace.py").read_text(encoding="utf-8")
    assert "a ledger column for cache-write tokens needs a schema migration" not in text
    assert "_USAGE_UNSTORED_FIELDS" not in text
