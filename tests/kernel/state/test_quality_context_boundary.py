"""Adversarial context reads: an evaluation marker never grants task provenance.

These are corrupted/seeded reader rows, NOT approved evaluation or start evidence.
Actual publication/start/context delivery is tested in the native host proof.
"""
import pytest
from sqlalchemy import update
from agentogami.hosts.task_context import read_task_brief
from agentogami.hosts.task_start_schema import starts, task_for_run
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory
from test_capability_namespaces import deps_for
from test_task_context_read import _seed_binding
from test_task_schema import running


@pytest.mark.postgres
def test_quality_evaluation_marker_refuses_task_context_even_without_valid_job(state_db):
    owner = running(state_db, client=state_db.new_id('quality-context'))
    async def scenario(engine):
        await _seed_binding(engine, owner, 'private-evaluation-task')
        # Deliberately incomplete/corrupt evaluation binding. No job exists;
        # context must fail closed instead of treating this as ordinary work.
        async with engine.begin() as connection:
            await connection.execute(update(starts).where(starts.c.client_id == owner['client_id'],
                starts.c.tenant_id == owner['tenant_id'], starts.c.run_id == owner['run_id'])
                .values(reason='evaluation'))
        units, deps = SqlUnitOfWorkFactory(engine), deps_for(owner)
        async with units(scope_of(deps.identity.principal)) as uow:
            run = await uow.runs.get(owner['run_id'])
            assert await task_for_run(uow, run) is None, 'evaluation accounting link exposed source task provenance'
        assert await read_task_brief(units, deps) is None, 'evaluation accounting link exposed a source task brief'
    state_db.run(scenario)
