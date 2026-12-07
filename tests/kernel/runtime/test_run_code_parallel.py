"""Lane B (full-stack run, test 6.2): four `run_code` calls in ONE model turn on the same task left an `unknown` execute
operation ("outcome uncertain (error=GuardViolation)") and a run in `needs_reconciliation`.

Cause: the task's scanner starts the task's initial run (open -> active, `revision` + 1) while the first call is executing. The
execution check compared the task's current facts, `task_revision` among them, with the preconditions recorded at preparation
('execution task scope changed after preparation'), at admission and again when the finished container's output was persisted
(`SandboxOutputs._proof`). At the second place the code had already run, so the refusal could only be an uncertain outcome.
A task's revision moves for reasons that carry no execution authority (its state, its constraints), so it is no precondition
of an execution; the scope, the image, the egress hosts and the approving staff still are.
"""
import pytest

from test_run_code import code_rig
from test_task_mutations import mutate_many


async def _move_the_task(rig, units, *, state):
    """One committed update of the task row from inside the running loop, as a scanner pass makes one."""
    from sqlalchemy import update
    from agentogami.contracts import Scope
    from agentogami.hosts.task_schema import tasks
    async with units(Scope.system(rig.client_id)) as uow:
        await uow.session.execute(update(tasks).where(tasks.c.client_id == rig.client_id).values(
            state=state, revision=tasks.c.revision + 1))


def _bump_task_revision_once(monkeypatch, rig):
    """What the scanner's TaskStarter does to a task with no run yet: open -> active, revision + 1, while a call executes."""
    from agentogami.hosts.task_sandbox import _TaskSandboxRoute
    invoke = _TaskSandboxRoute.run
    bumped = []

    async def run_and_start_the_task(self, *args):
        if not bumped:
            bumped.append(True)
            await _move_the_task(rig, self.units, state='active')
        return await invoke(self, *args)
    monkeypatch.setattr(_TaskSandboxRoute, 'run', run_and_start_the_task)
    return bumped


@pytest.mark.postgres
@pytest.mark.docker
def test_four_parallel_run_code_calls_all_run_when_the_task_starts_meanwhile(runtime_db, monkeypatch, tmp_path):
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    bumped = _bump_task_revision_once(monkeypatch, rig)
    codes = [f"print('call {i} done')" for i in range(4)]
    run = mutate_many(rig, [('run_code', {'task': task['task_id'], 'code': code}) for code in codes])

    assert bumped, 'the task moved while the calls were in flight'
    operations = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    assert sorted(row['status'] for row in operations) == ['succeeded'] * 4, (
        [(row['tool_call_id'], row['status']) for row in operations], rig.code_errors)
    result = rig.result(run)
    assert result.status.value == 'completed' and not result.unresolved_operations, result


@pytest.mark.postgres
@pytest.mark.docker
def test_a_task_that_is_stopped_while_a_call_waits_still_refuses_without_effect(runtime_db, monkeypatch, tmp_path):
    """The relaxed recheck keeps the authority checks: a task that left the states an execution may run in is refused at
    admission, before any container starts (a no-effect refusal)."""
    rig, _, task = code_rig(runtime_db, monkeypatch, tmp_path)
    from sqlalchemy import update
    from agentogami.hosts.task_schema import tasks
    runtime_db.execute(update(tasks).values(state='stopped', revision=tasks.c.revision + 1))
    run = mutate_many(rig, [('run_code', {'task': task['task_id'], 'code': "print('never')"})])
    assert runtime_db.rows('operations', 'run_id=:r', {'r': run}) == []
    assert rig.result(run).status.value == 'completed'
