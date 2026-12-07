"""T02.30: runtime `start` (work item 02.30; runtime-hosts.md sections 2 row 1, 4 and 6; design section 7.1
L541-553, I10 L531, section 14 #21).

`start(principal, session_id, input, request_key, supersede=False)` is one unit of work in the principal's
scope:

- dedupe (I10): the `run_requests` row keyed by client, tenant, subject and request key, with the sha256
  fingerprint of (session, input, supersede, mode): the same body is the same run, another body is
  `Conflict(request_key_reused)`;
- one nonterminal run per session (I10): a busy session is `Conflict(session_busy)` naming the active run and
  its status; `supersede` cancels an `interrupted` or `waiting_approval` run in the same transaction, through
  `reject_pending`, and refuses `running` and `admitted` (`cancel_first`) and `needs_reconciliation`
  (`resolve_first`);
- session ownership: a session belongs to the subject that started its first run, and is `NotFound`
  for any other subject, whose request key (also the owner's) never resolves to the owner's run; a session id
  is per tenant: the same id in two tenants is two sessions;
- the run is admitted with its spec hash, core release, principal, root scope, deadline, policy revision and
  input, at generation 0, with its root-run budget row and `run.admitted`;
- a refusal writes nothing, and without the store the start is `StateUnavailable`.

The two-subject and same-session races, and the locked row deciding ownership, are in
`test_runtime_start_races.py`, the fingerprint (no database)
in `test_runtime_fingerprint.py`. compose (02.90) and policy's `root_scope` (02.82) are not on this base:
the spec ref is a literal and the root scope a stub (`runtime_harness.py`).
"""

from __future__ import annotations

import traceback
from typing import Any

import pytest
from runtime_harness import (
    CORE_RELEASE,
    CURRENCY,
    DEADLINE,
    LIMITS,
    NOW,
    POLICY_REVISION,
    ROOT_SCOPE,
    SCOPE,
    SPEC_REF,
    Ports,
    RuntimeDb,
    make_runtime,
    principal,
    start_while_the_first_holds_its_key,
)

from agentogami.contracts import Conflict, ConflictKind, NotFound, RunScope, RunStatus, StateUnavailable
from agentogami.kernel.state import make_engine, run_async
from agentogami.kernel.state.request_keys import request_key_digest

pytestmark = pytest.mark.postgres

# A port nothing listens on: the store is unreachable (tests/kernel/state/test_state_unit_of_work.py L50).
UNREACHABLE = "postgresql+psycopg://agentogami:not-the-password@127.0.0.1:1/agentogami_test?connect_timeout=1"


def test_start_admits_a_run_with_its_spec_scope_and_input(runtime_db: RuntimeDb, ports: Ports) -> None:
    """Design section 7.1 step 3: the run starts `admitted` with the spec hash and core release, the root
    `RunScope` and its absolute deadline, the policy revision, generation 0 and the input on the row, and
    `run.admitted` is emitted in the same transaction. The event names the session, spec, release and policy
    revision, never the input text or the principal's scopes."""
    session_id, who = runtime_db.new_id("session"), principal(runtime_db.new_id("user"))

    run_id = runtime_db.start(who, session_id, "find order o-1", "k-1", ports=ports)

    row = runtime_db.run_row(run_id)
    assert {name: row[name] for name in (
        "client_id", "tenant_id", "session_id", "root_run_id", "parent_run_id", "status", "limit_reason",
        "spec_hash", "core_release", "policy_revision", "input", "result", "generation", "active_time_s",
        "active_since", "cancel_requested", "lease_owner", "lease_expires_at", "revision", "resume_requested",
        "policy_denials",
    )} == {
        "client_id": "c1", "tenant_id": "t1", "session_id": session_id, "root_run_id": run_id,
        "parent_run_id": None, "status": "admitted", "limit_reason": None, "spec_hash": SPEC_REF.spec_hash,
        "core_release": CORE_RELEASE, "policy_revision": POLICY_REVISION, "input": "find order o-1", "result": None,
        "generation": 0, "active_time_s": 0.0, "active_since": None, "cancel_requested": False, "lease_owner": None,
        "lease_expires_at": None, "revision": 0, "resume_requested": False, "policy_denials": 0,
    }
    assert row["principal"] == {
        "client_id": "c1", "tenant_id": "t1", "subject_id": who.subject_id, "kind": "user", "scopes": ["tools.read"]
    }
    assert RunScope.model_validate(row["scope"]) == ROOT_SCOPE
    assert row["deadline"] == DEADLINE
    assert ports.root_scope.calls == [(who, NOW)]

    [request] = runtime_db.requests(who.subject_id)
    assert (request["client_id"], request["tenant_id"], request["request_key"], request["run_id"]) == ("c1", "t1", request_key_digest("k-1"), run_id)

    [event] = runtime_db.events(run_id)
    assert (event["type"], event["seq"], event["session_id"]) == ("run.admitted", 1, session_id)
    assert event["payload"] == {
        "session_id": session_id, "spec_hash": SPEC_REF.spec_hash, "core_release": CORE_RELEASE,
        "policy_revision": POLICY_REVISION, "origin": "unclassified",
    }
    assert ports.emit.types() == ["run.admitted"]


def test_start_opens_the_root_run_budget_row(runtime_db: RuntimeDb, ports: Ports) -> None:
    """Design section 9.1; budget's `open_root_scope` (02.60) in the start transaction: the run tree's
    root-run row carries the root scope's limits, in the deployment's currency, with nothing held, settled or
    counted."""
    run_id = runtime_db.start(principal(runtime_db.new_id("user")), runtime_db.new_id("session"), "hi", "k-1", ports=ports)

    [row] = runtime_db.budget_rows(run_id)
    assert {name: row[name] for name in (
        "client_id", "tenant_id", "kind", "key", "period", "currency", "allowance", "settled", "held",
        "max_model_requests", "max_tool_calls", "model_requests", "tool_calls",
    )} == {
        "client_id": "c1", "tenant_id": "t1", "kind": "root_run", "key": run_id, "period": "run", "currency": CURRENCY,
        "allowance": LIMITS.spend, "settled": 0, "held": 0, "max_model_requests": LIMITS.model_requests,
        "max_tool_calls": LIMITS.tool_calls, "model_requests": 0, "tool_calls": 0,
    }


@pytest.mark.parametrize("timing", ["sequential", "concurrent"])
def test_duplicate_start_returns_the_same_run(runtime_db: RuntimeDb, timing: str) -> None:
    """I10; design section 14 #21; A5's `test_a5_duplicate_start_returns_same_run` on the kernel: the same
    request key with the same body is the same run, one `runs` row and one `run.admitted`, also while that
    run holds the session (a lost-acceptance replay resolves to its run, never to `session_busy`). In the
    concurrent case the second start arrives while the first holds its `run_requests` row uncommitted: it
    waits on that row, then reads the committed one and returns its run."""
    who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")
    ports = Ports()
    if timing == "sequential":
        results: list[Any] = [runtime_db.start(who, session_id, "hello", "k-1", ports=ports) for _ in range(2)]
    else:
        results = start_while_the_first_holds_its_key(runtime_db, who, session_id, ports)

    assert all(isinstance(result, str) for result in results), results
    assert results[0] == results[1]
    assert [row["run_id"] for row in runtime_db.runs_in(session_id)] == [results[0]]
    assert [event["type"] for event in runtime_db.events(results[0])] == ["run.admitted"]
    assert [row["run_id"] for row in runtime_db.requests(who.subject_id)] == [results[0]]
    assert len(ports.root_scope.calls) == 1


@pytest.mark.parametrize("change", ["input", "supersede", "session"])
def test_changed_body_same_key_is_request_key_reused(runtime_db: RuntimeDb, change: str) -> None:
    """I10; design section 7.1 step 1; A5's `test_a5_changed_body_same_key_is_conflict` on the kernel: the
    same request key with another body (each field of the fingerprint in turn) is
    `Conflict(request_key_reused)`, and nothing is written."""
    who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")
    first = runtime_db.start(who, session_id, "hello", "k-1")
    second = {
        "input": dict(session_id=session_id, input="hello again", supersede=False),
        "supersede": dict(session_id=session_id, input="hello", supersede=True),
        "session": dict(session_id=runtime_db.new_id("session"), input="hello", supersede=False),
    }[change]
    before = runtime_db.snapshot()

    with pytest.raises(Conflict) as conflict:
        runtime_db.start(who, second["session_id"], second["input"], "k-1", supersede=second["supersede"])

    assert conflict.value.kind is ConflictKind.REQUEST_KEY_REUSED
    assert (conflict.value.active_run_id, conflict.value.status) == (None, None)
    assert runtime_db.snapshot() == before
    assert [row["run_id"] for row in runtime_db.runs_in(session_id)] == [first]


def test_rejected_start_mutates_nothing(runtime_db: RuntimeDb, ports: Ports) -> None:
    """Ported from tests/test_consolidated_fixes.py::TestBusyRejectionIsPure::test_rejected_run_mutates_nothing
    (legacy: a run refused because the agent is busy reaches neither its history nor its store), on the
    kernel's tables: a start refused because the session is busy, or because its key was used with another
    body, leaves every table as it was (no request key, run, budget row, event or sequence) and never asks
    policy for a scope."""
    who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")
    runtime_db.start(who, session_id, "first", "k-1")
    before = runtime_db.snapshot()

    with pytest.raises(Conflict) as busy:
        runtime_db.start(who, session_id, "second", "k-2", ports=ports)
    assert busy.value.kind is ConflictKind.SESSION_BUSY
    assert runtime_db.snapshot() == before

    with pytest.raises(Conflict) as reused:
        runtime_db.start(who, session_id, "second", "k-1", ports=ports)
    assert reused.value.kind is ConflictKind.REQUEST_KEY_REUSED
    assert runtime_db.snapshot() == before

    assert all("second" not in row for rows in runtime_db.snapshot().values() for row in rows)
    assert (ports.root_scope.calls, ports.emit.drafts, ports.rejector.calls) == ([], [], [])


@pytest.mark.parametrize("status", ["admitted", "running", "waiting_approval", "interrupted", "needs_reconciliation"])
def test_busy_session_conflict_names_active_run(runtime_db: RuntimeDb, status: str) -> None:
    """I10; design section 7.1 step 2: a session with a nonterminal run, in each nonterminal status, refuses
    a start without `supersede` with `Conflict(session_busy)` naming that run and its status, so the host
    builds its 409 without parsing text. The session's ended run is not the one named."""
    who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")
    runtime_db.seed_run(session_id, "completed", subject_id=who.subject_id)
    active = runtime_db.seed_run(session_id, status, subject_id=who.subject_id)

    with pytest.raises(Conflict) as conflict:
        runtime_db.start(who, session_id, "hello", "k-1")

    assert (conflict.value.kind, conflict.value.active_run_id, conflict.value.status) == (
        ConflictKind.SESSION_BUSY, active, RunStatus(status)
    )


def test_start_on_a_session_whose_runs_ended_admits_a_new_run(runtime_db: RuntimeDb) -> None:
    """I10 counts nonterminal runs only: a session whose runs all ended takes a new run, without
    `supersede`, and the ended runs are left as they were."""
    who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")
    ended = [runtime_db.seed_run(session_id, status, subject_id=who.subject_id) for status in ("completed", "cancelled")]
    before = [runtime_db.run_row(run_id) for run_id in ended]

    run_id = runtime_db.start(who, session_id, "hello", "k-1")

    assert runtime_db.run_row(run_id)["status"] == "admitted"
    assert [runtime_db.run_row(run_id) for run_id in ended] == before


@pytest.mark.parametrize("status", ["interrupted", "waiting_approval"])
def test_supersede_cancels_clean_interrupted_run(runtime_db: RuntimeDb, ports: Ports, status: str) -> None:
    """Design section 7.1 step 2; runtime-hosts.md section 2 row 1: `supersede` cancels the session's clean
    `interrupted` run, or its `waiting_approval` run, in the start's transaction: the old run is `cancelled`
    and flagged at its own generation, `reject_pending` ran in that transaction (it saw the run already
    `cancelled`, in the start's scope), the outbox has `run.cancelled` for the old run and `run.admitted`
    for the new one, and the new run is `admitted`."""
    who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")
    old = runtime_db.seed_run(session_id, status, subject_id=who.subject_id, generation=2)

    new = runtime_db.start(who, session_id, "try again", "k-1", supersede=True, ports=ports)

    old_row = runtime_db.run_row(old)
    assert (old_row["status"], old_row["cancel_requested"], old_row["generation"], old_row["revision"]) == (
        "cancelled", True, 2, 4
    )
    assert ports.rejector.calls == [(old, SCOPE, "cancelled")]
    assert [(event["type"], event["payload"]) for event in runtime_db.events(old)] == [
        ("run.cancelled", {"generation": 2, "segment_id": None, "superseded_by": new})  # the one payload (02.34)
    ]
    assert [event["type"] for event in runtime_db.events(new)] == ["run.admitted"]
    assert ports.emit.types() == ["run.cancelled", "run.admitted"]
    assert runtime_db.run_row(new)["status"] == "admitted"
    assert [row["run_id"] for row in runtime_db.runs_in(session_id)] == [old, new]


@pytest.mark.parametrize(("status", "kind"), [
    ("running", ConflictKind.CANCEL_FIRST),
    ("admitted", ConflictKind.CANCEL_FIRST),
    ("needs_reconciliation", ConflictKind.RESOLVE_FIRST),
])
def test_supersede_refuses_running_run(runtime_db: RuntimeDb, ports: Ports, status: str, kind: ConflictKind) -> None:
    """Design section 7.1 step 2 ("never a `running` one"): `supersede` refuses a run a worker may hold
    (`running`, or `admitted` and about to be claimed) with `Conflict(cancel_first)`, and a run with an
    operation to reconcile with `Conflict(resolve_first)`. Nothing is written, `reject_pending` is not
    called and policy is not asked."""
    who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")
    runtime_db.seed_run(session_id, status, subject_id=who.subject_id)
    before = runtime_db.snapshot()

    with pytest.raises(Conflict) as conflict:
        runtime_db.start(who, session_id, "try again", "k-1", supersede=True, ports=ports)

    assert conflict.value.kind is kind
    assert runtime_db.snapshot() == before
    assert (ports.rejector.calls, ports.root_scope.calls, ports.emit.drafts) == ([], [], [])


@pytest.mark.parametrize("owners_run", ["active", "ended"])
def test_start_on_another_subjects_session_is_not_found(runtime_db: RuntimeDb, ports: Ports, owners_run: str) -> None:
    """runtime-hosts.md section 10 question 2: a session belongs to the subject that started its
    first run. Another subject of the same tenant who starts on it, with or without `supersede`, and even
    with the owner's request key (the owner started through `start`, so its `run_requests` row is there, and
    one case sends its very body), gets `NotFound` for the session, which names neither its run nor its
    status, and nothing is written: the dedupe never crosses subjects, so the other subject is neither
    handed the owner's run (a replay) nor told that the key is taken (`request_key_reused`). The owner's
    own replay still returns its run."""
    owner, other = principal(runtime_db.new_id("owner")), principal(runtime_db.new_id("other"))
    session_id = runtime_db.new_id("session")
    owned = runtime_db.start(owner, session_id, "x", "k-1")
    if owners_run == "ended":
        runtime_db.execute("UPDATE runs SET status = 'completed' WHERE run_id = :r", {"r": owned})
    before = runtime_db.snapshot()

    # The first body is the owner's own ("x", no supersede); the second differs only in `supersede`.
    for supersede in (False, True):
        with pytest.raises(NotFound) as refused:
            runtime_db.start(other, session_id, "x", "k-1", supersede=supersede, ports=ports)
        assert owned not in "".join(traceback.format_exception(refused.value))

    assert runtime_db.snapshot() == before
    assert runtime_db.requests(other.subject_id) == []
    assert (ports.rejector.calls, ports.root_scope.calls, ports.emit.drafts) == ([], [], [])
    assert runtime_db.start(owner, session_id, "x", "k-1") == owned


def test_one_request_key_for_two_subjects_is_two_runs(runtime_db: RuntimeDb) -> None:
    """I10; the dedupe key includes the subject. Two subjects who use the same request key on their own
    sessions get two runs, and each one's replay resolves to its own run, never to the other's."""
    one, two = principal(runtime_db.new_id("one")), principal(runtime_db.new_id("two"))
    session_one, session_two = runtime_db.new_id("session"), runtime_db.new_id("session")

    run_one = runtime_db.start(one, session_one, "hello", "k-1")
    run_two = runtime_db.start(two, session_two, "hello", "k-1")

    assert run_one != run_two
    assert [row["run_id"] for row in runtime_db.runs_in(session_one)] == [run_one]
    assert [row["run_id"] for row in runtime_db.runs_in(session_two)] == [run_two]
    assert [row["run_id"] for row in runtime_db.requests(one.subject_id)] == [run_one]
    assert [row["run_id"] for row in runtime_db.requests(two.subject_id)] == [run_two]
    assert runtime_db.start(one, session_one, "hello", "k-1") == run_one
    assert runtime_db.start(two, session_two, "hello", "k-1") == run_two


def test_the_same_session_id_in_two_tenants_is_two_independent_sessions(runtime_db: RuntimeDb) -> None:
    """Design section 7.1 L541-553 (a start is one unit of work in its principal's client and tenant), I10
    (one nonterminal run per session, scoped by tenant: `uq_runs_nonterminal_session`). The same session id
    and the same request key in tenants t1 and t2, for a subject who has the same id in both, give two
    sessions: both start, each one's busy conflict names that tenant's own run, and a supersede in one
    leaves the other's run as it was. The locking read must carry its tenant: without it, t2's start meets
    t1's run."""
    session_id, subject_id = runtime_db.new_id("session"), runtime_db.new_id("user")
    one, two = principal(subject_id, tenant_id="t1"), principal(subject_id, tenant_id="t2")

    run_one = runtime_db.start(one, session_id, "a", "k-1")
    run_two = runtime_db.start(two, session_id, "b", "k-1")

    assert run_one != run_two
    assert {row["tenant_id"]: (row["run_id"], row["status"]) for row in runtime_db.runs_in(session_id)} == {
        "t1": (run_one, "admitted"), "t2": (run_two, "admitted"),
    }
    assert {row["tenant_id"]: row["run_id"] for row in runtime_db.rows(
        "run_requests", "subject_id = :s", {"s": subject_id}
    )} == {"t1": run_one, "t2": run_two}

    for who, own, theirs in ((one, run_one, run_two), (two, run_two, run_one)):
        with pytest.raises(Conflict) as busy:
            runtime_db.start(who, session_id, "c", "k-2")
        assert (busy.value.kind, busy.value.active_run_id, busy.value.status) == (
            ConflictKind.SESSION_BUSY, own, RunStatus.ADMITTED
        )
        assert theirs not in str(busy.value)

    runtime_db.execute("UPDATE runs SET status = 'interrupted' WHERE run_id = :r", {"r": run_one})
    new_one = runtime_db.start(one, session_id, "d", "k-3", supersede=True)

    assert {row["run_id"]: row["status"] for row in runtime_db.runs_in(session_id)} == {
        run_one: "cancelled", new_one: "admitted", run_two: "admitted",
    }


def test_start_with_the_database_down_is_state_unavailable(ports: Ports) -> None:
    """I12: with the store unreachable the start is `StateUnavailable` with `commit_unknown` false (nothing
    can have committed), and nothing is asked of policy or queued to the outbox: no fallback to memory.
    The store is a refused port, as in tests/kernel/state/test_state_unit_of_work.py; the `pg_outage`
    proxy comes with 02.14."""
    engine = make_engine(UNREACHABLE, pooled=False)

    async def go() -> str:
        try:
            return await make_runtime(engine, ports).start(principal(), "s-1", "hello", "k-1")
        finally:
            await engine.dispose()

    with pytest.raises(StateUnavailable) as unavailable:
        run_async(go())

    assert unavailable.value.commit_unknown is False
    assert (ports.root_scope.calls, ports.emit.drafts) == ([], [])
