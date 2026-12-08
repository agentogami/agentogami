"""Round-11 review (I1): a Resume of a host-made improvement task left it `active` with no run, holding a place in the person's cap.

80db8014 let a person resume an improvement task past its first window. One that never had a claim (all 56 paused tasks on Stack
1) then sat `active` with no run: `TaskControls.holds_place` counts an active task that started no run toward the person's cap
(2 here), the scan never starts it (it has no work of its own) and nothing rests it, so two such Resumes filled the cap
and the person's own task got 409 `person_cap_full`. The model reached the same state with `set_task_state(active)`.

Now a Resume, or the model's `set_task_state(active)`, of a host-made improvement task returns it to `open`, its resting state
(its critic's and rounds' claims activate it), so keeps its meaning: a place is held by live work. Also: a forged
`origin: improvement` task (an id the host never derived) past its deadline still reads as ended (`allowance_ended`).
Real host, routes and Postgres (the task control harness of test_task_control_routes).
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentogami.capabilities.tasks.mutations import LIMITS_PAUSE, SetTaskState, state_conditions
from agentogami.contracts import RunScope
from agentogami.hosts.improvement_task import OBJECTIVE, improvement_task_id
from agentogami.hosts.task_controls import rests_open
from tests.hosts.test_task_control_routes import _api, _as, _new_task, _put, _row, _seed, _task_harness


def _expired(kernel, own):
    clock = kernel.runtime._task_starts.controls.clock
    return RunScope.model_validate(own['scope_snapshot']).model_copy(
        update={'deadline': clock() - timedelta(hours=2)}).model_dump(mode='json')


async def _idle_improvement_tasks(kernel, harness, own, approvals):
    """Never-claimed improvement tasks of the person, paused for `limits` past their window: the live Stack 1 shape."""
    seeded = []
    for approval in approvals:
        task_id = improvement_task_id(harness.client_id, own['tenant_id'], approval)
        seeded.append(await _seed(kernel, harness, own, task_id=task_id, objective=OBJECTIVE, state='paused',
            waiting_reason=LIMITS_PAUSE, scope_snapshot=_expired(kernel, own),
            source_message={'run_id': 'r1', 'origin': 'improvement', 'approval_id': approval}))
    return seeded


@pytest.mark.postgres
def test_resumed_idle_improvement_tasks_rest_open_and_never_fill_the_persons_cap(pg_schema):
    """The reviewer's proof (r11check/test_r11_cap.py), now the regression: both improvement tasks are offered a Resume and
    resumed, each to `open`; the person's own paused task then resumes (200), it is not refused `person_cap_full`. Plant:
    the Resume leaving them `active` (the own task's Resume is 409 person_cap_full)."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        own = await _new_task(harness, kernel, 'own')
        seeded = await _idle_improvement_tasks(kernel, harness, own, ('ap-1', 'ap-2'))
        async with _api(kernel, harness) as client:
            listed = {row['task_id']: row for row in (await client.get('/api/tasks', headers=_as('owner'))).json()['tasks']}
            # A `limits` pause the host made is plumbing and no longer listed; its Resume, by the
            # route or the model's set_task_state, still rests it open, which is what this test pins
            assert not {row['task_id'] for row in seeded} & set(listed)
            assert (await _put(client, 'owner', own, 'paused')).status_code == 200
            for row in seeded:
                answer = await _put(client, 'owner', await _row(kernel, harness, row['task_id']), 'active')
                assert answer.status_code == 200 and answer.json()['state'] == 'open', answer.text
            assert [(await _row(kernel, harness, row['task_id']))['state'] for row in seeded] == ['open', 'open']
            mine = await _row(kernel, harness, own['task_id'])
            answer = await _put(client, 'owner', mine, 'active')
            assert answer.status_code == 200 and answer.json()['state'] == 'active', answer.text

    harness._drive(scenario)


@pytest.mark.postgres
def test_the_models_set_task_state_active_of_an_improvement_task_rests_it_open_and_a_forged_one_is_not_special(pg_schema):
    """The model's path shares `state_conditions`: with the host's `rests_open` fact (hosts/tasks.mutation_facts), `active` from
    paused or open is `open`; from active (a claim being admitted) it is unchanged. A forged `origin: improvement` task (an id
    the host never derived) gets no such fact, and past its deadline it still reads as ended. Plant: `allowance_ended`
    skipping the deadline on the origin alone."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        own = await _new_task(harness, kernel, 'own-2')
        [real] = await _idle_improvement_tasks(kernel, harness, own, ('ap-3',))
        forged = await _seed(kernel, harness, own, task_id='task_forged_' + own['task_id'][-8:], objective=OBJECTIVE,
            state='paused', waiting_reason=LIMITS_PAUSE, scope_snapshot=_expired(kernel, own),
            source_message={'run_id': 'r1', 'origin': 'improvement', 'approval_id': 'ap-4'})
        real, forged = await _row(kernel, harness, real['task_id']), await _row(kernel, harness, forged['task_id'])
        assert rests_open(real) and not rests_open(forged)
        for start in ('paused', 'open', 'active'):
            row = {**real, 'state': start, 'waiting_reason': LIMITS_PAUSE if start == 'paused' else None}
            args = SetTaskState.model_validate({'task': row['task_id'], 'expected_revision': row['revision'],
                                                'state': 'active', 'reason': 'go'})
            prepared = state_conditions(args, SimpleNamespace(_task_facts={'task_id': row['task_id'], 'task': row,
                                                                           'rests_open': rests_open(row)}))
            assert prepared['values']['state'] == ('active' if start == 'active' else 'open'), start
            assert prepared['result']['state'] == prepared['values']['state']
        args = SetTaskState.model_validate({'task': forged['task_id'], 'expected_revision': forged['revision'],
                                            'state': 'active', 'reason': 'go'})
        prepared = state_conditions(args, SimpleNamespace(_task_facts={'task_id': forged['task_id'], 'task': forged,
                                                                       'rests_open': rests_open(forged)}))
        assert prepared['values']['state'] == 'active'
        controls = kernel.runtime._task_starts.controls
        async with kernel.host.units(_scope(own)) as uow:
            assert await controls.allowance_ended(uow, forged, person=True) is True, 'a forged task keeps its deadline'
            assert await controls.allowance_ended(uow, real, person=True) is False

    harness._drive(scenario)


def _scope(own):
    from agentogami.contracts import Principal
    from agentogami.kernel.policy import scope_of
    return scope_of(Principal.model_validate(own['principal']))


@pytest.mark.postgres
def test_the_models_set_task_state_active_through_dispatch_rests_a_seeded_improvement_task_open(pg_schema):
    """Round-12 review: the host supplies `rests_open` on the MODEL's path (hosts/tasks.mutation_facts). A scripted model asks
    `set_task_state(active)` through dispatch (as testing/conformance/tasks.py does) on an improvement task the host paused
    for `limits`: the run completes and the row is `open`, holding no place. The same call on a forged origin-improvement
    task (an id the host never derived) makes it `active`. Plant: delete the two lines of `mutation_facts` that set the fact
    (the improvement task ends `active`)."""
    from uuid import uuid4
    from agentogami.contracts import RunStatus
    from agentogami.testing import tasks as task_fixture
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        own = await _new_task(harness, kernel, 'own-3')
        [real] = await _idle_improvement_tasks(kernel, harness, own, ('ap-5',))
        forged = await _seed(kernel, harness, own, task_id='task_forged3_' + own['task_id'][-8:], objective=OBJECTIVE,
            state='paused', waiting_reason=LIMITS_PAUSE, scope_snapshot=own['scope_snapshot'],
            source_message={'run_id': 'r1', 'origin': 'improvement', 'approval_id': 'ap-6'})
        for row, expected in ((real, 'open'), (forged, 'active')):
            row = await _row(kernel, harness, row['task_id'])
            script = (('set_task_state', {'task': row['task_id'], 'expected_revision': row['revision'], 'state': 'active',
                                          'reason': 'begin'}),)
            run_id = await task_fixture.admit(harness, kernel, script, session='rest-open-' + uuid4().hex, key=uuid4().hex)
            await task_fixture.execute(harness, kernel, run_id)
            result = await kernel.runtime.result(run_id, harness.principal)
            assert result.status is RunStatus.COMPLETED, result
            after = await _row(kernel, harness, row['task_id'])
            assert (after['state'], after['revision']) == (expected, row['revision'] + 1), (row['task_id'], after['state'])

    harness._drive(scenario)


async def _pending_claim_row(kernel, harness, task):
    """A critic or round claim of `task` that holds a place (`TaskControls._occupied`: a pending claim)."""
    from sqlalchemy import insert
    from agentogami.hosts.task_start_schema import starts
    async with kernel.host.engine.begin() as conn:
        await conn.execute(insert(starts).values(client_id=harness.client_id, tenant_id=task['tenant_id'],
            task_id=task['task_id'], seq=1, wake_key='critic:' + task['task_id'], request_key='critic-key:' + task['task_id'],
            session_id='critic-session-' + task['task_id'], input='critic', principal=task['principal'], fingerprint='f',
            task_revision=task['revision'], reason='critic', status='pending'))


@pytest.mark.postgres
def test_d507_an_idle_improvement_task_is_not_listed_until_a_claim_holds_a_place_and_a_forged_one_always_is(pg_schema):
    """Owner, production 2026-11-05: "Improvement of the built agent" sat in the list as "Waiting to start" with Pause, Resume and
    Stop, though it never starts on its own (it has no work; its critic and round claims activate it) and Stop silently ends the
    build's improvement loop. Now GET /api/tasks leaves out a host-made improvement task (`is_improvement_task`) that holds no place
    and is `open`, or is paused for `limits` with its allowance ended; with a pending claim, or left active, it is listed; a model-
    made task with a forged `origin: improvement` is listed. Review F1 (the ratchet): a task the PERSON paused is always listed
    with its Resume, or the loop would die with nothing visible (the model cannot resume a person's pause, and claims need open or
    active). Plants: no filter (the idle open one is listed); hiding every task with no place (the person's pause is hidden)."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        own = await _new_task(harness, kernel, 'own-4')
        idle_paused, idle_open, claimed, stuck, mine, spent = await _idle_improvement_tasks(
            kernel, harness, own, ('ap-7', 'ap-8', 'ap-9', 'ap-11', 'ap-12', 'ap-13'))
        from sqlalchemy import update
        from agentogami.hosts.task_schema import tasks as task_table
        async with kernel.host.engine.begin() as conn:
            await conn.execute(update(task_table).where(task_table.c.task_id.in_([idle_open['task_id'], claimed['task_id']]))
                               .values(state='open', waiting_reason=None))
            # left `active` with no run (a crash between a claim and its rest): it counts toward the cap (`holds_place`), so it
            # stays listed, or the person could not see what fills the cap (the list is every task the cap counts)
            await conn.execute(update(task_table).where(task_table.c.task_id == stuck['task_id'])
                               .values(state='active', waiting_reason=None))
            from agentogami.capabilities.tasks.mutations import PERSON_PAUSE
            await conn.execute(update(task_table).where(task_table.c.task_id == mine['task_id'])
                               .values(state='paused', waiting_reason=PERSON_PAUSE))
            # a `limits` pause whose allowance has ended (spend used up: 0 of 0): Resume cannot work, so nothing is offered
            await conn.execute(update(task_table).where(task_table.c.task_id == spent['task_id']).values(spend_limit=0))
        await _pending_claim_row(kernel, harness, await _row(kernel, harness, claimed['task_id']))
        forged = await _seed(kernel, harness, own, task_id='task_forged7_' + own['task_id'][-8:], objective=OBJECTIVE,
            state='open', waiting_reason=None, source_message={'run_id': 'r1', 'origin': 'improvement', 'approval_id': 'ap-10'})
        async with _api(kernel, harness) as client:
            answer = await client.get('/api/tasks', headers=_as('owner'))
            assert answer.status_code == 200, answer.text
            rows = {row['task_id']: row for row in answer.json()['tasks']}
            listed = set(rows)
        assert idle_open['task_id'] not in listed, 'idle and open: not listed'
        assert spent['task_id'] not in listed, 'a limits pause whose allowance ended: not listed'
        assert rows[mine['task_id']]['can_resume'] is True, 'the person\'s own pause stays listed with its Resume'
        # A limits pause with allowance left is reopened by its next claim
        assert idle_paused['task_id'] not in listed, 'a limits pause the host made: plumbing, not listed'
        assert claimed['task_id'] in listed, 'a claim holds a place: listed'
        assert stuck['task_id'] in listed, 'active with no run holds a place: listed'
        from agentogami.kernel.policy import scope_of
        from agentogami.contracts import Principal
        controls = kernel.runtime._task_starts.controls
        async with kernel.host.units(scope_of(Principal.model_validate(own['principal']))) as uow:
            counted = {row['task_id'] for row in await controls.counted(uow, harness.principal)}
        assert counted <= listed, 'every task the cap counts is listed'
        assert forged['task_id'] in listed, 'a forged origin is not the host\'s task: listed as any other'
        assert own['task_id'] in listed

    harness._drive(scenario)


@pytest.mark.postgres
def test_host_made_build_tasks_the_host_paused_are_not_listed_and_the_listed_ones_carry_their_kind(pg_schema):
    """live bc1 (every Stack 1 workspace, a fresh one too, showed dozens of paused "Improvement of the built agent" tasks; 55
    improvement and 4 self-test tasks of the one person were paused for `limits`). A build's host-made improvement or self-test
    task is the platform's plumbing: the host paused it for its time window and reopens it at its next claim, so it is not
    listed unless it waits for the person (they paused it) or holds a place (it runs for them). The person's own task and a model-made
    task with a forged origin are listed as before. A listed host-made task says which it is (`kind`), so Studio shows its title in
    the person's language; any other task has no kind and shows its own objective."""
    from agentogami.capabilities.tasks.mutations import PERSON_PAUSE
    from agentogami.hosts.self_test_task import OBJECTIVE as SELF_TEST, self_test_task_id
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        own = await _new_task(harness, kernel, 'own-708')
        limits, person = await _idle_improvement_tasks(kernel, harness, own, ('ap-20', 'ap-21'))
        test_id = self_test_task_id(harness.client_id, own['tenant_id'], 'ap-22')
        self_test = await _seed(kernel, harness, own, task_id=test_id, objective=SELF_TEST, state='paused',
            waiting_reason=LIMITS_PAUSE, source_message={'run_id': 'r1', 'origin': 'self-test', 'approval_id': 'ap-22'})
        forged = await _seed(kernel, harness, own, task_id='task_forged8_' + own['task_id'][-8:], objective=OBJECTIVE,
            state='paused', waiting_reason=LIMITS_PAUSE,
            source_message={'run_id': 'r1', 'origin': 'improvement', 'approval_id': 'ap-23'})
        from sqlalchemy import update
        from agentogami.hosts.task_schema import tasks as task_table
        async with kernel.host.engine.begin() as conn:
            await conn.execute(update(task_table).where(task_table.c.task_id == person['task_id'])
                               .values(waiting_reason=PERSON_PAUSE))
        async with _api(kernel, harness) as client:
            answer = await client.get('/api/tasks', headers=_as('owner'))
        assert answer.status_code == 200, answer.text
        rows = {row['task_id']: row for row in answer.json()['tasks']}
        assert limits['task_id'] not in rows, 'an improvement task the host paused is plumbing: not listed'
        assert self_test['task_id'] not in rows, 'a self-test task the host paused is plumbing: not listed'
        assert rows[person['task_id']]['kind'] == 'improvement' and rows[person['task_id']]['can_resume'] is True, \
            'one the person paused waits for them: listed, with its kind and Resume'
        assert rows[forged['task_id']]['kind'] is None, 'a forged origin is not the host\'s task: listed as any other'
        assert rows[own['task_id']]['kind'] is None

    harness._drive(scenario)
