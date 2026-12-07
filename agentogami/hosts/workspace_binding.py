"""05.10 admission/binding serialization (I7/I10/I11; product-ux section 5).

Reuse the existing session advisory lock and scoped canonical workspace reads.
reference@bc909070 chat_run_manager.py:start_run rechecks both ownership pointers
before winning; WorkspaceStore's OS writer still owns each filesystem CAS.
"""
import asyncio
import json
from contextlib import asynccontextmanager

from sqlalchemy import select, text
from starlette.exceptions import HTTPException

from agentogami.contracts import TERMINAL_RUN_STATUSES
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_reads import associated_workspace_runs
from agentogami.kernel.state import tables
from agentogami.kernel.state.advisory import advisory_key
from agentogami.kernel.state.repositories import in_scope


def require_unretired(products, principal, workspace_id, ref):
    """Only committed scoped restore provenance retires a historical run target.

    Ordinary rebuilds are deliberately absent from this predicate. New starts
    at agent:<workspace> select the current binding, not a historical source.
    """
    from agentogami.hosts.committed_build import build_manifests
    from agentogami.hosts.product import principal_binding
    store = products.owned(principal, workspace_id)
    with store.writer(workspace_id):
        products.owned(principal, workspace_id)
        status = store.status(workspace_id)
        if not any(key.startswith('restore:') for key in status.get('build_keys', {})):
            return  # A never-restored workspace has no restoration retirement.
        for manifest in build_manifests(store, workspace_id):
            restore = manifest.get('restore')
            if not isinstance(restore, dict):
                continue
            previous = restore.get('previous', {})
            if previous.get('principal') != principal_binding(principal) or previous.get('spec_ref') != ref.model_dump(mode='json'):
                continue
            # An unreferenced staged manifest grants no retirement authority.
            from agentogami.hosts.buildspec_destination import _digest
            key = 'restore:' + _digest([principal_binding(principal), workspace_id, restore['request_id']])[7:]
            receipt = status.get('build_keys', {}).get(key)
            if receipt is not None and (receipt.get('spec_ref'), receipt.get('version'), receipt.get('spec_hash')) == (
                    manifest.get('spec_ref'), restore.get('to'), manifest.get('source_hash')):
                raise HTTPException(409, 'This agent was retired by a restore. Start a new run on the current agent.')


@asynccontextmanager
async def binding_guard(units, principal, workspace_id):
    name = 'workspace-binding:' + json.dumps([principal.client_id, principal.tenant_id, workspace_id],
                                            separators=(',', ':'))
    # Same transaction advisory mechanism as TaskControls.lock. The host owns
    # one separate bounded lock pool: waiters and independent workspace holders
    # cannot consume the operational connections their nested units need.
    # Acquisition still waits/cancels normally, with no filesystem lock over await.
    lock_units = getattr(units, '_binding_units', None)
    if lock_units is None:
        raise RuntimeError('workspace binding lock pool is unavailable')
    async with lock_units(scope_of(principal)) as uow:
        await uow.session.execute(text('SELECT pg_advisory_xact_lock(CAST(:key AS bigint))'),
                                  {'key': advisory_key(name)})
        # D263/D272: maintenance publishes its decision in THIS transaction.
        # A separate backend could commit after this lock was lost, allowing
        # recovery to clear reversible preparation before that late COMMIT.
        # Existing binding-only callers deliberately ignore the yielded unit.
        uow._workspace_binding = (principal.client_id, principal.tenant_id, workspace_id,
                                  principal.subject_id, principal.kind.value)
        yield uow


async def finish_thread(call, *args):
    """A cancelled HTTP task cannot release the advisory guard mid-filesystem CAS."""
    pending = asyncio.create_task(asyncio.to_thread(call, *args))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError as cancelled:
        # A second disconnect/cancellation must not cancel the Task that tracks
        # the still-running OS thread, otherwise the DB guard would exit early.
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                continue
        try:
            pending.result()
        finally:
            raise cancelled


async def require_quiescent(units, principal, workspace_id):
    """Caller holds binding_guard; inspect designed roots and their entire family."""
    async with units(scope_of(principal)) as uow:
        roots = await associated_workspace_runs(uow, principal, workspace_id,
                                                source_session=f'agent:{workspace_id}')
        ids = [run.run_id for run, _ in roots]
        if not ids:
            return
        runs, operations = tables.runs, tables.operations
        family = select(runs.c.run_id).where(*in_scope(runs, uow.scope), runs.c.root_run_id.in_(ids))
        active = (await uow.session.execute(select(runs.c.run_id).where(
            runs.c.run_id.in_(family), runs.c.status.not_in([s.value for s in TERMINAL_RUN_STATUSES])
        ).limit(1))).first()
        unresolved = (await uow.session.execute(select(operations.c.op_id).where(
            *in_scope(operations, uow.scope), operations.c.run_id.in_(family),
            operations.c.status.in_(['awaiting_approval', 'admitted', 'unknown'])
        ).limit(1))).first()
        if active or unresolved:
            raise HTTPException(409, 'The current agent has unfinished work. Finish or resolve it before restoring.')
