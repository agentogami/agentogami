"""T02.11: migration 0001 part B, the budget, outbox and policy tables, and every constraint holds
(work item 02.11; state-events.md section 4, the single-writer map, rows `budget_scopes`,
`reservations`, `outbox_events`, `event_sequences`, `policy_revisions`; design sections 5, 8.1 and 9).

Each constraint is proven the way 02.10 proves its own: direct inserts that violate it, and a valid
neighbour that still goes in, so a constraint that refuses too much fails as well. The CHECK lists are
frozen in the revision, as history must be; one test reads them back from the migrated
database and compares them with the contract's enums (`ReservationPurpose`, `ReservationStatus`), so
a value added to either without a migration fails here.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from agentogami.contracts import ReservationPurpose, ReservationStatus
from agentogami.kernel.state import tables

pytestmark = pytest.mark.postgres

CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"
STARTED = "2026-10-12T09:00:00+00:00"


# --- valid rows; a test overrides the column it breaks -------------------------------------------


def scope_row(state_db: Any, **overrides: Any) -> dict[str, Any]:
    """A root-run scope row (design section 9.1): money, both limits and both counters."""
    row = {
        "client_id": "c1", "tenant_id": "t1", "kind": "root_run", "key": state_db.new_id("run"), "period": "run",
        "currency": "USD", "allowance": 2_000_000, "settled": 0, "held": 0,
        "max_model_requests": 40, "max_tool_calls": 80, "model_requests": 0, "tool_calls": 0,
        "recent_fingerprints": [],
    }
    row.update(overrides)
    return row


def reservation_row(state_db: Any, **overrides: Any) -> dict[str, Any]:
    """A reservation that holds its bound: admitted, not yet settled (design section 9.3)."""
    root = state_db.new_id("run")
    row = {
        "client_id": "c1", "tenant_id": "t1", "attempt_id": state_db.new_id("attempt"), "run_id": root,
        "root_run_id": root, "segment_id": state_db.new_id("segment"), "generation": 1, "purpose": "main",
        "role": "main", "model": "anthropic:model", "currency": "USD", "bound": 500_000, "held": 500_000,
        "actual": None, "scopes": [{"kind": "root_run", "key": root, "period": "run"}], "status": "held",
    }
    row.update(overrides)
    return row


def event_row(state_db: Any, **overrides: Any) -> dict[str, Any]:
    """An outbox row with the design section 5 `Event` envelope, not yet exported."""
    run = state_db.new_id("run")
    row = {
        "client_id": "c1", "tenant_id": "t1", "event_id": state_db.new_id("event"), "schema_version": 1, "seq": 1,
        "ts": STARTED, "type": "run.admitted", "session_id": state_db.new_id("session"), "run_id": run,
        "segment_id": None, "root_run_id": run, "parent_run_id": None, "op_id": None, "attempt_id": None,
        "payload": {"status": "admitted"}, "exported_at": None,
    }
    row.update(overrides)
    return row


def policy_row(state_db: Any, **overrides: Any) -> dict[str, Any]:
    row = {
        "client_id": "c1", "tenant_id": "t1", "revision": 1, "content_hash": state_db.new_id("hash"),
        "content": {"read_only": False}, "author": "admin-1", "effective_at": STARTED,
    }
    row.update(overrides)
    return row


def _violates(state_db: Any, table: Any, row: dict[str, Any], constraint: str, sqlstate: str) -> None:
    """Inserting `row` fails on exactly `constraint`."""
    with pytest.raises(IntegrityError) as caught:
        state_db.insert(table, row)
    assert caught.value.orig.sqlstate == sqlstate, caught.value
    assert caught.value.orig.diag.constraint_name == constraint, caught.value


def _columns(state_db: Any, table: str) -> dict[str, tuple[str, bool, str | None]]:
    rows = state_db.execute(
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = :t",
        {"t": table},
    )
    return {name: (data_type, nullable == "YES", default) for name, data_type, nullable, default in rows}


# --- reservations -------------------------------------------------------------------------------


def test_reservations_purpose_check_rejects_unknown_purpose(state_db: Any) -> None:
    """state-events.md L54: CHECK on `purpose`. Every `ReservationPurpose` goes in; an unknown value is
    refused, on insert and on update."""
    for purpose in ReservationPurpose:
        state_db.insert(tables.reservations, reservation_row(state_db, purpose=purpose.value))
    _violates(state_db, tables.reservations, reservation_row(state_db, purpose="hold"),
              "ck_reservations_purpose", CHECK_VIOLATION)
    row = reservation_row(state_db)
    state_db.insert(tables.reservations, row)
    with pytest.raises(IntegrityError) as caught:
        state_db.execute(update(tables.reservations).where(tables.reservations.c.attempt_id == row["attempt_id"])
                         .values(purpose="MAIN"))
    assert caught.value.orig.diag.constraint_name == "ck_reservations_purpose"


def test_reservations_status_check_rejects_unknown_status(state_db: Any) -> None:
    """state-events.md L54: CHECK on `status`, `held` or `settled`. A held reservation has no actual
    yet, a settled one has its actual; any other status is refused."""
    state_db.insert(tables.reservations, reservation_row(state_db, status="held"))
    state_db.insert(tables.reservations, reservation_row(state_db, status="settled", held=0, actual=120_000))
    _violates(state_db, tables.reservations, reservation_row(state_db, status="released"),
              "ck_reservations_status", CHECK_VIOLATION)


def test_a_reservation_is_settled_exactly_when_it_has_an_actual_and_never_holds_over_its_bound(
    state_db: Any,
) -> None:
    """The `Reservation` record's own rules (contracts.py `Reservation`, design section 9.3): usage that
    is unknown stays unknown, so `settled` and an `actual` go together; a hold is at most the
    bound; an actual above the bound is recorded as it is (an overrun), and a settlement at zero is
    an `actual` of 0, not an unknown one."""
    state_db.insert(tables.reservations, reservation_row(state_db, status="settled", held=0, actual=0))
    state_db.insert(tables.reservations, reservation_row(state_db, status="settled", held=0, actual=900_000))  # overrun
    state_db.insert(tables.reservations, reservation_row(state_db, held=0))  # a hold fully released, still unsettled
    _violates(state_db, tables.reservations, reservation_row(state_db, status="settled", held=0, actual=None),
              "ck_reservations_settled_iff_actual", CHECK_VIOLATION)
    _violates(state_db, tables.reservations, reservation_row(state_db, status="held", actual=1),
              "ck_reservations_settled_iff_actual", CHECK_VIOLATION)
    _violates(state_db, tables.reservations, reservation_row(state_db, held=500_001),
              "ck_reservations_held_within_bound", CHECK_VIOLATION)


@pytest.mark.parametrize("column", ["bound", "held", "actual"])
def test_reservation_money_is_never_negative(state_db: Any, column: str) -> None:
    """Money is integer micro-units, never below zero (design section 9.1; contracts `Cost.amount`)."""
    overrides: dict[str, Any] = {column: -1}
    if column == "actual":
        overrides["status"] = "settled"
    _violates(state_db, tables.reservations, reservation_row(state_db, **overrides),
              f"ck_reservations_{column}_nonneg", CHECK_VIOLATION)


def test_reservation_attempt_id_is_the_key(state_db: Any) -> None:
    """state-events.md L54: PK `attempt_id`. One reservation per attempt, whichever client sent it; the
    admission that races another for the same attempt loses on the key (design section 9.3)."""
    first = reservation_row(state_db)
    state_db.insert(tables.reservations, first)
    _violates(state_db, tables.reservations, {**first, "client_id": "c2", "bound": 1, "held": 1},
              "pk_reservations", UNIQUE_VIOLATION)


# --- budget_scopes ------------------------------------------------------------------------------


def test_budget_scopes_are_keyed_by_client_kind_key_and_period(state_db: Any) -> None:
    """state-events.md L53: PK (`client_id`, `kind`, `key`, `period`). The same scope in another period,
    kind or client is another row; a second row for the same four is refused."""
    first = scope_row(state_db)
    state_db.insert(tables.budget_scopes, first)
    _violates(state_db, tables.budget_scopes, {**first, "tenant_id": "t2", "allowance": 1},
              "pk_budget_scopes", UNIQUE_VIOLATION)
    for column, value in (("period", "2026-10-13"), ("kind", "principal"), ("client_id", "c2"), ("key", "other")):
        state_db.insert(tables.budget_scopes, {**first, column: value})


@pytest.mark.parametrize(
    "column", ["allowance", "settled", "held", "max_model_requests", "max_tool_calls", "model_requests", "tool_calls"]
)
def test_budget_scope_money_and_counters_are_never_negative(state_db: Any, column: str) -> None:
    """Integers that never fall below zero: the brake rule compares settled + held with the allowance
    (design section 9.2), and a limit is a count (contracts `BudgetScope`)."""
    _violates(state_db, tables.budget_scopes, scope_row(state_db, **{column: -1}),
              f"ck_budget_scopes_{column}_nonneg", CHECK_VIOLATION)
    state_db.insert(tables.budget_scopes, scope_row(state_db, **{column: 0}))


def test_a_deployment_scope_holds_money_only(state_db: Any) -> None:
    """A deployment or principal row has no model-request or tool-call limits (contracts `BudgetScope`:
    `None`), and no fingerprints: the column defaults to an empty list."""
    row = scope_row(state_db, kind="deployment", period="2026-10-12", max_model_requests=None, max_tool_calls=None)
    del row["recent_fingerprints"]
    state_db.insert(tables.budget_scopes, row)
    assert state_db.execute(
        "SELECT recent_fingerprints, max_model_requests FROM budget_scopes WHERE key = :k", {"k": row["key"]}
    ) == [([], None)]


def test_budget_scope_keeps_at_most_twenty_fingerprint_pairs(state_db: Any) -> None:
    """state-events.md L53 and `recent_fingerprints` is the last 20 call and result pairs, a JSON
    array (the manager's cap for 02.62: a period-4 cycle to its 5th lap). 20 go in, 21 do not, and a value
    that is not an array does not."""
    pairs = [[f"call-{n}", f"result-{n}"] for n in range(21)]
    state_db.insert(tables.budget_scopes, scope_row(state_db, recent_fingerprints=pairs[:20]))
    _violates(state_db, tables.budget_scopes, scope_row(state_db, recent_fingerprints=pairs),
              "ck_budget_scopes_recent_fingerprints", CHECK_VIOLATION)
    _violates(state_db, tables.budget_scopes, scope_row(state_db, recent_fingerprints={"call": "result"}),
              "ck_budget_scopes_recent_fingerprints", CHECK_VIOLATION)


# --- outbox_events and event_sequences -----------------------------------------------------------


def test_outbox_events_are_unique_per_run_and_seq(state_db: Any) -> None:
    """state-events.md L55: PK `event_id` and UNIQUE (`run_id`, `seq`). A run never holds one sequence
    number twice, so the cursor "after seq N" names one place; another run may reuse the number."""
    first = event_row(state_db)
    state_db.insert(tables.outbox_events, first)
    _violates(state_db, tables.outbox_events, {**first, "event_id": state_db.new_id("event")},
              "uq_outbox_events_run_seq", UNIQUE_VIOLATION)
    _violates(state_db, tables.outbox_events, {**first, "seq": 2}, "pk_outbox_events", UNIQUE_VIOLATION)
    state_db.insert(tables.outbox_events, {**first, "event_id": state_db.new_id("event"), "seq": 2})
    state_db.insert(tables.outbox_events, {**first, "event_id": state_db.new_id("event"), "run_id": state_db.new_id("run")})


def test_outbox_events_sequence_starts_at_one(state_db: Any) -> None:
    """A cursor of 0 is the start of a run (state-events.md L66-67; contracts `Event.seq`), so the first
    event is seq 1: seq 0 is refused."""
    _violates(state_db, tables.outbox_events, event_row(state_db, seq=0), "ck_outbox_events_seq_positive", CHECK_VIOLATION)


def test_outbox_unexported_events_have_a_partial_index(state_db: Any) -> None:
    """state-events.md L55: "`exported_at`, with a partial index where it is null": the relay reads the
    committed rows no exporter has taken yet, per run in seq order. The index holds only those rows."""
    [(definition,)] = state_db.execute(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'outbox_events' "
        "AND indexname = 'ix_outbox_events_unexported'"
    )
    assert definition.startswith("CREATE INDEX"), definition  # not UNIQUE: the unique key is (run_id, seq)
    assert "(run_id, seq)" in definition, definition
    assert definition.endswith("WHERE (exported_at IS NULL)"), definition
    # An exported event is still a valid row (the relay sets `exported_at` after delivery).
    exported = event_row(state_db, exported_at=STARTED)
    state_db.insert(tables.outbox_events, exported)


def test_event_sequences_hold_one_counter_per_run(state_db: Any) -> None:
    """state-events.md L56: PK `run_id`, `last_seq`. One counter per run; it starts at 0 and the flush
    moves it with ``UPDATE ... SET last_seq = last_seq + n RETURNING`` (state-events.md L65)."""
    run = state_db.new_id("run")
    first = {"client_id": "c1", "tenant_id": "t1", "run_id": run, "last_seq": 0}
    state_db.insert(tables.event_sequences, first)
    _violates(state_db, tables.event_sequences, {**first, "last_seq": 5}, "pk_event_sequences", UNIQUE_VIOLATION)
    _violates(state_db, tables.event_sequences, {**first, "run_id": state_db.new_id("run"), "last_seq": -1},
              "ck_event_sequences_last_seq", CHECK_VIOLATION)
    assert state_db.execute(
        "UPDATE event_sequences SET last_seq = last_seq + 3 WHERE run_id = :r RETURNING last_seq", {"r": run}
    ) == [(3,)]


# --- policy_revisions ---------------------------------------------------------------------------


def test_policy_revisions_are_unique_per_client_revision_and_per_content_hash(empty_state_db: Any) -> None:
    """0001's historical state-events.md L57 contract: PK (`client_id`, `revision`), and one row per
    distinct content hash per client, so a re-save of the same policy writes no new revision. Another
    client may hold the same hash and the same revision number. 0003's repeat-content
    upgrade and current primary key are proven in test_policy_revision_history.py."""
    from test_state_migration_0002 import _alembic_upgrade
    state_db = empty_state_db
    _alembic_upgrade(state_db, "0001")
    first = policy_row(state_db)
    state_db.insert(tables.policy_revisions, first)
    _violates(state_db, tables.policy_revisions, {**first, "content_hash": state_db.new_id("hash")},
              "pk_policy_revisions", UNIQUE_VIOLATION)
    _violates(state_db, tables.policy_revisions, {**first, "revision": 2},
              "uq_policy_revisions_client_content_hash", UNIQUE_VIOLATION)
    state_db.insert(tables.policy_revisions, {**first, "client_id": "c2"})
    state_db.insert(tables.policy_revisions, {**first, "revision": 2, "content_hash": state_db.new_id("hash")})


# --- the schema as a whole -----------------------------------------------------------------------


def test_part_b_money_is_bigint_and_counters_are_integers(state_db: Any) -> None:
    """Integers for money, in micro-units, as `BIGINT` (design section 9.1; the brief's units): the
    allowance, settled and held amounts of a scope, and the bound, hold and actual of a reservation."""
    for table, money in (("budget_scopes", ("allowance", "settled", "held")), ("reservations", ("bound", "held", "actual"))):
        columns = _columns(state_db, table)
        assert {name: columns[name][0] for name in money} == dict.fromkeys(money, "bigint"), table
        assert columns["currency"][:2] == ("text", False), table
    scopes = _columns(state_db, "budget_scopes")
    assert {scopes[name][0] for name in ("max_model_requests", "max_tool_calls", "model_requests", "tool_calls")} == {"integer"}
    assert _columns(state_db, "reservations")["actual"][1] is True  # unknown stays unknown


def test_part_b_check_lists_match_the_contract_enums(state_db: Any) -> None:
    """The CHECK lists on `reservations`, read back from the migrated database, are the contract's enums
    exactly. 0001 freezes them as literals (history never changes), so a value added to
    `ReservationPurpose` or `ReservationStatus` fails here until a new revision changes the database."""

    def quoted(definition: str) -> set[str]:
        return set(re.findall(r"'([^']*)'::text", definition))

    checks = dict(state_db.execute(
        "SELECT c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND t.relname = 'reservations' AND c.contype = 'c'"
    ))
    assert quoted(checks["ck_reservations_purpose"]) == {p.value for p in ReservationPurpose}
    assert quoted(checks["ck_reservations_status"]) == {s.value for s in ReservationStatus}
