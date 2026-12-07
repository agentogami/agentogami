"""P3 Phase 1 durable usage-ledger contract and attack tests.

Authority: P3-DESIGN Phase 1/invariant 5, ARCHITECTURE section 9b, and
HANDOVER-P3-P4-ADMIN section 6.1. The suite is deterministic: a model cannot
mask lost, forged, duplicated, or cross-tenant billing records.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client

from brain.ext.workspace import AuthorityError, WorkspaceError, WorkspaceStore
from tests.kernel_builds import kernel_builds


_FIELDS = ("cost_usd", "prompt_tokens", "completion_tokens",
           "cache_read_tokens", "turns", "cache_write_tokens")   # item j: a ledger column


def _usage(
    cost: float = 0.0, prompt: int = 0, completion: int = 0,
    cache: int = 0, turns: int = 0, write: int = 0,
) -> dict:
    return {
        "cost_usd": cost, "prompt_tokens": prompt,
        "completion_tokens": completion, "cache_read_tokens": cache,
        "turns": turns, "cache_write_tokens": write,
    }


def _sum_usage(*rows: dict) -> dict:
    out = _usage()
    for row in rows:
        for field_name in _FIELDS:
            out[field_name] += row[field_name]
    return out


def _assert_usage(actual: dict, expected: dict) -> None:
    assert set(actual) == set(_FIELDS)
    assert actual["cost_usd"] == pytest.approx(expected["cost_usd"])
    for field_name in _FIELDS[1:]:
        assert actual[field_name] == expected[field_name]




















def test_ledger_is_idempotent_attributed_and_restart_durable(tmp_path) -> None:
    root = tmp_path / "workspaces"
    store = WorkspaceStore(root)
    ws_id = store.create("u_a")
    client = _usage(0.25, 100, 20, 10, 1)
    brain = _usage(0.10, 40, 8, 0, 1)

    assert store.record_usage_delta(
        run_ref="run_client", account_id="u_a", workspace_id=ws_id,
        agent_id="client-a", source="client", usage=client,
        recorded_at="2026-07-11T10:00:00Z") is True
    assert store.record_usage_delta(
        run_ref="run_brain", account_id="u_a", workspace_id=ws_id,
        agent_id="brain-a", source="brain", usage=brain,
        recorded_at="2026-07-11T11:00:00Z") is True
    assert store.record_usage_delta(
        run_ref="run_client", account_id="u_a", workspace_id=ws_id,
        agent_id="client-a", source="client", usage=client) is False

    totals = store.usage_totals(workspace_id=ws_id)
    _assert_usage(totals["usage_total"], _sum_usage(client, brain))
    assert totals["run_count"] == 2
    assert [(row["agent_id"], row["source"], row["run_count"])
            for row in totals["by_agent"]] == [
        ("brain-a", "brain", 1), ("client-a", "client", 1)]

    fresh = WorkspaceStore(root).usage_totals(workspace_id=ws_id)
    assert fresh == totals
    with pytest.raises(WorkspaceError, match="different content"):
        store.record_usage_delta(
            run_ref="run_client", account_id="u_a", workspace_id=ws_id,
            agent_id="client-a", source="client",
            usage=_usage(99.0, 100, 20, 10, 1))

    bounded = store.usage_totals(
        workspace_id=ws_id, since="2026-07-11T10:30:00Z")
    _assert_usage(bounded["usage_total"], brain)
    assert bounded["run_count"] == 1


def test_concurrent_distinct_and_duplicate_writes_lose_nothing(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("u_a")
    store.usage_totals(workspace_id=ws_id)  # initialize before the barrier
    delta = _usage(0.01, 2, 1, 0, 1)

    duplicate_barrier = threading.Barrier(8)

    def duplicate(_index: int) -> bool:
        duplicate_barrier.wait()
        return store.record_usage_delta(
            run_ref="run_same", account_id="u_a", workspace_id=ws_id,
            agent_id="client-a", source="client", usage=delta)

    with ThreadPoolExecutor(max_workers=8) as pool:
        duplicate_results = list(pool.map(duplicate, range(8)))
    assert duplicate_results.count(True) == 1
    assert duplicate_results.count(False) == 7

    distinct_barrier = threading.Barrier(16)

    def distinct(index: int) -> bool:
        distinct_barrier.wait()
        return store.record_usage_delta(
            run_ref=f"run_{index}", account_id="u_a", workspace_id=ws_id,
            agent_id=f"client-{index % 2}", source="client", usage=delta)

    with ThreadPoolExecutor(max_workers=16) as pool:
        assert all(pool.map(distinct, range(16)))
    totals = store.usage_totals(workspace_id=ws_id)
    assert totals["run_count"] == 17
    _assert_usage(totals["usage_total"], _usage(0.17, 34, 17, 0, 17))


def test_usage_run_intent_survives_restart_and_finalizes_atomically(
    tmp_path,
) -> None:
    root = tmp_path / "workspaces"
    store = WorkspaceStore(root)
    ws_id = store.create("u_a")
    scope = {
        "run_ref": "run_pending", "account_id": "u_a",
        "workspace_id": ws_id, "agent_id": "client-a", "source": "client",
    }
    assert store.begin_usage_run(
        **scope, started_at="2026-07-11T10:00:00Z") is True
    assert store.begin_usage_run(
        **scope, started_at="2026-07-11T11:00:00Z") is False

    fresh = WorkspaceStore(root)
    pending = fresh.usage_totals(workspace_id=ws_id)
    assert pending["run_count"] == 0
    assert pending["pending_run_count"] == 1
    assert fresh.usage_totals(
        workspace_id=ws_id,
        since="2026-07-11T10:30:00Z")["pending_run_count"] == 0

    delta = _usage(0.1, 5, 2, 0, 1)
    assert fresh.record_usage_delta(**scope, usage=delta) is True
    complete = WorkspaceStore(root).usage_totals(workspace_id=ws_id)
    assert complete["run_count"] == 1
    assert complete["pending_run_count"] == 0
    _assert_usage(complete["usage_total"], delta)
    assert fresh.record_usage_delta(**scope, usage=delta) is False
    assert fresh.begin_usage_run(**scope) is False
    assert fresh.usage_totals(workspace_id=ws_id)["pending_run_count"] == 0

    with sqlite3.connect(root / ".platform" / "usage.sqlite3") as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_deltas").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_run_intents").fetchone()[0] == 0


def test_usage_run_intent_scope_is_immutable(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_a = store.create("u_a")
    ws_b = store.create("u_a")
    scope = {
        "run_ref": "run_scoped", "account_id": "u_a",
        "workspace_id": ws_a, "agent_id": "client-a", "source": "client",
    }
    assert store.begin_usage_run(**scope) is True
    with pytest.raises(WorkspaceError, match="different scope"):
        store.begin_usage_run(**{**scope, "workspace_id": ws_b})
    with pytest.raises(WorkspaceError, match="different scope"):
        store.record_usage_delta(
            **{**scope, "agent_id": "client-b"}, usage=_usage(turns=1))
    totals = store.usage_totals(workspace_id=ws_a)
    assert totals["run_count"] == 0
    assert totals["pending_run_count"] == 1


def test_usage_run_intent_abort_is_scoped_idempotent_and_never_deletes_delta(
    tmp_path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_a = store.create("u_a")
    ws_b = store.create("u_a")
    scope = {
        "run_ref": "run_not_scheduled", "account_id": "u_a",
        "workspace_id": ws_a, "agent_id": "client-a", "source": "client",
    }
    assert store.begin_usage_run(**scope) is True
    with pytest.raises(WorkspaceError, match="different scope"):
        store.abort_usage_run(**{**scope, "workspace_id": ws_b})
    assert store.usage_totals(workspace_id=ws_a)["pending_run_count"] == 1
    assert store.abort_usage_run(**scope) is True
    assert store.abort_usage_run(**scope) is False

    completed = {**scope, "run_ref": "run_completed"}
    assert store.begin_usage_run(**completed) is True
    assert store.record_usage_delta(
        **completed, usage=_usage(turns=1)) is True
    assert store.abort_usage_run(**completed) is False
    totals = store.usage_totals(workspace_id=ws_a)
    assert totals["run_count"] == 1
    assert totals["pending_run_count"] == 0


def test_concurrent_store_instances_can_cold_start_one_ledger(tmp_path) -> None:
    root = tmp_path / "workspaces"
    owner = WorkspaceStore(root)
    ws_id = owner.create("u_a")
    stores = [WorkspaceStore(root) for _ in range(16)]
    barrier = threading.Barrier(len(stores))

    def write(index: int) -> bool:
        barrier.wait()
        return stores[index].record_usage_delta(
            run_ref=f"cold_{index}", account_id="u_a",
            workspace_id=ws_id, agent_id=f"client-{index}",
            source="client", usage=_usage(turns=1))

    with ThreadPoolExecutor(max_workers=len(stores)) as pool:
        assert all(pool.map(write, range(len(stores))))
    assert owner.usage_totals(workspace_id=ws_id)["run_count"] == len(stores)


def test_usage_totals_projections_share_one_sqlite_snapshot(
    tmp_path, monkeypatch,
) -> None:
    root = tmp_path / "workspaces"
    store = WorkspaceStore(root)
    writer = WorkspaceStore(root)
    ws_id = store.create("u_a")
    store.record_usage_delta(
        run_ref="run_before", account_id="u_a", workspace_id=ws_id,
        agent_id="client-a", source="client", usage=_usage(turns=1))
    store.usage_totals(workspace_id=ws_id)
    writer.usage_totals(workspace_id=ws_id)
    original_connection = store._usage_connection
    injected = False

    class InjectingConnection:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, params=()):
            nonlocal injected
            cursor = self.inner.execute(sql, params)
            if not injected and sql.startswith("SELECT SUM(cost_usd)"):
                injected = True
                writer.record_usage_delta(
                    run_ref="run_during", account_id="u_a",
                    workspace_id=ws_id, agent_id="client-b",
                    source="client", usage=_usage(turns=1))
                writer.begin_usage_run(
                    run_ref="run_pending_during", account_id="u_a",
                    workspace_id=ws_id, agent_id="client-c",
                    source="client")
            return cursor

        def close(self):
            return self.inner.close()

    monkeypatch.setattr(
        store, "_usage_connection",
        lambda: InjectingConnection(original_connection()))
    snapshot = store.usage_totals(workspace_id=ws_id)
    assert injected is True
    assert snapshot["run_count"] == 1
    assert sum(row["run_count"] for row in snapshot["by_agent"]) == 1
    assert sum(row["run_count"] for row in snapshot["by_workspace"]) == 1
    assert sum(row["run_count"] for row in snapshot["by_account"]) == 1
    assert snapshot["pending_run_count"] == 0
    after = writer.usage_totals(workspace_id=ws_id)
    assert after["run_count"] == 2
    assert after["pending_run_count"] == 1


@pytest.mark.parametrize("bad_usage", [
    {"cost_usd": -0.1},
    {"cost_usd": math.nan},
    {"cost_usd": math.inf},
    {"cost_usd": True},
    {"prompt_tokens": -1},
    {"prompt_tokens": 1.5},
    {"prompt_tokens": True},
    {"unknown": 1},
])
def test_invalid_usage_is_refused_without_a_row(tmp_path, bad_usage) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("u_a")
    with pytest.raises(WorkspaceError):
        store.record_usage_delta(
            run_ref="run_bad", account_id="u_a", workspace_id=ws_id,
            agent_id="client-a", source="client", usage=bad_usage)
    assert store.usage_totals(workspace_id=ws_id)["run_count"] == 0


def test_billing_paths_are_engine_owned_and_refusals_are_recorded(
    tmp_path,
) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("u_a")
    for path in ("billing-cumulative.json", "billing",
                 "billing/usage.jsonl"):
        with pytest.raises(AuthorityError):
            store.write_file(ws_id, path, "{}", "brain")
    events, _ = store.hub.read(f"ws:{ws_id}", 0, timeout=0.1)
    refused = {event["data"]["path"] for event in events
               if event["event"] == "authority_violation"}
    assert refused == {
        "billing-cumulative.json", "billing", "billing/usage.jsonl"}


def test_usage_scope_and_source_are_server_owned(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("u_owner")
    with pytest.raises(WorkspaceError, match="does not match"):
        store.record_usage_delta(
            run_ref="run_spoof", account_id="u_attacker", workspace_id=ws_id,
            agent_id="client-a", source="client", usage=_usage())
    with pytest.raises(WorkspaceError, match="source"):
        store.record_usage_delta(
            run_ref="run_source", account_id="u_owner", workspace_id=ws_id,
            agent_id="client-a", source="invoice", usage=_usage())
    with pytest.raises(WorkspaceError, match="requires a workspace"):
        store.record_usage_delta(
            run_ref="run_brain_scope", account_id="u_owner",
            workspace_id=None, agent_id="brain-a", source="brain",
            usage=_usage())
    assert store.usage_totals(workspace_id=ws_id)["run_count"] == 0


def test_usage_timestamps_require_canonical_sortable_utc(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("u_a")
    with pytest.raises(WorkspaceError, match="UTC ISO-8601"):
        store.record_usage_delta(
            run_ref="run_time", account_id="u_a", workspace_id=ws_id,
            agent_id="client-a", source="client", usage=_usage(),
            recorded_at="2026-7-1T1:2:3Z")
    with pytest.raises(WorkspaceError, match="UTC ISO-8601"):
        store.usage_totals(
            workspace_id=ws_id, since="2026-7-1T1:2:3Z")


@pytest.mark.parametrize("user_id", [
    ".", "..", ".platform", ".hidden", "../escape", "a/b", r"a\b",
    r"C:\absolute",
])
def test_workspace_account_id_cannot_escape_root(tmp_path, user_id) -> None:
    root = tmp_path / "workspaces"
    store = WorkspaceStore(root)
    with pytest.raises(WorkspaceError, match="path component"):
        store.create(user_id)
    assert list(root.rglob("status.json")) == []


def test_historically_untrusted_legacy_counter_is_quarantined(tmp_path) -> None:
    root = tmp_path / "workspaces"
    store = WorkspaceStore(root)
    ws_id = store.create("u_a")
    legacy = _usage(0.75, 160, 80, 10, 5)
    legacy_path = root / "u_a" / ws_id / "billing-cumulative.json"
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")

    totals = store.usage_totals(workspace_id=ws_id)
    _assert_usage(totals["usage_total"], _usage())
    assert totals["run_count"] == 0
    assert totals["by_agent"] == []
    # The old file remains a local compatibility view, never canonical
    # hosted billing authority: it was historically brain-writable.
    _assert_usage(store.cumulative_usage(ws_id), legacy)

    with sqlite3.connect(root / ".platform" / "usage.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_deltas").fetchone()[0] == 0




























@pytest.mark.postgres
def test_brain_ack_lost_retry_is_idempotent(brain_api_db, brain_client, tmp_path) -> None:
    from clients.brain.test_asgi_brain import assert_start_ack_loss_is_idempotent
    assert_start_ack_loss_is_idempotent(brain_api_db, brain_client, tmp_path)








@pytest.mark.postgres
def test_timed_out_brain_stays_busy_and_eventually_persists_usage(brain_api_db, brain_client, tmp_path) -> None:
    from clients.brain.test_asgi_brain import assert_active_attempt_settles_once
    assert_active_attempt_settles_once(brain_api_db, brain_client, tmp_path)




@pytest.mark.postgres
def test_brain_host_records_each_completed_turn(brain_api_db, brain_client, tmp_path, monkeypatch) -> None:
    from clients.brain.test_asgi_brain import assert_canonical_reopen
    assert_canonical_reopen(brain_api_db, brain_client, tmp_path, monkeypatch)










