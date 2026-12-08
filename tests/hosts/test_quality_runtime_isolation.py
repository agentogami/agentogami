"""An incomplete evaluation marker must never fall back to a production host.

This corruption probe starts a genuine ordinary task, then damages its durable
classification. It is refusal evidence only, never a forged approved case.
"""
import pytest
from sqlalchemy import select, update
from agentogami.contracts import GuardViolation
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.task_start_schema import starts
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.tasks import CREATE, OBJECTIVE, fixture_client


@pytest.mark.postgres
@pytest.mark.parametrize('entry', ['execute', 'scanner', 'reconciliation'])
def test_quality_marked_run_cannot_execute_on_ordinary_production_host(pg_schema, entry):
    harness = ReferenceKernel(pg_schema, client=fixture_client())
    harness.principal = harness.principal.model_copy(update={'scopes': frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        created = await kernel.runtime._start_authenticated(harness.principal, 'source-task', OBJECTIVE, 'source-task')
        harness._scripts[created] = (('create_task', {**CREATE, 'limits': {'spend':100000,'max_runs':1}}),)
        [lease] = await kernel.runtime.claim('source-task', 1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as conn:
            task = (await conn.execute(select(tasks).where(tasks.c.client_id == harness.client_id))).mappings().one()
        starter = kernel.runtime.default._task_starts
        claim = await starter.claim(harness.principal, task['task_id'])
        run_id = await kernel.runtime._start_task(claim)
        harness._scripts[run_id] = ()
        [lease] = await kernel.runtime.claim('ordinary-worker', 1)
        assert lease.run_id == run_id
        if entry == 'reconciliation':
            await kernel.runtime.release(lease)
            assert (await kernel.runtime.recover(run_id)).value == 'interrupted'
        # A supplied real lease cannot waive durable classification, even when
        # the associated evaluation journal is missing/unreadable.
        async with kernel.host.engine.begin() as conn:
            await conn.execute(update(starts).where(starts.c.client_id == harness.client_id,
                starts.c.tenant_id == harness.principal.tenant_id, starts.c.run_id == run_id)
                .values(reason='evaluation'))
        if entry == 'execute':
            with pytest.raises(GuardViolation, match='evaluation'):
                await kernel.runtime.execute(lease)
        elif entry == 'reconciliation':
            with pytest.raises(GuardViolation, match='evaluation'):
                await kernel.recovery.reconcile_admitted(run_id)
        else:
            from agentogami.hosts.scanner import Scanner
            await kernel.runtime.release(lease)
            result = await Scanner(kernel.runtime, reconcile=kernel.recovery.reconcile_admitted).scan_once()
            assert not result.recovered and not result.limited, 'ordinary scanner changed an evaluation run'
    harness._drive(scenario)
