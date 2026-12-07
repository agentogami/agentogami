"""F6 (Issue #112): who may run a workspace's self-test, the rule itself. No database: the two checks are pure."""
import pytest

from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts.quality_authority import is_owner, may_evaluate
from agentogami.kernel.policy.authority import CurrentIdentity

OWNER = ('c1', 't1', 'u1')


def identity(client='c1', tenant='t1', subject='u1', kind=PrincipalKind.USER, scopes=('workspace.evaluate',), staff=False):
    return CurrentIdentity(Principal(client_id=client, tenant_id=tenant, subject_id=subject, kind=kind, scopes=frozenset(scopes)),
                           frozenset(), staff)


@pytest.mark.parametrize('current, owner, evaluates', [
    (identity(), True, True),
    (identity(staff=True), True, True),                                  # staff or not, the same answer
    (identity(scopes=()), True, False),                                  # the owner without the scope
    (identity(scopes=('tasks.write',), staff=True), True, False),        # staff with no evaluate scope is not let in by being staff
    (None, False, False),                                                # no longer known (a removed invite)
    (identity(kind=PrincipalKind.SERVICE), False, False),                # a service principal
    (identity(client='c2'), False, False),
    (identity(tenant='t2'), False, False),                               # another account
    (identity(subject='u2'), False, False),                              # another person of the same account
], ids=['owner', 'staff-owner', 'owner-no-scope', 'staff-no-scope', 'none', 'service', 'other-client', 'other-tenant', 'other-subject'])
def test_only_the_workspaces_current_human_owner_may_evaluate(current, owner, evaluates):
    assert is_owner(current, *OWNER) is owner
    assert may_evaluate(current, *OWNER) is evaluates


# Issue #112 follow-up: the host-made task rule only ever ADDS a way in (full suite on cda6a49c: a tasks.write holder lost it).
_APPROVAL = 'ap-1'


def _task(*, made_by_host=True, scopes=('tasks.write',)):
    from agentogami.hosts.self_test_task import self_test_task_id
    task_id = self_test_task_id('c1', 't1', _APPROVAL) if made_by_host else 'task_someone_elses'
    principal = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset(scopes))
    return {'task_id': task_id, 'client_id': 'c1', 'tenant_id': 't1', 'principal': principal.model_dump(mode='json'),
            'source_message': {'run_id': 'r1', 'origin': 'self-test', 'approval_id': _APPROVAL}}


class _Authority:
    def __init__(self, *scopes):
        self.identity = identity(scopes=scopes)

    async def current(self, client_id, tenant_id, subject_id):
        return self.identity


@pytest.mark.parametrize('made_by_host, scopes, allowed', [
    (True, ('tasks.write',), True),                # a staff member or token who held tasks.write keeps it (the regression)
    (True, ('workspace.evaluate',), True),         # a customer's own self-test task
    (True, ('tools.read',), False),                # neither
    (False, ('workspace.evaluate',), False),       # a task the model made needs tasks.write, whatever the scope
    (False, ('tasks.write',), True),
], ids=['host-tasks-write', 'host-evaluate', 'host-neither', 'model-evaluate-only', 'model-tasks-write'])
def test_a_task_creator_needs_tasks_write_or_on_a_host_made_task_the_evaluate_scope(made_by_host, scopes, allowed):
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_controls import TaskControlRefused, TaskControls, task_authority_scopes
    from agentogami.hosts.task_starter import TaskStarter
    from agentogami.testing.db import run_async
    task = _task(made_by_host=made_by_host, scopes=scopes)
    principal = Principal.model_validate(task['principal'])
    controls = TaskControls(authority=_Authority(*scopes), config=None, clock=lambda: None)
    starter = TaskStarter.__new__(TaskStarter)
    starter.authority = controls.authority

    async def scenario():
        await controls.current_actor(principal, need=task_authority_scopes(task))
        await starter._creator(task)

    if allowed:
        run_async(scenario())
    else:
        with pytest.raises((TaskControlRefused, GuardViolation)):
            run_async(scenario())


def test_the_token_and_the_deployment_must_agree_on_the_scope_that_opens_a_host_made_task():
    """The scope must be in both the run's token and the current record, the same one: a mixed pair (token has one, record the other) is no."""
    from agentogami.hosts.task_controls import TaskControlRefused, TaskControls, task_authority_scopes
    from agentogami.testing.db import run_async
    task = _task(scopes=('tasks.write',))
    controls = TaskControls(authority=_Authority('workspace.evaluate'), config=None, clock=lambda: None)
    with pytest.raises(TaskControlRefused):
        run_async(controls.current_actor(Principal.model_validate(task['principal']), need=task_authority_scopes(task)))
