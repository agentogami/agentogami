"""item 10 S7 (S6.2 F5, S6.3 F3): nothing is served, replayed, started or claimed for a workspace
that is retiring or erased.

- the outbox relay never exports (and never counts as lag) an event of such a workspace's run, by the run's
  receipt (after the payload purge) or by its origin's lifecycle state (before it);
- an open run stream of an erased run ends (the S5 lookup runs every page);
- no run start into the workspace, no upload or start into a conversation the erasure removed (while another
  workspace's run still holds a shared conversation, it continues);
- no new task claim or trigger occurrence (those fences are in test_task_run_origin.py and
  tests/hosts/test_trigger_run_origin.py).
Workspace-store readers and the retained SSE stream are in tests/hosts/test_workspace_retirement_reads.py."""

from __future__ import annotations

from uuid import uuid4

import pytest
from runtime_harness import Ports, make_runtime
from sqlalchemy import select, update
from test_dispatch_policy_erasure import _purge as _purge_core
from test_run_erasure import OWNER, _binding, _bound_root, _lifecycle, _planted_run, _purge, _retire

from agentogami.contracts import GuardViolation, NotFound, Scope
from agentogami.kernel.events.relay import OutboxRelay, outbox_lag
from agentogami.kernel.events.stream import EventStream
from agentogami.kernel.policy.conversation import check_conversation_owner
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.erased import RunErased

pytestmark = pytest.mark.postgres


class Capture:
    def __init__(self):
        self.events = []

    async def export(self, batch):
        self.events.extend(batch)


async def _relay(engine):
    capture = Capture()
    relay = OutboxRelay(SqlUnitOfWorkFactory(engine), capture, "c1", batch_size=5000)
    await relay.run_once()
    lag = await outbox_lag(SqlUnitOfWorkFactory(engine), "c1", __import__("datetime").datetime.now(
        __import__("datetime").timezone.utc))
    return capture.events, lag


def _unexported(db, run_id):
    return db.run(lambda engine: _count(engine, run_id))


async def _count(engine, run_id):
    async with engine.connect() as conn:
        return (await conn.execute(select(tables.outbox_events.c.exported_at).where(
            tables.outbox_events.c.run_id == run_id))).scalars().all()


def test_the_relay_skips_a_workspace_that_is_retiring_before_its_receipts_exist(runtime_db):
    """The state clause: the run's origin names a workspace whose lifecycle is no longer `active`."""
    retiring, other = _binding(), _binding()
    a, _, _ = _bound_root(runtime_db, retiring)
    b, _, _ = _bound_root(runtime_db, other)
    runtime_db.execute(update(tables.workspace_lifecycle).where(
        tables.workspace_lifecycle.c.workspace_id == retiring.workspace_id).values(state="retiring"))
    exported, lag = runtime_db.run(_relay)
    ids = {event.run_id for event in exported}
    assert b in ids and a not in ids
    assert lag.unexported == 0, "the skipped rows are not lag either"
    assert all(value is None for value in _unexported(runtime_db, a)) and _unexported(runtime_db, a)


def test_the_relay_skips_an_erased_workspace_by_its_receipts_after_the_payload_purge(runtime_db):
    """The receipt clause: the `runs` row is gone, only the receipt says the run is erased."""
    erased, other = _binding(), _binding()
    a, _, _ = _bound_root(runtime_db, erased)
    b, _, _ = _bound_root(runtime_db, other)
    census = runtime_db.run(lambda engine: _retire(engine, erased))
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert runtime_db.rows("runs", "run_id=:r", {"r": a}) == []
    # Make the lifecycle clause irrelevant: the receipt alone must decide.
    runtime_db.execute(update(tables.workspace_lifecycle).where(
        tables.workspace_lifecycle.c.workspace_id == erased.workspace_id).values(state="active"))
    exported, lag = runtime_db.run(_relay)
    ids = {event.run_id for event in exported}
    assert b in ids and a not in ids and lag.unexported == 0


def test_the_relay_still_serves_every_other_run_in_order(runtime_db):
    active, none_ = _binding(), _binding()
    a, _, _ = _bound_root(runtime_db, active)
    legacy = _planted_run(runtime_db, "legacy_" + uuid4().hex, origin=None)
    exported, _ = runtime_db.run(_relay)
    assert a in {event.run_id for event in exported} or all(
        value is not None for value in _unexported(runtime_db, a)), "an active workspace's events flow"
    keys = [(event.run_id, event.seq) for event in exported]
    assert keys == sorted(keys), "order per run is unchanged"
    assert legacy  # a run with no origin is never fenced (no events planted: nothing to assert but no error)


def test_an_open_run_stream_of_an_erased_run_ends_with_run_erased(runtime_db):
    binding = _binding()
    root, _, _ = _bound_root(runtime_db, binding, finish=False)

    async def scenario(engine):
        stream = EventStream(SqlUnitOfWorkFactory(engine), poll_s=0.05).stream(
            Scope(client_id="c1", tenant_id="t1"), root, 0)
        first = await anext(stream)  # the admission event
        assert first.run_id == root
        return stream

    stream_holder = {}

    async def open_then_retire(engine):
        stream_holder["s"] = await scenario(engine)
    runtime_db.run(open_then_retire)
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id == root).values(
        status="completed", lease_owner=None, active_since=None))
    census = runtime_db.run(lambda engine: _retire(engine, binding))

    async def drain(engine):
        stream = EventStream(SqlUnitOfWorkFactory(engine), poll_s=0.05).stream(
            Scope(client_id="c1", tenant_id="t1"), root, 1)
        with pytest.raises(RunErased):
            async for _ in stream:
                pass
    runtime_db.run(drain)
    assert census.closure.run_ids == (root,)


def test_a_run_start_into_a_retiring_workspace_is_refused(runtime_db):
    binding = _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    runtime_db.run(lambda engine: _retire(engine, binding))
    fresh = "agent:" + binding.workspace_id  # a conversation of the workspace with no history yet

    async def start(engine):
        return await make_runtime(engine, Ports())._start_authenticated(
            OWNER, fresh, "late request", uuid4().hex, _workspace=binding)
    with pytest.raises(GuardViolation):
        runtime_db.run(start)
    assert runtime_db.rows("runs", "session_id=:s", {"s": fresh}) == [] and _lifecycle(
        runtime_db, binding)["state"] == "retiring"


def _erased_session(runtime_db):
    binding = _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    census = runtime_db.run(lambda engine: _retire(engine, binding))
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert runtime_db.rows("runs", "session_id=:s", {"s": session}) == []
    return binding, session


def test_a_start_or_upload_into_an_erased_conversation_is_refused(runtime_db):
    """S6.2 F5: no unfrozen row may appear after the runtime purge: start, fresh start and the upload path all
    go through `check_conversation_owner`, which answers `NotFound` for an erased conversation."""
    binding, session = _erased_session(runtime_db)

    async def plain_start(engine):
        return await make_runtime(engine, Ports()).start(OWNER, session, "again", uuid4().hex)

    async def bound_start(engine):
        return await make_runtime(engine, Ports())._start_authenticated(
            OWNER, session, "again", uuid4().hex, _workspace=binding)

    async def upload_path(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            await check_conversation_owner(uow, OWNER, session)
    for attempt in (plain_start, bound_start, upload_path):
        with pytest.raises(NotFound):
            runtime_db.run(attempt)
    assert runtime_db.rows("runs", "session_id=:s", {"s": session}) == []


def test_a_conversation_another_run_still_holds_keeps_continuing_after_the_erasure(runtime_db):
    """keep_shared: the erased run's receipt is in the conversation, but a run of another workspace is
    still there, so the conversation is alive and the owner may continue it."""
    binding, other = _binding(), _binding()
    root, session, _ = _bound_root(runtime_db, binding)
    survivor = _planted_run(runtime_db, session, origin=other)
    census = runtime_db.run(lambda engine: _retire(engine, binding))
    runtime_db.run(lambda engine: _purge(engine, census.closure))
    assert [row["run_id"] for row in runtime_db.rows("runs", "session_id=:s", {"s": session})] == [survivor]

    async def allowed(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            await check_conversation_owner(uow, OWNER, session)
    runtime_db.run(allowed)


def test_an_unrelated_new_conversation_is_unaffected(runtime_db):
    async def fresh(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
            await check_conversation_owner(uow, OWNER, "session_" + uuid4().hex)
    runtime_db.run(fresh)


def test_a_late_budget_admission_through_the_run_fence_is_refused_once_the_workspace_retires(runtime_db):
    """S7 review F3, through the real `Budget.admit` under `Runtime.fence` (not a planted row): a worker that still
    holds the run's lease when the workspace turns `retiring` can admit nothing more. The fence stages the run's
    origin, so the unit's final guard refuses at COMMIT and no reservation exists afterwards. (The retirement
    census refuses a running run; the state is set directly here to isolate the fence, as a late worker would
    meet it.)"""
    from runtime_harness import CURRENCY, Clock, principal
    from agentogami.contracts import BudgetScopeKey, BudgetScopeKind, Cost, ReservationPurpose
    from agentogami.kernel.budget import Admitted, Budget
    clock = Clock()
    client = runtime_db.new_id("client")
    binding = _binding(client_id=client)
    owner = principal(client_id=client)

    async def start_and_claim(engine):
        from test_run_erasure import _register
        await _register(engine, binding)
        runtime = make_runtime(engine, Ports(), client_id=client, clock=clock)
        await runtime._start_authenticated(owner, "brain:" + binding.workspace_id, "work", uuid4().hex, _workspace=binding)
        [lease] = await runtime.claim("worker-a", 1)
        return lease
    lease = runtime_db.run(start_and_claim)
    root = BudgetScopeKey(kind=BudgetScopeKind.ROOT_RUN, key=lease.run_id, period="run")
    bound = Cost(amount=250_000, currency=CURRENCY)

    async def admit(engine, attempt):
        ports = Ports()
        runtime = make_runtime(engine, ports, client_id=client, clock=clock)
        budget = Budget(emit=ports.emit, fence=runtime.fence, clock=clock)
        async with SqlUnitOfWorkFactory(engine)(lease.scope) as uow:
            return await budget.admit(uow, attempt, [root], bound, ReservationPurpose.MAIN, fence=lease.fence,
                                      segment_id=lease.segment_id)
    first, second = runtime_db.new_id("attempt"), runtime_db.new_id("attempt")
    assert isinstance(runtime_db.run(lambda engine: admit(engine, first)), Admitted), "an active workspace admits"
    runtime_db.execute(update(tables.workspace_lifecycle).where(
        tables.workspace_lifecycle.c.workspace_id == binding.workspace_id).values(state="retiring"))
    with pytest.raises(GuardViolation, match="retiring or erased"):
        runtime_db.run(lambda engine: admit(engine, second))
    assert runtime_db.rows("reservations", "attempt_id=:a", {"a": second}) == [], "the late admission left nothing"
    assert len(runtime_db.rows("reservations", "attempt_id=:a", {"a": first})) == 1
