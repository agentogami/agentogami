"""04.59a: real task creation binds the staff's exact scope approval."""
from dataclasses import replace
import pytest
from agentogami.contracts import NotFound
from test_tasks import task_rig, task_start, task_rows, task_decide, OBJECTIVE
from test_dispatch_admission import resume

pytestmark = pytest.mark.postgres
IMAGE = 'sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e'


def execution_scope(rig):
    return {"goal": OBJECTIVE, "image_digest": IMAGE, "egress_hosts": ["example.com:443"],
        "credential_refs": [], "package_index": None, "expires_at": rig.deadline.isoformat()}


def scoped_task_rig(db, monkeypatch):
    import test_tasks
    monkeypatch.setattr(test_tasks, 'TOOLS', test_tasks.TOOLS | {'revise_task'})
    rig, authority = task_rig(db, monkeypatch)
    rig.census._turns[0].calls[0].args['execution_scope'] = execution_scope(rig)
    original = authority.current
    authority.staff = False
    async def current(*args):
        found = await original(*args)
        return None if found is None else replace(found, client_staff=authority.staff)
    authority.current = current
    return rig, authority


def test_task_execution_scope_requires_exact_staff_approval(runtime_db, monkeypatch):
    rig, authority = scoped_task_rig(runtime_db, monkeypatch)
    run = task_start(rig)
    assert rig.result(run).status.value == 'waiting_approval'
    assert task_rows(rig) == []
    with pytest.raises(NotFound):
        task_decide(rig, authority, run)
    authority.staff = True
    task_decide(rig, authority, run)
    resume(rig, run)
    [task] = task_rows(rig)
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    [approval] = runtime_db.rows('approvals', 'run_id=:r', {'r': run})
    assert task['execution_scope_operation'] == operation['op_id']
    assert operation['args']['execution_scope'] == execution_scope(rig)
    assert approval['digest'] == operation['digest'] and approval['status'] == 'consumed'
    assert operation['grant_id'] is None


def test_task_scope_revision_is_inactive_until_exact_approval(runtime_db, monkeypatch):
    from agentogami.contracts import AgentSpec
    from test_task_mutations import mutate
    rig, authority = scoped_task_rig(runtime_db, monkeypatch)
    raw = rig.agent.model_dump(mode='json')
    raw['policy']['approvals']['revise_task'] = {'reviewers': {'role': 'supervisor'}}
    rig.agent = AgentSpec.model_validate(raw)
    authority.staff = True
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    expanded = {**execution_scope(rig), 'egress_hosts': ['example.com:443', 'other.test:443']}
    run = mutate(rig, 'revise_task', lambda run: {'task': task['task_id'],
        'expected_revision': task['revision'], 'execution_scope': expanded,
        'reason': 'Approve the second destination', 'source_message': {'run_id': run, 'idx': 0, 'part': 0}})
    assert rig.result(run).status.value == 'waiting_approval'
    assert task_rows(rig)[0]['execution_scope_operation'] == task['execution_scope_operation']
    task_decide(rig, authority, run)
    resume(rig, run)
    [operation] = runtime_db.rows('operations', 'run_id=:r', {'r': run})
    changed = task_rows(rig)[0]
    assert changed['revision'] == task['revision'] + 1
    assert changed['execution_scope_operation'] == operation['op_id']
    assert changed['execution_scope_operation'] != task['execution_scope_operation']


@pytest.mark.parametrize('change', ['clear', 'constraints'])
def test_task_scope_link_is_invalidated_by_goal_related_revision(runtime_db, monkeypatch, change):
    from test_task_mutations import mutate
    rig, authority = scoped_task_rig(runtime_db, monkeypatch)
    authority.staff = True
    created = task_start(rig)
    task_decide(rig, authority, created)
    resume(rig, created)
    [task] = task_rows(rig)
    values = {'clear_execution_scope': True} if change == 'clear' else {'constraints': ['Use Unicode café.']}
    run = mutate(rig, 'revise_task', lambda run: {'task': task['task_id'],
        'expected_revision': task['revision'], **values,
        'reason': 'source corrected', 'source_message': {'run_id': run, 'idx': 0, 'part': 0}})
    assert rig.result(run).status.value == 'completed'
    assert task_rows(rig)[0]['execution_scope_operation'] is None
    # The immutable consumed operation remains evidence, never a reusable grant.
    [source] = runtime_db.rows('operations', 'op_id=:o', {'o': task['execution_scope_operation']})
    assert source['status'] == 'succeeded' and source['approval_id'] is not None
