"""A person lists their own background tasks and pauses, resumes or stops them over HTTP, on the real host and Postgres.

`GET /api/tasks` lists the signed-in person's tasks that hold live work or are paused ('s rule); `PUT
/api/tasks/{task_id}/state` takes `{state, expected_revision}` and nothing else, and goes through `TaskStarter.control`: the task
compare-and-set is the durable stop intent and the runs are cancelled after the commit. A task that is missing and one that is
not the caller's answer the same 404; a stale revision is 409; a refused resume or a policy refusal is a plain sentence and
changes nothing. The state machine itself is `capabilities/tasks/mutations.py:state_conditions`; the allowance and cap are
`hosts/task_controls.py`.
"""
import asyncio
import hashlib
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import insert, select, update

from agentogami.contracts import AgentSpec, GuardViolation, PolicyApprovalSpec, PolicyControlSpec, Principal, PrincipalKind, StateUnavailable
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.self_test_task import OBJECTIVE as SELF_TEST_OBJECTIVE, self_test_task_id
from agentogami.hosts.task_schema import tasks as task_table
from agentogami.hosts.task_controls import TaskControls
from agentogami.hosts.task_start_schema import starts
from agentogami.kernel.policy import revisions
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from tests.hosts.test_trigger_scheduler import _task_harness as _task_harness_with_schedules

pytestmark = pytest.mark.postgres

LIMITS = {'spend': 1_000_000, 'max_runs': 2}
SCOPES = frozenset({'tasks.read', 'tasks.write'})


def _task_harness(pg_schema, *, approvals=()):
    """The scheduler tests' task harness; a task of more than one run needs its card approved, so `create_task` has a reviewer
    (as `test_protected_task_stop.py`), and `approvals` adds any other tool that needs one."""
    harness = _task_harness_with_schedules(pg_schema)
    raw = harness._client.spec.model_dump(mode='json')
    for tool in ('create_task', *approvals):
        raw['policy']['approvals'][tool] = PolicyApprovalSpec(reviewers={'role': 'supervisor'}).model_dump(mode='json')
    harness._client = replace(harness._client, spec=AgentSpec.model_validate(raw))
    return harness


def _token(name):
    return f'task-control-token-{name}'


def _person(harness, subject, *, tenant='t1', scopes=SCOPES):
    return Principal(client_id=harness.client_id, tenant_id=tenant, subject_id=subject, kind=PrincipalKind.USER, scopes=scopes)


def _api(kernel, harness, *extra):
    """The app on `kernel` with the harness's own person (token `owner`) and `extra` people, each `(name, principal)`.

    The kernel's authority knows only the deployment's own identities, so each extra person (one with a key of its own) is made a
    current identity of it, as a token table would: the routes check current authority, on the read as on the write."""
    people = [('owner', harness.principal), *extra]
    auth = Authenticator([(hashlib.sha256(_token(name).encode()).digest(), principal) for name, principal in people])
    authority = kernel.runtime._task_starts.authority
    original = authority.current
    own = (harness.principal.client_id, harness.principal.tenant_id, harness.principal.subject_id)
    known = {(p.client_id, p.tenant_id, p.subject_id): p for _, p in extra if (p.client_id, p.tenant_id, p.subject_id) != own}

    async def current(client, tenant, subject):
        found = known.get((client, tenant, subject))
        return CurrentIdentity(found, frozenset()) if found is not None else await original(client, tenant, subject)
    authority.current = current
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(kernel, auth)), base_url='http://test')


def _as(name):
    return {'Authorization': 'Bearer ' + _token(name)}


async def _new_task(harness, kernel, key, *, limits=LIMITS):
    """One task made by the real `create_task` tool; returns its row."""
    before = {row['task_id'] for row in (await tasks.rows(kernel, harness))['tasks']}
    run = await tasks.admit(harness, kernel, (('create_task', {**tasks.CREATE, 'limits': limits}),),
                            session=f'create-{key}', key=f'create-{key}')
    await tasks.execute(harness, kernel, run)
    [row] = [row for row in (await tasks.rows(kernel, harness))['tasks'] if row['task_id'] not in before]
    return row


async def _row(kernel, harness, task_id):
    return next(row for row in (await tasks.rows(kernel, harness))['tasks'] if row['task_id'] == task_id)


async def _start(kernel, harness, task):
    """Claim the task and admit its run, as the scanner does; returns the run id."""
    claim = await kernel.runtime._task_starts.claim(harness.principal, task['task_id'])
    return await kernel.runtime._start_task(claim)


async def _run(kernel, run_id):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()


async def _run_ids(kernel, harness):
    async with kernel.host.engine.connect() as conn:
        return sorted((await conn.execute(select(tables.runs.c.run_id).where(
            tables.runs.c.client_id == harness.client_id))).scalars())


async def _claims(kernel, harness, task_id):
    async with kernel.host.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(starts).where(
            starts.c.client_id == harness.client_id, starts.c.task_id == task_id).order_by(starts.c.seq))).mappings()]


async def _put(client, who, row, state, **body):
    return await client.put(f"/api/tasks/{row['task_id']}/state", headers=_as(who),
                            json={'state': state, 'expected_revision': row['revision'], **body})


async def _seed(kernel, harness, base, **changes):
    """A task row copied from `base`, with its own id, owner and keys; for people and tenants the fixture has no token for."""
    values = {**base, **changes}
    values['creation_key'] = 'seed-' + values['task_id']
    values['task_session_id'] = 'session-' + values['task_id']
    async with kernel.host.engine.begin() as conn:
        await conn.execute(insert(task_table).values(**values))
    return values


@pytest.mark.parametrize('call', ['list', 'state'])
def test_unauthenticated_calls_are_401(pg_schema, call):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        async with _api(kernel, harness) as client:
            if call == 'list':
                answer = await client.get('/api/tasks')
            else:
                answer = await client.put('/api/tasks/none/state', json={'state': 'paused', 'expected_revision': 0})
            assert answer.status_code == 401

    harness._drive(scenario)


def test_a_person_pauses_their_own_task_and_its_run_is_cancelled(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'pause')
        run_id = await _start(kernel, harness, task)
        task = await _row(kernel, harness, task['task_id'])
        assert (await _run(kernel, run_id))['status'] == 'admitted'
        async with _api(kernel, harness) as client:
            answer = await _put(client, 'owner', task, 'paused')
            assert answer.status_code == 200, answer.text
            body = answer.json()
            assert (body['task_id'], body['state'], body['revision']) == (task['task_id'], 'paused', task['revision'] + 1)
        paused = await _row(kernel, harness, task['task_id'])
        assert (paused['state'], paused['revision']) == ('paused', task['revision'] + 1)
        assert (await _run(kernel, run_id))['status'] == 'cancelled', 'the run is cancelled after the commit'

    harness._drive(scenario)


def test_stop_cancels_the_run_and_the_task_never_runs_again_on_a_scan(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'stop')
        run_id = await _start(kernel, harness, task)
        task = await _row(kernel, harness, task['task_id'])
        async with _api(kernel, harness) as client:
            answer = await _put(client, 'owner', task, 'stopped')
            assert answer.status_code == 200, answer.text
            assert answer.json()['state'] == 'stopped'
        stopped = await _row(kernel, harness, task['task_id'])
        assert stopped['state'] == 'stopped' and stopped['waiting_reason'] == 'cancelled'
        assert (await _run(kernel, run_id))['status'] == 'cancelled'
        claims, runs = await _claims(kernel, harness, task['task_id']), await _run_ids(kernel, harness)
        for _ in range(2):
            await kernel.runtime._task_starts.scan()
        assert await _claims(kernel, harness, task['task_id']) == claims, 'a scan writes no new claim for a stopped task'
        assert await _run_ids(kernel, harness) == runs
        assert (await _row(kernel, harness, task['task_id']))['state'] == 'stopped'

    harness._drive(scenario)


def test_a_stopped_task_cannot_be_resumed(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'final')
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'stopped')).status_code == 200
            stopped = await _row(kernel, harness, task['task_id'])
            answer = await _put(client, 'owner', stopped, 'active')
            assert answer.status_code == 409, answer.text
            assert 'stopped' in answer.json()['detail'] and 'set_task_state' not in answer.json()['detail']
            assert answer.json()['reason'] == 'final'
        assert await _row(kernel, harness, task['task_id']) == stopped

    harness._drive(scenario)


def test_resume_of_a_paused_task_within_its_allowance_works(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'resume')
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            paused = await _row(kernel, harness, task['task_id'])
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 200, answer.text
            assert answer.json()['state'] == 'active'
        resumed = await _row(kernel, harness, task['task_id'])
        assert (resumed['state'], resumed['waiting_reason'], resumed['revision']) == ('active', None, paused['revision'] + 1)
        # A task that never ran is taken up by the scanner once it is active again; one paused mid-run is continued by the Resume itself
        # (test_resume_after_a_pause_that_cancelled_a_live_run_starts_one_new_run_and_lists_the_task_again).
        assert await _claims(kernel, harness, task['task_id']) == []
        await kernel.runtime._task_starts.scan()
        [claim] = await _claims(kernel, harness, task['task_id'])
        assert claim['status'] == 'admitted' and (await _run(kernel, claim['run_id']))['status'] == 'admitted'

    harness._drive(scenario)


def test_resume_after_the_allowance_ended_is_refused_and_nothing_changes(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'spent', limits={'spend': 1_000_000, 'max_runs': 1})
        await _start(kernel, harness, task)   # the one run the task may have
        task = await _row(kernel, harness, task['task_id'])
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            paused = await _row(kernel, harness, task['task_id'])
            claims = await _claims(kernel, harness, task['task_id'])
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 409, answer.text
            detail = answer.json()['detail']
            assert 'allowance' in detail and 'Traceback' not in detail and 'GuardViolation' not in detail
            assert answer.json()['reason'] == 'allowance_ended'
        assert await _row(kernel, harness, task['task_id']) == paused
        assert await _claims(kernel, harness, task['task_id']) == claims

    harness._drive(scenario)


def test_resume_when_the_person_is_at_their_cap_is_refused_in_plain_words(pg_schema):
    harness = _task_harness(pg_schema)   # max_active_tasks_per_principal is 2

    async def scenario(kernel):
        first, second, third = [await _new_task(harness, kernel, f'cap-{name}') for name in 'abc']
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', first, 'paused')).status_code == 200
            for other in (second, third):   # two tasks that hold the person's two places by being active
                assert (await _put(client, 'owner', other, 'active')).status_code == 200
            paused = await _row(kernel, harness, first['task_id'])
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 409, answer.text
            assert 'background tasks' in answer.json()['detail'] and 'capacity' not in answer.json()['detail']
            assert 'Stop' not in answer.json()['detail'], 'a stopped task may still hold its place: the sentence does not promise a Stop frees one'
            assert answer.json()['reason'] == 'person_cap_full'
        assert await _row(kernel, harness, first['task_id']) == paused

    harness._drive(scenario)


def test_another_persons_task_and_another_tenants_get_the_same_404_as_a_missing_one_and_stay_unchanged(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'mine')
        neighbour, stranger = _person(harness, 'neighbour'), _person(harness, 'stranger', tenant='other-tenant')
        async with _api(kernel, harness, ('neighbour', neighbour), ('stranger', stranger)) as client:
            missing = await client.put('/api/tasks/no-such-task/state', headers=_as('owner'),
                                       json={'state': 'stopped', 'expected_revision': 0})
            assert missing.status_code == 404
            for who in ('neighbour', 'stranger'):
                for state in ('paused', 'stopped', 'active'):
                    answer = await _put(client, who, task, state)
                    assert answer.status_code == 404 and answer.content == missing.content, (who, state, answer.text)
        assert await _row(kernel, harness, task['task_id']) == task
        async with _api(kernel, harness) as client:   # the 404 was ownership: the owner's own call is served
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200

    harness._drive(scenario)


def test_a_stale_revision_is_409_and_changes_nothing(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'stale')
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            moved = await _row(kernel, harness, task['task_id'])
            claims = await _claims(kernel, harness, task['task_id'])
            answer = await _put(client, 'owner', task, 'stopped')   # still the old revision
            assert answer.status_code == 409, answer.text
            assert 'changed' in answer.json()['detail'] and 'read_task' not in answer.json()['detail']
            assert answer.json()['reason'] == 'stale'
        assert await _row(kernel, harness, task['task_id']) == moved
        assert await _claims(kernel, harness, task['task_id']) == claims

    harness._drive(scenario)


@pytest.mark.parametrize('extra', [{'reason': 'because'}, {'waiting_reason': 'input'}, {'task': 'other'}, {'anything': 1}])
def test_a_reason_or_any_extra_field_in_the_body_is_refused_and_changes_nothing(pg_schema, extra):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'extra')
        async with _api(kernel, harness) as client:
            answer = await _put(client, 'owner', task, 'paused', **extra)
            assert answer.status_code == 422, answer.text
            revision = task['revision']
            for bad in ({'state': 'done', 'expected_revision': revision}, {'state': 'verifying', 'expected_revision': revision},
                        {'state': 'waiting', 'expected_revision': revision}, {'state': 'open', 'expected_revision': revision},
                        {'state': 'PAUSED', 'expected_revision': revision}, {'state': 'paused', 'expected_revision': -1},
                        {'state': 'paused', 'expected_revision': '0'}, {'state': 'paused', 'expected_revision': True},
                        {'state': 'paused'}, {'expected_revision': revision}, {}):
                answer = await client.put(f"/api/tasks/{task['task_id']}/state", headers=_as('owner'), json=bad)
                assert answer.status_code == 422, (bad, answer.text)
        assert await _row(kernel, harness, task['task_id']) == task

    harness._drive(scenario)


@pytest.mark.parametrize('how', ['approval', 'tool_control', 'assistant_paused'])
def test_a_policy_that_needs_approval_or_pauses_task_control_refuses_the_route(pg_schema, how):
    harness = _task_harness(pg_schema, approvals=('set_task_state',) if how == 'approval' else ())

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'policy')
        if how != 'approval':
            actor = harness.principal.model_copy(update={'subject_id': 'operator', 'scopes': frozenset({'operator'})})
            publication = revisions.PolicyPublication(kernel.host.units, Authenticator((), identities=[
                CurrentIdentity(actor, frozenset())]), client_id=harness.client_id, clock=harness.clock)
            control = {'mode': 'emergency_stop', **({'tool': 'set_task_state'} if how == 'tool_control' else {})}
            await publication.publish_revision((PolicyControlSpec(**control),), actor)
        async with _api(kernel, harness) as client:
            for state in ('paused', 'stopped'):
                answer = await _put(client, 'owner', task, state)
                assert answer.status_code == 403, (how, answer.text)
                assert 'policy' in answer.json()['detail'].lower()
                assert answer.json()['reason'] == ('policy_approval' if how == 'approval' else 'policy_paused')
        assert await _row(kernel, harness, task['task_id']) == task

    harness._drive(scenario)


def test_the_list_shows_only_the_callers_own_tasks_that_hold_live_work_or_are_paused(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        mine = await _new_task(harness, kernel, 'list-mine')          # open, never started
        running = await _new_task(harness, kernel, 'list-run')
        ended = await _new_task(harness, kernel, 'list-ended')         # started, then its run ended: holds no place
        paused = await _new_task(harness, kernel, 'list-paused')
        stopped = await _new_task(harness, kernel, 'list-stopped')
        await _start(kernel, harness, running)
        await kernel.runtime.cancel(await _start(kernel, harness, ended), harness.principal)
        async with _api(kernel, harness, ('neighbour', _person(harness, 'neighbour')),
                        ('stranger', _person(harness, 'stranger', tenant='other-tenant'))) as client:
            assert (await _put(client, 'owner', paused, 'paused')).status_code == 200
            assert (await _put(client, 'owner', stopped, 'stopped')).status_code == 200
            # Someone else's tasks, made in the same tenant and in another, and a finished task of the caller's own.
            base = await _row(kernel, harness, mine['task_id'])
            theirs = await _seed(kernel, harness, base, task_id='task-of-neighbour', owner_subject_id='neighbour',
                                 principal=_person(harness, 'neighbour').model_dump(mode='json'), members=[])
            elsewhere = await _seed(kernel, harness, base, task_id='task-of-stranger', tenant_id='other-tenant',
                                    owner_subject_id='stranger', members=[],
                                    principal=_person(harness, 'stranger', tenant='other-tenant').model_dump(mode='json'))
            finished = await _seed(kernel, harness, base, task_id='task-finished', state='done')
            listed = await client.get('/api/tasks', headers=_as('owner'))
            assert listed.status_code == 200, listed.text
            assert listed.json()['can_control'] is True
            by_id = {row['task_id']: row for row in listed.json()['tasks']}
            assert set(by_id) == {mine['task_id'], running['task_id'], paused['task_id']}, sorted(by_id)
            assert by_id[paused['task_id']]['state'] == 'paused'
            assert by_id[mine['task_id']]['objective'] == tasks.OBJECTIVE
            for row in by_id.values():
                # `kind` names a build's host-made task (none here)
                assert set(row) == {'task_id', 'objective', 'state', 'waiting_reason', 'revision', 'started_at', 'deadline', 'can_resume',
                                    'kind'}
            assert [by_id[key]['can_resume'] for key in (mine['task_id'], running['task_id'], paused['task_id'])] == [False, False, True], \
                'only a paused task with allowance left can be resumed'
            assert by_id[running['task_id']]['started_at'] is not None and by_id[mine['task_id']]['started_at'] is None
            for who, own in (('neighbour', theirs), ('stranger', elsewhere)):
                answer = await client.get('/api/tasks', headers=_as(who))
                assert answer.status_code == 200, (who, answer.text)
                seen = answer.json()['tasks']
                assert [row['task_id'] for row in seen] == [own['task_id']], (who, seen)
            assert {finished['task_id'], ended['task_id'], stopped['task_id'], theirs['task_id'], elsewhere['task_id']}.isdisjoint(by_id)

    harness._drive(scenario)


def test_the_list_rule_is_owned_tasks_rule_for_owners_and_members(pg_schema):
    from agentogami.contracts import NotFound
    from agentogami.hosts import task_starter_rows as rows
    from agentogami.kernel.policy import scope_of
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        base = await _new_task(harness, kernel, 'rule')
        shared = await _seed(kernel, harness, base, task_id='task-shared', owner_subject_id='someone',
                             principal=_person(harness, 'someone').model_dump(mode='json'), members=['member'])
        async with _api(kernel, harness, ('member', _person(harness, 'member')), ('other', _person(harness, 'other'))) as client:
            for who, principal in (('owner', harness.principal), ('member', _person(harness, 'member')),
                                   ('other', _person(harness, 'other'))):
                listed = {row['task_id'] for row in (await client.get('/api/tasks', headers=_as(who))).json()['tasks']}
                for task_id in (base['task_id'], shared['task_id']):
                    async with kernel.host.units(scope_of(principal)) as uow:
                        try:
                            await rows.owned_task(uow, task_id, principal)
                            owned = True
                        except NotFound:
                            owned = False
                    assert (task_id in listed) == owned, (who, task_id)
            assert 'task-shared' in {row['task_id'] for row in (await client.get('/api/tasks', headers=_as('member'))).json()['tasks']}

    harness._drive(scenario)


def test_a_host_made_build_task_belongs_to_the_person_who_approved_the_build_and_stop_is_final(pg_schema):
    """A host-made self-test task is the approving person's: it is listed and the person may stop it. A stopped task is not
    reopened by a later evaluation (`self_test_task.ENDED_BY_EVALUATION` is done and partial only), so the build card's self-test
    needs a rebuild after a Stop; the Stop confirmation says the task cannot be resumed."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        base = await _new_task(harness, kernel, 'host')
        approval = 'approval-1'
        host_id = self_test_task_id(harness.client_id, 't1', approval)
        host = await _seed(kernel, harness, base, task_id=host_id, objective=SELF_TEST_OBJECTIVE,
                           source_message={'run_id': 'r1', 'origin': 'self-test', 'approval_id': approval})
        async with _api(kernel, harness) as client:
            listed = {row['task_id']: row for row in (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']}
            assert host_id in listed and listed[host_id]['objective'] == SELF_TEST_OBJECTIVE
            answer = await _put(client, 'owner', host, 'stopped')
            assert answer.status_code == 200, answer.text
            stopped = await _row(kernel, harness, host_id)
            assert stopped['state'] == 'stopped'
            assert (await _put(client, 'owner', stopped, 'active')).status_code == 409
            assert host_id not in {row['task_id'] for row in (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']}

    harness._drive(scenario)


def test_a_token_without_the_tasks_read_scope_lists_nothing_even_of_its_own_tasks(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'noread')
        blind = _person(harness, harness.principal.subject_id, scopes=frozenset({'tasks.write'}))
        async with _api(kernel, harness, ('blind', blind)) as client:
            assert [row['task_id'] for row in (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']] == [task['task_id']]
            answer = await client.get('/api/tasks', headers=_as('blind'))
            assert answer.status_code == 200 and answer.json() == {'tasks': [], 'can_control': False}

    harness._drive(scenario)


async def _brain_sets(harness, kernel, task_id, revision, state, reason, key):
    """The brain's own `set_task_state` call, through the governed tool path, as a model would send it."""
    run = await tasks.admit(harness, kernel, (('set_task_state', {'task': task_id, 'expected_revision': revision, 'state': state,
                                                                   'reason': reason}),), session=f'brain-{key}', key=f'brain-{key}')
    await tasks.execute(harness, kernel, run)
    return run


def test_resume_after_a_pause_that_cancelled_a_live_run_starts_one_new_run_and_lists_the_task_again(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'continue')
        first = await _start(kernel, harness, task)
        task = await _row(kernel, harness, task['task_id'])
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            assert (await _run(kernel, first))['status'] == 'cancelled'
            paused = await _row(kernel, harness, task['task_id'])
            assert task['task_id'] in {row['task_id'] for row in (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']}
            runs = await _run_ids(kernel, harness)
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 200, answer.text
            for _ in range(2):   # the scanner finds the work started: it starts nothing more
                await kernel.runtime._task_starts.scan()
            [old, new] = await _claims(kernel, harness, task['task_id'])
            assert (old['run_id'], new['status'], new['reason'], new['task_revision']) == (first, 'admitted', 'input', paused['revision'] + 1)
            assert await _run_ids(kernel, harness) == sorted([*runs, new['run_id']]), 'exactly one new run'
            assert (await _run(kernel, new['run_id']))['status'] == 'admitted'
            listed = {row['task_id']: row for row in (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']}
            assert listed[task['task_id']]['state'] == 'active'

    harness._drive(scenario)


def test_a_failed_cancel_after_the_commit_is_still_a_200_and_the_scanner_cancels_later(pg_schema, monkeypatch):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'cancel-fails')
        run_id = await _start(kernel, harness, task)
        task = await _row(kernel, harness, task['task_id'])
        starter = kernel.runtime._task_starts
        real, failing = starter.runtime.cancel, {'on': True}

        async def cancel(*args, **kwargs):
            if failing['on']:
                raise StateUnavailable(False)
            return await real(*args, **kwargs)
        monkeypatch.setattr(starter.runtime, 'cancel', cancel)
        async with _api(kernel, harness) as client:
            answer = await _put(client, 'owner', task, 'paused')
            assert answer.status_code == 200, answer.text
            assert answer.json()['state'] == 'paused', 'the committed compare-and-set is the durable intent'
            paused = await _row(kernel, harness, task['task_id'])
            assert paused['state'] == 'paused' and (await _run(kernel, run_id))['status'] == 'admitted'
            # The last run has not ended yet: a Resume now is refused rather than lost.
            refused = await _put(client, 'owner', paused, 'active')
            assert refused.status_code == 409 and refused.json()['reason'] == 'still_stopping', refused.text
            assert await _row(kernel, harness, task['task_id']) == paused
            failing['on'] = False
            await starter.scan()
            assert (await _run(kernel, run_id))['status'] == 'cancelled'
            assert (await _put(client, 'owner', paused, 'active')).status_code == 200

    harness._drive(scenario)


def test_a_stopped_task_that_still_holds_a_place_is_listed_without_buttons_and_the_cap_sentence_does_not_promise_a_stop_frees_it(pg_schema):
    harness = _task_harness(pg_schema)   # max_active_tasks_per_principal is 2

    async def scenario(kernel):
        held, other, third = [await _new_task(harness, kernel, f'held-{name}') for name in 'abc']
        run_id = await _start(kernel, harness, held)
        held = await _row(kernel, harness, held['task_id'])
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', held, 'stopped')).status_code == 200
            async with kernel.host.engine.begin() as conn:   # an EXECUTE cut mid-flight: its outcome is unknown (I7) and keeps the place
                await conn.execute(insert(tables.operations).values(
                    client_id=harness.client_id, tenant_id='t1', op_id=uuid4().hex, run_id=run_id, tool_call_id=uuid4().hex,
                    tool='test_scaffold', tool_version='1', effect='execute', args={}, preconditions={}, description='x', digest='d',
                    status='unknown', generation=1, admitted_at=datetime.now(timezone.utc), idempotency_key=uuid4().hex,
                    resource_key='exec:task:t'))
            assert (await _put(client, 'owner', other, 'active')).status_code == 200
            assert (await _put(client, 'owner', third, 'paused')).status_code == 200
            listed = {row['task_id']: row for row in (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']}
            assert listed[held['task_id']]['state'] == 'stopped', 'it still counts toward the cap, so the person sees it'
            paused = await _row(kernel, harness, third['task_id'])
            refused = await _put(client, 'owner', paused, 'active')   # held + other + this one is 3 of 2
            assert refused.status_code == 409 and refused.json()['reason'] == 'person_cap_full', refused.text

    harness._drive(scenario)


def test_the_list_is_every_task_the_cap_counts_plus_the_paused_and_open_ones(pg_schema):
    """One predicate (`TaskControls.holds_place`) serves `capacity` and the list: a task the cap counts is never missing from it."""
    from agentogami.kernel.policy import scope_of
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        base = await _new_task(harness, kernel, 'predicate')
        controls = kernel.runtime._task_starts.controls
        states = ('open', 'active', 'waiting', 'verifying', 'paused', 'stopped', 'done', 'partial')
        for state in states:
            await _seed(kernel, harness, base, task_id=f'task-{state}', state=state)
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            counted = {row['task_id'] for row in await controls.counted(uow, harness.principal)}
            listed = {row['task_id'] for row in await controls.holding(uow, harness.principal)}
        assert counted <= listed
        assert {'task-active', 'task-waiting', 'task-verifying'} <= counted, 'a live state that has started no run holds a place'
        assert {'task-open', 'task-paused'} <= listed - counted
        assert not {'task-stopped', 'task-done', 'task-partial'} & listed, 'nothing holds them: they are not listed'

    harness._drive(scenario)


def test_a_token_without_tasks_write_or_not_of_a_user_cannot_change_its_own_task(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'authority')
        me = harness.principal
        reader = _person(harness, me.subject_id, scopes=frozenset({'tasks.read'}))
        service = Principal(client_id=me.client_id, tenant_id=me.tenant_id, subject_id=me.subject_id, kind=PrincipalKind.SERVICE, scopes=SCOPES)
        async with _api(kernel, harness, ('reader', reader), ('service', service)) as client:
            for who in ('reader', 'service'):
                for state in ('paused', 'stopped', 'active'):
                    answer = await _put(client, who, task, state)
                    assert answer.status_code == 403 and answer.json()['reason'] == 'no_authority', (who, state, answer.text)
            listed = (await client.get('/api/tasks', headers=_as('reader'))).json()
            assert listed['can_control'] is False and [row['task_id'] for row in listed['tasks']] == [task['task_id']]
            assert (await client.get('/api/tasks', headers=_as('service'))).status_code == 403
        assert await _row(kernel, harness, task['task_id']) == task

    harness._drive(scenario)


def test_a_revoked_person_cannot_read_the_list_either(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'revoked')
        async with _api(kernel, harness) as client:
            assert (await client.get('/api/tasks', headers=_as('owner'))).status_code == 200
            authority = kernel.runtime._task_starts.authority
            before = authority.current

            async def revoked(client_id, tenant_id, subject_id):
                return None if subject_id == harness.principal.subject_id else await before(client_id, tenant_id, subject_id)
            authority.current = revoked
            answer = await client.get('/api/tasks', headers=_as('owner'))
            assert answer.status_code == 403 and answer.json()['reason'] == 'no_authority', answer.text
            assert (await _put(client, 'owner', task, 'paused')).status_code == 403
        assert await _row(kernel, harness, task['task_id']) == task

    harness._drive(scenario)


def test_an_operator_of_another_account_or_a_neighbouring_operator_gets_the_404_and_an_empty_list(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'operator')
        scopes = frozenset({'operator', 'tasks.read', 'tasks.write'})
        elsewhere = _person(harness, 'ops', tenant='other-account', scopes=scopes)
        neighbour = _person(harness, 'ops-here', scopes=scopes)
        async with _api(kernel, harness, ('elsewhere', elsewhere), ('neighbour', neighbour)) as client:
            for who in ('elsewhere', 'neighbour'):
                for state in ('paused', 'stopped', 'active'):
                    assert (await _put(client, who, task, state)).status_code == 404, (who, state)
                assert (await client.get('/api/tasks', headers=_as(who))).json()['tasks'] == []
        assert await _row(kernel, harness, task['task_id']) == task

    harness._drive(scenario)


def test_two_concurrent_changes_of_one_revision_give_one_200_and_one_409(pg_schema, monkeypatch):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'double')
        barrier, real = asyncio.Barrier(2), TaskControls.lock

        async def meet(self, uow):   # both requests have read the same revision before either takes the lock
            await asyncio.wait_for(barrier.wait(), 10)
            await real(self, uow)
        monkeypatch.setattr(TaskControls, 'lock', meet)
        async with _api(kernel, harness) as client:
            answers = await asyncio.gather(_put(client, 'owner', task, 'paused'), _put(client, 'owner', task, 'stopped'))
        codes = sorted(answer.status_code for answer in answers)
        assert codes == [200, 409], [answer.text for answer in answers]
        loser = next(answer for answer in answers if answer.status_code == 409)
        assert loser.json()['reason'] == 'stale'
        final = await _row(kernel, harness, task['task_id'])
        winner = next(answer for answer in answers if answer.status_code == 200).json()['state']
        assert (final['state'], final['revision']) == (winner, task['revision'] + 1)

    harness._drive(scenario)


@pytest.mark.parametrize('first', ['person', 'brain', 'together'])
def test_the_persons_pause_and_the_brains_set_task_state_race_on_one_revision_and_one_wins(pg_schema, first):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'race')
        revision = task['revision']
        async with _api(kernel, harness) as client:
            if first == 'person':
                person = await _put(client, 'owner', task, 'paused')
                await _brain_sets(harness, kernel, task['task_id'], revision, 'active', 'begin', first)
            elif first == 'brain':
                await _brain_sets(harness, kernel, task['task_id'], revision, 'active', 'begin', first)
                person = await _put(client, 'owner', task, 'paused')
            else:
                run = await tasks.admit(harness, kernel, (('set_task_state', {'task': task['task_id'], 'expected_revision': revision,
                    'state': 'active', 'reason': 'begin'}),), session='brain-together', key='brain-together')
                person, _ = await asyncio.gather(_put(client, 'owner', task, 'paused'), tasks.execute(harness, kernel, run))
        final = await _row(kernel, harness, task['task_id'])
        assert final['revision'] == revision + 1, 'exactly one change was made'
        if final['state'] == 'paused':
            assert person.status_code == 200 and final['waiting_reason'] == 'paused by the person'
        else:
            assert final['state'] == 'active' and person.status_code == 409 and person.json()['reason'] == 'stale'
        if first != 'together':
            assert final['state'] == ('paused' if first == 'person' else 'active')

    harness._drive(scenario)


def test_the_brain_cannot_undo_a_persons_pause_but_may_resume_a_limits_pause(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'binds')
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            paused = await _row(kernel, harness, task['task_id'])
            for state, reason in (('active', 'begin'), ('paused', 'a reason of its own')):
                await _brain_sets(harness, kernel, task['task_id'], paused['revision'], state, reason, f'bind-{state}')
                assert await _row(kernel, harness, task['task_id']) == paused, 'the brain changed what the person paused'
            assert (await _put(client, 'owner', paused, 'active')).status_code == 200, 'only the person resumes it'
            # A pause the host made for the allowance is not the person's: the brain may resume it.
            active = await _row(kernel, harness, task['task_id'])
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(task_table).where(task_table.c.task_id == task['task_id']).values(
                    state='paused', waiting_reason='limits', revision=active['revision'] + 1))
            limits = await _row(kernel, harness, task['task_id'])
            await _brain_sets(harness, kernel, task['task_id'], limits['revision'], 'active', 'begin', 'limits')
            assert (await _row(kernel, harness, task['task_id']))['state'] == 'active'

    harness._drive(scenario)


def test_the_model_cannot_write_the_persons_or_the_hosts_pause_reason_and_is_told_why_a_resume_is_refused():
    from types import SimpleNamespace
    from pydantic import ValidationError
    from agentogami.capabilities.tasks.mutations import PERSON_PAUSE, SetTaskState, state_conditions
    from agentogami.kernel.dispatch.capability import _named_reason
    for reason in (PERSON_PAUSE, 'limits'):
        with pytest.raises(ValidationError, match='reserved'):
            SetTaskState.model_validate({'task': 't', 'expected_revision': 0, 'state': 'paused', 'reason': reason})
        SetTaskState.model_validate({'task': 't', 'expected_revision': 0, 'state': 'paused', 'reason': reason}, context={'host': True})
    assert SetTaskState.model_validate({'task': 't', 'expected_revision': 0, 'state': 'paused', 'reason': 'waiting on the client'})
    task = {'task_id': 't', 'revision': 3, 'state': 'paused', 'waiting_reason': PERSON_PAUSE}
    with pytest.raises(GuardViolation) as caught:
        state_conditions(SetTaskState.model_validate({'task': 't', 'expected_revision': 3, 'state': 'active', 'reason': 'go'}),
                         SimpleNamespace(_task_facts={'task_id': 't', 'task': task}))
    assert 'the person paused this task' in _named_reason(caught.value) and 'only they can resume it' in _named_reason(caught.value)
    person = state_conditions(SetTaskState.model_validate({'task': 't', 'expected_revision': 3, 'state': 'active', 'reason': 'go'}),
                              SimpleNamespace(_task_facts={'task_id': 't', 'task': task, 'person': True}))
    assert person['values'] == {'state': 'active', 'waiting_reason': None}


def test_a_lost_race_in_the_row_writer_is_a_guard_violation_without_a_model_reason(pg_schema):
    from agentogami.hosts import task_starter_rows as rows
    from agentogami.kernel.dispatch.capability import _named_reason
    from agentogami.kernel.policy import scope_of
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'writer')
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            with pytest.raises(GuardViolation) as caught:
                await rows.set_state(uow, task, 'stopped', 'cancelled')   # `task` is the revision before the pause
        assert isinstance(caught.value, rows.TaskRevisionMoved) and _named_reason(caught.value) is None, 'the model-facing text is as before'

    harness._drive(scenario)


# --- round 3 (recheck of 4261d86d): a Pause during a model call, and a Pause while a claim is pending -----------------------------

async def _hold_on(kernel, harness, run_id, purpose, bound=40_000):
    """An unsettled reservation of the run, as `budget.admit` writes it, and the root ledger holding its bound: what a cut model
    stream leaves behind or, for a non-model purpose, a tool's or a child's allowance."""
    async with kernel.host.engine.begin() as conn:
        run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
        ledger = (await conn.execute(select(tables.budget_scopes).where(
            tables.budget_scopes.c.kind == 'root_run', tables.budget_scopes.c.key == run_id))).mappings().one()
        await conn.execute(insert(tables.reservations).values(
            client_id=run['client_id'], tenant_id=run['tenant_id'], attempt_id=uuid4().hex, run_id=run_id, root_run_id=run_id,
            segment_id=uuid4().hex, generation=run['generation'], purpose=purpose, role='main', model='m', currency=ledger['currency'],
            bound=bound, held=bound, actual=None, scopes=[{'kind': 'root_run', 'key': run_id, 'period': 'run'}], status='held'))
        await conn.execute(update(tables.budget_scopes).where(
            tables.budget_scopes.c.kind == 'root_run', tables.budget_scopes.c.key == run_id).values(held=ledger['held'] + bound))
    return bound


async def _paused_after_start(kernel, harness, client, key):
    task = await _new_task(harness, kernel, key)
    run_id = await _start(kernel, harness, task)
    task = await _row(kernel, harness, task['task_id'])
    assert (await _put(client, 'owner', task, 'paused')).status_code == 200
    assert (await _run(kernel, run_id))['status'] == 'cancelled'
    return await _row(kernel, harness, task['task_id']), run_id


def test_resume_after_a_pause_that_cut_a_model_call_counts_the_held_bound_as_spent_and_resumes(pg_schema):
    """The pause cancelled the run mid model call, so a MAIN hold stays unsettled. Resume counts it at its whole bound
    (the P25 rule) instead of refusing for good; the continuation's spend limit is the task's, less that bound."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        async with _api(kernel, harness) as client:
            paused, first = await _paused_after_start(kernel, harness, client, 'cut-call')
            bound = await _hold_on(kernel, harness, first, 'main', bound=600_000)   # more than the run's default spend limit leaves
            runs = await _run_ids(kernel, harness)
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 200, answer.text
            await kernel.runtime._task_starts.scan()
            [old, new] = await _claims(kernel, harness, paused['task_id'])
            assert (new['status'], new['reason']) == ('admitted', 'input')
            assert await _run_ids(kernel, harness) == sorted([*runs, new['run_id']]), 'exactly one new run'
            limits = (await _run(kernel, new['run_id']))['scope']['limits']
            assert limits['spend'] == paused['spend_limit'] - bound, 'the held bound counts as spent'

    harness._drive(scenario)


@pytest.mark.parametrize('what,reason', [('live_child', 'still_stopping'), ('unknown_operation', 'unknown_step'),
                                         ('tool_hold', 'unknown_step')])
def test_a_resume_that_must_still_refuse_says_why_by_a_typed_code_and_writes_nothing(pg_schema, what, reason):
    """The refusals that remain (I7): a run still live anywhere in the tree, an unknown operation, a non-model hold. Each is a class
    the route maps to a code; none is read from a message."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        async with _api(kernel, harness) as client:
            paused, first = await _paused_after_start(kernel, harness, client, f'refuse-{what}')
            async with kernel.host.engine.begin() as conn:
                root = dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == first))).mappings().one())
                if what == 'live_child':   # a child of the cancelled root that has not ended
                    await conn.execute(insert(tables.runs).values(**{**root, 'run_id': uuid4().hex, 'parent_run_id': first,
                                                                     'status': 'admitted', 'lease_owner': None, 'lease_expires_at': None}))
                elif what == 'unknown_operation':
                    await conn.execute(insert(tables.operations).values(
                        client_id=root['client_id'], tenant_id=root['tenant_id'], op_id=uuid4().hex, run_id=first, tool_call_id=uuid4().hex,
                        tool='test_scaffold', tool_version='1', effect='execute', args={}, preconditions={}, description='x', digest='d',
                        status='unknown', generation=1, admitted_at=datetime.now(timezone.utc), idempotency_key=uuid4().hex,
                        resource_key='exec:task:t'))
            if what == 'tool_hold':
                await _hold_on(kernel, harness, first, 'tool')
            claims = await _claims(kernel, harness, paused['task_id'])
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 409 and answer.json()['reason'] == reason, answer.text
            assert 'Traceback' not in answer.json()['detail']
            assert await _row(kernel, harness, paused['task_id']) == paused
            assert await _claims(kernel, harness, paused['task_id']) == claims

    harness._drive(scenario)


async def _pending_claim(kernel, harness, task):
    claim = await kernel.runtime._task_starts.claim(harness.principal, task['task_id'])   # pending, never admitted (a deferred scan leaves it so)
    [row] = await _claims(kernel, harness, task['task_id'])
    assert row['status'] == 'pending' and claim.seq == row['seq']
    return row


def test_pause_and_resume_while_a_claim_is_pending_still_runs_the_task(pg_schema):
    """The reviewer's reproduction (round 2): the pause bumps the revision, so the pending claim can never be admitted; the pause must
    retire it and the resume must write a fresh one."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'pending')
        await _pending_claim(kernel, harness, task)
        task = await _row(kernel, harness, task['task_id'])
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            paused = await _row(kernel, harness, task['task_id'])
            [stale] = await _claims(kernel, harness, task['task_id'])
            assert (stale['status'], stale['retirement_reason']) == ('retired', 'stale_task_revision')
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 200, answer.text
            for _ in range(2):
                await kernel.runtime._task_starts.scan()
            claims = await _claims(kernel, harness, task['task_id'])
            assert [claim['status'] for claim in claims] == ['retired', 'admitted'], claims
            listed = (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']
            assert [row['task_id'] for row in listed] == [task['task_id']]

    harness._drive(scenario)


def test_a_stale_pending_claim_does_not_use_up_the_tasks_one_run(pg_schema):
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'one-run', limits={'spend': 1_000_000, 'max_runs': 1})
        await _pending_claim(kernel, harness, task)
        task = await _row(kernel, harness, task['task_id'])
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            answer = await _put(client, 'owner', await _row(kernel, harness, task['task_id']), 'active')
            assert answer.status_code == 200, answer.text
            await kernel.runtime._task_starts.scan()
            assert [claim['status'] for claim in await _claims(kernel, harness, task['task_id'])] == ['retired', 'admitted']

    harness._drive(scenario)


def test_stop_with_a_pending_claim_leaves_no_place_held(pg_schema):
    from agentogami.kernel.policy import scope_of
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'stop-pending')
        await _pending_claim(kernel, harness, task)
        task = await _row(kernel, harness, task['task_id'])
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'stopped')).status_code == 200
            assert [claim['status'] for claim in await _claims(kernel, harness, task['task_id'])] == ['retired']
            assert (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks'] == []
        async with kernel.host.units(scope_of(harness.principal)) as uow:
            assert await kernel.runtime._task_starts.controls.counted(uow, harness.principal) == []

    harness._drive(scenario)


def test_a_pending_claim_with_admission_evidence_is_not_retired_and_a_resume_says_so(pg_schema):
    """`retire_pending`'s evidence rule: a run of the claim's session that the task does not know means the admission may have
    landed, so nothing is retired on a guess (I7). A Pause still succeeds; a Resume is refused by a code."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'evidence')
        other = await _new_task(harness, kernel, 'evidence-other')
        donor = await _start(kernel, harness, other)
        pending = await _pending_claim(kernel, harness, task)
        async with kernel.host.engine.begin() as conn:   # a run in the pending claim's own session that no claim of the task knows
            row = dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == donor))).mappings().one())
            rid = uuid4().hex
            await conn.execute(insert(tables.runs).values(**{**row, 'run_id': rid, 'root_run_id': rid, 'session_id': pending['session_id']}))
        task = await _row(kernel, harness, task['task_id'])
        async with _api(kernel, harness) as client:
            assert (await _put(client, 'owner', task, 'paused')).status_code == 200
            paused = await _row(kernel, harness, task['task_id'])
            assert [claim['status'] for claim in await _claims(kernel, harness, task['task_id'])] == ['pending']
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 409 and answer.json()['reason'] == 'start_unconfirmed', answer.text
            assert await _row(kernel, harness, task['task_id']) == paused

    harness._drive(scenario)


# --- the list says whether Resume can work (can_resume), by the rule Resume itself applies --------------------------------------

@pytest.mark.parametrize('how', ['allowance_left', 'runs_used_up', 'spend_used_up', 'deadline_passed'])
def test_the_list_offers_resume_only_while_the_allowance_is_left_and_an_ended_one_is_still_refused(pg_schema, how):
    """`can_resume` is `TaskControls.allowance_ended` negated for a paused task: the same helper `check_transition` raises on, so the
    list never offers a Resume the host refuses. The forbidden thing (resuming an ended task) still answers 409 `allowance_ended`
    and changes nothing."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        async with _api(kernel, harness) as client:
            if how == 'runs_used_up':
                task = await _new_task(harness, kernel, 'cr-runs', limits={'spend': 1_000_000, 'max_runs': 1})
                await _start(kernel, harness, task)
                task = await _row(kernel, harness, task['task_id'])
                assert (await _put(client, 'owner', task, 'paused')).status_code == 200
                paused = await _row(kernel, harness, task['task_id'])
            else:
                paused, first = await _paused_after_start(kernel, harness, client, f'cr-{how}')
                if how == 'spend_used_up':
                    await _hold_on(kernel, harness, first, 'main', bound=paused['spend_limit'])   # a cut call counts at its bound
                if how == 'deadline_passed':
                    async with kernel.host.engine.begin() as conn:
                        await conn.execute(update(task_table).where(task_table.c.task_id == paused['task_id']).values(
                            scope_snapshot={**paused['scope_snapshot'], 'deadline': '2000-01-01T00:00:00+00:00'}))
                    paused = await _row(kernel, harness, paused['task_id'])
            listed = await client.get('/api/tasks', headers=_as('owner'))
            assert listed.status_code == 200, listed.text
            [entry] = [row for row in listed.json()['tasks'] if row['task_id'] == paused['task_id']]
            assert entry['state'] == 'paused'
            assert entry['can_resume'] is (how == 'allowance_left'), entry
            claims = await _claims(kernel, harness, paused['task_id'])
            answer = await _put(client, 'owner', paused, 'active')
            if how == 'allowance_left':
                assert answer.status_code == 200, answer.text
            else:
                assert answer.status_code == 409 and answer.json()['reason'] == 'allowance_ended', answer.text
                assert await _row(kernel, harness, paused['task_id']) == paused, 'the refused resume changed nothing'
                assert await _claims(kernel, harness, paused['task_id']) == claims

    harness._drive(scenario)


def test_the_list_keeps_resume_when_the_usage_cannot_be_proved_yet_so_the_resume_answers_in_its_own_words(pg_schema):
    """A run of the tree still live is not an ended allowance (`still_stopping` is the Resume's own answer): the list stays up and
    still offers Resume."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        async with _api(kernel, harness) as client:
            paused, first = await _paused_after_start(kernel, harness, client, 'cr-live-child')
            async with kernel.host.engine.begin() as conn:
                root = dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == first))).mappings().one())
                await conn.execute(insert(tables.runs).values(**{**root, 'run_id': uuid4().hex, 'parent_run_id': first,
                                                                 'status': 'admitted', 'lease_owner': None, 'lease_expires_at': None}))
            listed = await client.get('/api/tasks', headers=_as('owner'))
            assert listed.status_code == 200, listed.text
            [entry] = [row for row in listed.json()['tasks'] if row['task_id'] == paused['task_id']]
            assert entry['can_resume'] is True

    harness._drive(scenario)


def test_a_task_past_its_deadline_reads_as_ran_out_even_while_a_run_of_its_tree_is_live(pg_schema):
    """Review ratchet (owner bugs 2026-11-01): time and runs need no usage proof, so a task past its deadline is not offered a Resume
    while a step of its tree is unsettled (it would answer `still_stopping` now and `allowance_ended` later, never work). The Resume is
    refused as ended and changes nothing."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        async with _api(kernel, harness) as client:
            paused, first = await _paused_after_start(kernel, harness, client, 'cr-deadline-live-child')
            async with kernel.host.engine.begin() as conn:
                root = dict((await conn.execute(select(tables.runs).where(tables.runs.c.run_id == first))).mappings().one())
                await conn.execute(insert(tables.runs).values(**{**root, 'run_id': uuid4().hex, 'parent_run_id': first,
                                                                 'status': 'admitted', 'lease_owner': None, 'lease_expires_at': None}))
                await conn.execute(update(task_table).where(task_table.c.task_id == paused['task_id']).values(
                    scope_snapshot={**paused['scope_snapshot'], 'deadline': '2000-01-01T00:00:00+00:00'}))
            paused = await _row(kernel, harness, paused['task_id'])
            listed = await client.get('/api/tasks', headers=_as('owner'))
            assert listed.status_code == 200, listed.text
            [entry] = [row for row in listed.json()['tasks'] if row['task_id'] == paused['task_id']]
            assert entry['can_resume'] is False, entry
            claims = await _claims(kernel, harness, paused['task_id'])
            answer = await _put(client, 'owner', paused, 'active')
            assert answer.status_code == 409 and answer.json()['reason'] == 'allowance_ended', answer.text
            assert await _row(kernel, harness, paused['task_id']) == paused
            assert await _claims(kernel, harness, paused['task_id']) == claims

    harness._drive(scenario)
