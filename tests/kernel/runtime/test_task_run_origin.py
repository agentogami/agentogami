"""item 10 (forward only): a task starter run takes the recorded workspace origin of the run that
created its task, as a child run takes its parent's.

Before this, `Runtime._start_task` admitted every task run with NO origin, so a workspace that ran a task could
never be erased completely (S6.3 finding). The columns only are inherited, never an admission payload (the run
gains no workspace authority). The origin is NULL, never a guess, when the source run was never attributed or
belongs to another owner than the task's; rows that already exist stay NULL and are listed as residue.
"""

import httpx
import pytest
from sqlalchemy import select, update
from test_run_erasure import _binding, _register
from test_task_starter import approved_task, starter_for

from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.contracts import Scope

pytestmark = pytest.mark.postgres


def _attribute(db, run_id, binding, *, owner=None):
    """Record the creating run's origin the way admission does (lifecycle row + the two columns)."""
    async def go(engine):
        await _register(engine, binding)
    db.run(go)
    db.execute(update(tables.runs).where(tables.runs.c.run_id == run_id).values(
        workspace_id=binding.workspace_id, workspace_owner_subject_id=owner or binding.subject_id))


def _started(db, monkeypatch, subject="u1", *, attributed=True):
    """The task rig's client is its own; the origin is recorded on the creating run before the task starts."""
    rig, authority, task = approved_task(db, monkeypatch)
    binding = _binding(client_id=rig.client_id, subject_id=subject)
    source = task["source_message"]["run_id"]
    if attributed:
        _attribute(db, source, binding)

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            return await runtime._start_task(await starter.claim(rig.principal(), task["task_id"]))
    run_id = db.run(scenario)
    from agentogami.hosts.task_schema import tasks
    db.execute(update(tasks).where(tasks.c.task_id == task["task_id"]).values(state="done"))  # nothing is running
    return binding, task, source, run_id, db.run_row(run_id)


def test_a_task_run_inherits_the_origin_of_the_run_that_created_its_task(runtime_db, monkeypatch):
    binding, task, source, run_id, run = _started(runtime_db, monkeypatch)
    assert (run["workspace_id"], run["workspace_owner_subject_id"]) == (binding.workspace_id, binding.subject_id)
    assert run["session_id"] == task["task_session_id"] != runtime_db.run_row(source)["session_id"]
    payload = runtime_db.rows("outbox_events", "run_id=:r AND type='run.admitted'", {"r": run_id})[0]["payload"]
    assert "workspace" not in payload, "origin columns only: the run gains no workspace authority"


def test_a_workspace_whose_task_ran_is_erased_with_no_unattributed_run(runtime_db, monkeypatch):
    from agentogami.hosts import task_erasure
    from agentogami.kernel.runtime import run_erasure
    binding, task, source, run_id, _ = _started(runtime_db, monkeypatch)
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id.in_([source, run_id])).values(
        status="completed", lease_owner=None, active_since=None))

    async def census(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await run_erasure.run_census(uow, binding), await task_erasure.tasks_census(uow, binding)
    runs, tasks_found = runtime_db.run(census)
    assert {source, run_id} <= set(runs.closure.run_ids) and runs.residue == () and runs.complete
    assert tasks_found.task_ids == (task["task_id"],) and tasks_found.unattributed_runs == ()
    assert tasks_found.complete


def test_a_task_whose_source_run_has_no_origin_still_gives_residue_never_a_guess(runtime_db, monkeypatch):
    from agentogami.hosts import task_erasure
    binding, task, source, run_id, run = _started(runtime_db, monkeypatch, attributed=False)  # never attributed
    assert (run["workspace_id"], run["workspace_owner_subject_id"]) == (None, None)
    # Another workspace owns the session's other runs: the task run still takes nothing from them.
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id.in_([source, run_id])).values(
        status="completed", lease_owner=None, active_since=None))
    _attribute(runtime_db, source, binding)  # adoption AFTER the start: forward only, the run stays NULL
    assert runtime_db.run_row(run_id)["workspace_id"] is None

    async def census(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await task_erasure.tasks_census(uow, binding)
    found = runtime_db.run(census)
    assert found.task_ids == (task["task_id"],) and found.unattributed_runs == (run_id,) and not found.complete


def test_a_source_run_of_another_owner_than_the_task_gives_no_origin(runtime_db, monkeypatch):
    # An origin recorded for a different human than the task's owner (u1) is not the task's workspace.
    binding, task, source, run_id, run = _started(runtime_db, monkeypatch, subject="u9")
    assert (run["workspace_id"], run["workspace_owner_subject_id"]) == (None, None)


def test_a_task_start_into_a_retiring_workspace_is_refused(runtime_db, monkeypatch):
    """The inherited origin is staged like any attributed admission, so the retirement fence covers task starts."""
    from agentogami.contracts import GuardViolation
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    binding = _binding(client_id=rig.client_id)
    source = task["source_message"]["run_id"]
    _attribute(runtime_db, source, binding)
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id == source).values(
        status="completed", lease_owner=None, active_since=None))

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            claim = await starter.claim(rig.principal(), task["task_id"])
            await _retire_as_owner(engine, binding, rig)
            with pytest.raises(GuardViolation):
                await runtime._start_task(claim)
    runtime_db.run(scenario)
    assert runtime_db.rows("runs", "session_id=:s", {"s": task["task_session_id"]}) == []


async def _retire_as_owner(engine, binding, rig):
    from test_run_erasure import _units
    from uuid import uuid4
    from agentogami.hosts.workspace_binding import binding_guard
    from agentogami.kernel.runtime import run_erasure, workspace_lifecycle as lifecycle
    owner = rig.principal()
    async with binding_guard(_units(engine), owner, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        census = await run_erasure.run_census(decision, binding)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest="a" * 64, custodians=("runtime",), members=census.members))
        await run_erasure.write_run_receipts(permit, census.closure)
    return census.closure


def test_a_new_task_claim_for_a_retiring_workspace_is_refused(runtime_db, monkeypatch):
    """A `pending` claim written after the retirement COMMIT would be refused at admission and then
    wedge the tasks purge (S6.3 review F3). The claim is refused at the single row writer."""
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_start_schema import starts
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    binding = _binding(client_id=rig.client_id)
    source = task["source_message"]["run_id"]
    _attribute(runtime_db, source, binding)
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id == source).values(
        status="completed", lease_owner=None, active_since=None))

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            await _retire_as_owner(engine, binding, rig)
            with pytest.raises(GuardViolation, match="being deleted"):
                await starter.claim(rig.principal(), task["task_id"])
    runtime_db.run(scenario)
    assert runtime_db.execute(select(starts).where(starts.c.task_id == task["task_id"])) == []


def test_the_task_claim_fence_holds_after_the_runtime_purge_deleted_the_source_run(runtime_db, monkeypatch):
    """S7 review F1: lets the runtime purge come first, while the task rows wait for their own purge. The
    source run's row is gone, so the fence must find the workspace through the run's erasure receipt."""
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_start_schema import starts
    from agentogami.kernel.runtime import run_erasure
    rig, authority, task = approved_task(runtime_db, monkeypatch)
    binding = _binding(client_id=rig.client_id)
    source = task["source_message"]["run_id"]
    _attribute(runtime_db, source, binding)
    runtime_db.execute(update(tables.runs).where(tables.runs.c.run_id == source).values(
        status="completed", lease_owner=None, active_since=None))

    async def scenario(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime, starter = await starter_for(rig, authority, engine, client)
            closure = await _retire_as_owner(engine, binding, rig)
            from agentogami.contracts import Scope
            async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
                await run_erasure.purge_run_payloads(uow, closure)
            with pytest.raises(GuardViolation, match="being deleted"):
                await starter.claim(rig.principal(), task["task_id"])
    runtime_db.run(scenario)
    assert runtime_db.rows("runs", "run_id=:r", {"r": source}) == [], "the source run's row is really gone"
    assert runtime_db.execute(select(starts).where(starts.c.task_id == task["task_id"])) == []
