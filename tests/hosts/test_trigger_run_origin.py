"""item 10 (forward only): a scheduled run takes the recorded workspace origin of the run that
created its schedule (or, for a scheduled task, of the run that created the task), as a child run takes its
parent's. Columns only, never an admission payload; NULL, never a guess, when that run was never attributed.
Rows that already exist stay NULL and are listed as residue."""
import pytest
from sqlalchemy import select, update

from agentogami.contracts import Scope
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from tests.hosts.test_trigger_scheduler import _create, _harness, _scheduler, _task_harness, _task_schedule


async def _attribute(kernel, harness, creating_op_id, *, subject=None):
    """Record the origin on the run that issued the creating operation (admission does this for workspace runs)."""
    principal = harness.principal
    binding = WorkspaceAttribution(workspace_id="ws_" + creating_op_id[-12:].replace("_", "0"),
        client_id=principal.client_id, tenant_id=principal.tenant_id, subject_id=subject or principal.subject_id, kind="user")
    async with SqlUnitOfWorkFactory(kernel.host.engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
        await lifecycle.register_workspace(uow, binding)
    async with kernel.host.engine.begin() as conn:
        run_id = (await conn.execute(select(tables.operations.c.run_id).where(
            tables.operations.c.op_id == creating_op_id))).scalar_one()
        await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
            workspace_id=binding.workspace_id, workspace_owner_subject_id=binding.subject_id))
    return binding


async def _origin(kernel, run_id):
    async with kernel.host.engine.connect() as conn:
        row = (await conn.execute(select(tables.runs.c.workspace_id, tables.runs.c.workspace_owner_subject_id).where(
            tables.runs.c.run_id == run_id))).one()
        admitted = (await conn.execute(select(tables.outbox_events.c.payload).where(
            tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "run.admitted"))).scalar_one()
    return tuple(row), admitted


@pytest.mark.postgres
@pytest.mark.parametrize("attributed", [True, False])
def test_a_scheduled_run_inherits_the_origin_of_the_run_that_created_the_schedule(pg_schema, attributed):
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        binding = await _attribute(kernel, harness, schedule["creation_key"]) if attributed else None
        scheduler = await _scheduler(kernel)
        run_id = await kernel.runtime._start_trigger(await scheduler.claim(schedule))
        origin, admitted = await _origin(kernel, run_id)
        assert "workspace" not in admitted, "origin columns only: the run gains no workspace authority"
        assert origin == ((binding.workspace_id, binding.subject_id) if attributed else (None, None))

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_scheduled_task_run_inherits_the_origin_of_the_run_that_created_the_task(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, schedule = await _task_schedule(harness, kernel)
        async with kernel.host.engine.connect() as conn:
            creating_op = task["creation_key"]
        binding = await _attribute(kernel, harness, creating_op)
        scheduler = await _scheduler(kernel)
        [run_id] = await scheduler.tick()
        origin, admitted = await _origin(kernel, run_id)
        assert origin == (binding.workspace_id, binding.subject_id) and "workspace" not in admitted

    harness._drive(scenario)


@pytest.mark.postgres
def test_the_schedule_creation_key_is_the_id_of_the_operation_that_created_it(pg_schema):
    """F9: attribution relies on `creation_key == op_id` (`admission.py` defaults the idempotency key to the
    prepared op id; no trg tool declares a domain key). A change to that fails here, loudly, instead of leaving
    new schedules silently unattributable."""
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        async with kernel.host.engine.connect() as conn:
            op = (await conn.execute(select(tables.operations).where(
                tables.operations.c.op_id == schedule["creation_key"]))).mappings().one()
        assert op["tool"] == "create_schedule" and op["idempotency_key"] == schedule["creation_key"]
        scheduler = await _scheduler(kernel)
        from agentogami.kernel.policy import scope_of
        claim = await scheduler.claim(schedule)
        async with SqlUnitOfWorkFactory(kernel.host.engine)(scope_of(harness.principal)) as uow:
            source = await scheduler.origin_source(uow, claim)
        assert source == (op["run_id"], schedule["creator"]["subject_id"])

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_scheduled_run_gets_no_origin_when_the_recorded_origin_is_another_owners(pg_schema):
    """F7: the creating run's recorded origin belongs to a different human than the schedule's creator."""
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        await _attribute(kernel, harness, schedule["creation_key"], subject="someone-else")
        scheduler = await _scheduler(kernel)
        run_id = await kernel.runtime._start_trigger(await scheduler.claim(schedule))
        origin, _ = await _origin(kernel, run_id)
        assert origin == (None, None), "never a guess"

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_scheduled_start_into_a_retiring_workspace_is_refused(pg_schema):
    """F7: the inherited origin is staged like any attributed admission, so the retirement fence covers it."""
    from uuid import uuid4

    from agentogami.contracts import GuardViolation
    from agentogami.hosts.workspace_binding import binding_guard
    from agentogami.kernel.runtime import run_erasure
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        binding = await _attribute(kernel, harness, schedule["creation_key"])
        scheduler = await _scheduler(kernel)
        claim = await scheduler.claim(schedule)
        units = SqlUnitOfWorkFactory(kernel.host.engine)
        units._binding_units = SqlUnitOfWorkFactory(kernel.host.engine)
        async with binding_guard(units, harness.principal, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            census = await run_erasure.run_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime",), members=census.members))
            await run_erasure.write_run_receipts(permit, census.closure)
        with pytest.raises(GuardViolation):
            await kernel.runtime._start_trigger(claim)
        async with kernel.host.engine.connect() as conn:
            started = (await conn.execute(select(tables.runs).where(tables.runs.c.session_id == claim.session_id))).all()
        assert started == []

    harness._drive(scenario)


@pytest.mark.postgres
def test_a_retiring_workspace_claims_and_fires_no_occurrence(pg_schema):
    """The scheduler writes no `pending` occurrence for a schedule of a retiring workspace, neither by
    `claim` nor by `tick`, so no late claim can wedge the triggers purge (S6.3 review F3)."""
    from uuid import uuid4

    from agentogami.hosts.workspace_binding import binding_guard
    from agentogami.kernel.runtime import run_erasure
    from agentogami.testing import schedules as schedule_tools
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        binding = await _attribute(kernel, harness, schedule["creation_key"])
        scheduler = await _scheduler(kernel)
        units = SqlUnitOfWorkFactory(kernel.host.engine)
        units._binding_units = SqlUnitOfWorkFactory(kernel.host.engine)
        async with binding_guard(units, harness.principal, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            census = await run_erasure.run_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime",), members=census.members))
            await run_erasure.write_run_receipts(permit, census.closure)
        assert await scheduler.claim(schedule) is None
        assert await scheduler.tick() == ()
        assert (await schedule_tools.rows(kernel, harness))["occurrences"] == []

    harness._drive(scenario)


@pytest.mark.postgres
def test_the_trigger_claim_fence_holds_after_the_runtime_purge_deleted_the_creating_run(pg_schema):
    """S7 review F1 (the reviewer's probe): retire, receipts, runtime purge, then the claim must STILL be
    refused, or a `pending` occurrence would wedge the triggers purge for an erased workspace."""
    from uuid import uuid4

    from agentogami.hosts.workspace_binding import binding_guard
    from agentogami.kernel.runtime import run_erasure
    from agentogami.testing import schedules as schedule_tools
    harness = _harness(pg_schema)

    async def scenario(kernel):
        schedule = await _create(harness, kernel)
        binding = await _attribute(kernel, harness, schedule["creation_key"])
        scheduler = await _scheduler(kernel)
        units = SqlUnitOfWorkFactory(kernel.host.engine)
        units._binding_units = SqlUnitOfWorkFactory(kernel.host.engine)
        async with binding_guard(units, harness.principal, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            census = await run_erasure.run_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest="a" * 64, custodians=("runtime",), members=census.members))
            await run_erasure.write_run_receipts(permit, census.closure)
        async with SqlUnitOfWorkFactory(kernel.host.engine)(Scope(
                client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            await run_erasure.purge_run_payloads(uow, census.closure)
        async with kernel.host.engine.connect() as conn:
            gone = (await conn.execute(select(tables.runs).where(
                tables.runs.c.run_id.in_(census.closure.run_ids)))).all()
        assert gone == [], "the creating run's row is really gone"
        assert await scheduler.claim(schedule) is None
        assert await scheduler.tick() == ()
        assert (await schedule_tools.rows(kernel, harness))["occurrences"] == []

    harness._drive(scenario)
