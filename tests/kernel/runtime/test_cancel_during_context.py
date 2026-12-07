"""N2 (lane-B rerun): a Stop 0-300 ms after a run starts ended it `failed` (VolatileStateFailed), not `cancelled`, in 9 of 120 runs
(`run.cancel_requested`, then `run.failed`, with no attempt event).

The cancel is durable first (`cancel_requested` on the run's row) and reaches the worker's run a moment later (its next renewal or
`_signal`). In that window the client's layer-7 context, read before the first model request, sees the flagged run and refuses
(the brain's `allowed`: "brain document writes require the current Work run"), which the request tail turns into
`VolatileStateFailed`; the run failed instead of ending the way the person asked. A run whose cancel was asked for ends
`cancelled`, as a run that completes after the flag already does, unless a write is unresolved (that stays `needs_reconciliation`).
"""
import pytest
from execute_harness import Rig, Turn
from runtime_harness import RuntimeDb
from sqlalchemy import update

from agentogami.kernel.state import tables
from brain.ext.workspace import WorkspaceError

pytestmark = pytest.mark.postgres


def _stop_lands_while_layer_7_is_read(rig, *, refuse=True):
    """The client's volatile port: the person's Stop commits to the store while the context is being read, and the context,
    as the brain's, refuses a flagged run."""
    async def volatile(identity, messages):
        async with rig.probe.engine.begin() as conn:
            await conn.execute(update(tables.runs).where(tables.runs.c.run_id == identity.run_id)
                .values(cancel_requested=True))
        if refuse:
            raise WorkspaceError('brain document writes require the current Work run')
        return None
    rig.volatile = volatile


def test_a_stop_that_lands_while_layer_7_is_read_ends_the_run_cancelled(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [Turn(text="never asked for")])
    _stop_lands_while_layer_7_is_read(rig)
    outcome = rig.execute()

    run = runtime_db.run_row(outcome.lease.run_id)
    assert run['status'] == 'cancelled' and run['cancel_requested'] is True, run['status']
    assert outcome.error is None, 'the Stop outranked the failure it provoked: nothing to report to the worker'
    kinds = [event['type'] for event in rig.events(outcome.lease.run_id)]
    assert 'run.cancelled' in kinds and 'run.failed' not in kinds
    assert not [kind for kind in kinds if kind.startswith('attempt.')], 'no model request was sent'
    [segment] = runtime_db.segments(outcome.lease.run_id)
    assert segment['end_reason'] == 'cancelled'
    assert rig.result(outcome.lease.run_id).status.value == 'cancelled'


def test_a_context_that_fails_with_no_stop_still_fails_the_run(runtime_db: RuntimeDb) -> None:
    """The conversion is the Stop's, not a way to hide failures."""
    rig = Rig(runtime_db, [Turn(text="never asked for")])

    async def volatile(identity, messages):
        raise WorkspaceError('the workspace is unreadable')
    rig.volatile = volatile
    outcome = rig.execute()

    assert type(outcome.error).__name__ == 'VolatileStateFailed'
    assert runtime_db.run_row(outcome.lease.run_id)['status'] == 'failed'


def test_a_failed_run_with_an_unresolved_write_stays_needs_reconciliation_after_a_stop(runtime_db: RuntimeDb) -> None:
    """A write that may have happened is never hidden by a Stop: precedence stays with reconciliation."""
    from sqlalchemy import text
    rig = Rig(runtime_db, [Turn(text="never asked for")])
    _stop_lands_while_layer_7_is_read(rig)
    original = rig.volatile

    async def volatile(identity, messages):
        async with rig.probe.engine.begin() as conn:     # an operation of this run left unknown by an earlier segment
            run = (await conn.execute(text("SELECT client_id, tenant_id FROM runs WHERE run_id = :r"),
                {'r': identity.run_id})).one()
            await conn.execute(text(
                "INSERT INTO operations (client_id, tenant_id, op_id, run_id, tool_call_id, tool, tool_version, effect, args,"
                " resource_key, preconditions, description, digest, idempotency_key, status, generation, admitted_at)"
                " VALUES (:c, :t, 'op-unknown', :r, 'call-1', 'write_thing', '1', 'write_unsafe', '{}', 'thing:1', '{}', 'd',"
                " 'sha256:d', 'key-1', 'unknown', 1, now())"), {'c': run.client_id, 't': run.tenant_id, 'r': identity.run_id})
        return await original(identity, messages)
    rig.volatile = volatile
    outcome = rig.execute()

    assert runtime_db.run_row(outcome.lease.run_id)['status'] == 'needs_reconciliation'
