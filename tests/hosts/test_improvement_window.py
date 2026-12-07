"""A build's host-made improvement task kept its first run's one-hour window, so no critic run could start later.

Live Stack 1 (2026-11-03, read-only): all 56 improvement tasks that were not superseded were `paused` / `limits`, revision 1,
with no claim: the task scan paused each one an hour after the self-test admission that made it (its scope snapshot kept that
run's deadline), and a critic or round claim past the deadline pauses it too. The task has no work of its own and lives while
its build is committed. Now the scan never pauses it for its deadline, and each claim renews its window (now + the
deployment's run deadline, never earlier), opening again a task the host paused for that deadline alone.

Real kernel, approvals, admission, task scan and claims; the designer and target are scripted. No model call is made by the
claims here (they are only claimed and admitted).
"""
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_improvement_task import _no_deployment_judge  # noqa: F401
from test_quality_starter import _fixture
from test_selftest_evicted import _built_and_admitted, _script
from agentogami.contracts import GuardViolation, RunScope
from agentogami.hosts.task_schema import tasks
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


async def _without_window(api, wid):
    """RF-21 round 2: with the autopilot window (on by default) the critic waits while the build's self-test is admitted (the one
    shared cap); these claims are made while it is admitted, so these builds are approved without the window, as before RF-21.
    The window's own case is tests/hosts/test_autopilot_window.py."""
    assert (await api.put(f'/api/workspaces/{wid}/composition/autopilot', headers=_headers(),
        json={'autopilot': 'off', 'expected_revision': 0})).status_code == 200


async def _row(kernel, task_id):
    async with kernel.host.engine.connect() as conn:
        return dict((await conn.execute(select(tasks).where(tasks.c.task_id == task_id))).mappings().one())


async def _set(kernel, task_id, **values):
    async with kernel.host.engine.begin() as conn:
        await conn.execute(update(tasks).where(tasks.c.task_id == task_id).values(**values))


def _past(row, hours=2):
    """The row's scope snapshot with its deadline `hours` before now (the live tasks were hours or days past it)."""
    from datetime import datetime, timezone
    scope = RunScope.model_validate(row['scope_snapshot'])
    return scope.model_copy(update={'deadline': datetime.now(timezone.utc) - timedelta(hours=hours)}).model_dump(mode='json')


async def _critic_claim(kernel, actor, task_id, key):
    from agentogami.hosts.quality_critic_run import CRITIC_INPUT
    from agentogami.hosts.task_starter import CRITIC_HOST
    starter = kernel.runtime.default._task_starts
    return await starter.continue_task(actor, task_id, CRITIC_INPUT, 'critic:' + key, critic_host=CRITIC_HOST)


@pytest.mark.postgres
def test_an_improvement_task_past_its_first_window_is_not_paused_and_a_later_critic_claim_renews_it(
        brain_api_db, brain_client, tmp_path):
    """Hours after the self-test admission that made it: the task scan leaves it open (plant: the scan's deadline pause),
    and the critic's claim is made and admitted with a fresh window (plant: no renewal, "task total allowance ended" and
    the task paused). A model-made task whose source only claims the origin is never renewed."""
    from agentogami.hosts.improvement_task import is_improvement_task, renew_improvement_window
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _without_window(api, wid)
            await _built_and_admitted(api, kernel, wid)
            actor = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            async with kernel.host.engine.connect() as conn:
                task = dict((await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                    tasks.c.source_message['origin'].astext == 'improvement'))).mappings().one())
            assert is_improvement_task(task) and task['state'] == 'open'
            await _set(kernel, task['task_id'], scope_snapshot=_past(task))
            # the scan: the stale deadline pauses no improvement task
            await kernel.runtime.default._task_starts.scan()
            assert (await _row(kernel, task['task_id']))['state'] == 'open'
            # the claim renews the window: now + the run deadline
            before = kernel.runtime.default._clock()
            claim = await _critic_claim(kernel, actor, task['task_id'], 'late-1')
            renewed = await _row(kernel, task['task_id'])
            deadline = RunScope.model_validate(renewed['scope_snapshot']).deadline
            window = timedelta(seconds=kernel.root_scope.deadline_s)
            assert before + window <= deadline <= kernel.runtime.default._clock() + window, (before, deadline)
            assert {k: v for k, v in renewed['scope_snapshot'].items() if k != 'deadline'} == {
                k: v for k, v in task['scope_snapshot'].items() if k != 'deadline'}
            assert (renewed['spend_limit'], renewed['max_runs']) == (task['spend_limit'], task['max_runs'])
            run_id = await kernel.runtime._start_task(claim)
            async with kernel.host.engine.connect() as conn:
                run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
            assert run['status'] == 'admitted' and run['deadline'] > before, run['deadline']
            # a forged task: the improvement origin on a task id the host never derived is never renewed
            forged = {**renewed, 'task_id': 'task_forged', 'state': 'open'}
            assert not is_improvement_task(forged)
            async with kernel.host.units(_scope(actor)) as uow:
                assert await renew_improvement_window(uow, forged, now=before, window_s=3600.0, room=True) is False
    run_async(scenario())


@pytest.mark.postgres
def test_an_improvement_task_the_host_paused_for_its_deadline_alone_opens_again_at_its_next_claim_and_no_other_pause_does(
        brain_api_db, brain_client, tmp_path):
    """The live rows (paused / limits, no claim, deadline passed) open again at the critic's claim, with a fresh window. Attacks:
    the person's own pause stays and the claim is refused; a host pause for its SPEND (none left) stays and the claim is
    refused. Plant: no reopen (the live tasks stay dead)."""
    from agentogami.capabilities.tasks.mutations import LIMITS_PAUSE, PERSON_PAUSE
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _without_window(api, wid)
            await _built_and_admitted(api, kernel, wid)
            actor = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            async with kernel.host.engine.connect() as conn:
                task = dict((await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                    tasks.c.source_message['origin'].astext == 'improvement'))).mappings().one())
            # the person's own pause is theirs
            await _set(kernel, task['task_id'], state='paused', waiting_reason=PERSON_PAUSE, scope_snapshot=_past(task))
            with pytest.raises(GuardViolation, match='task is not active'):
                await _critic_claim(kernel, actor, task['task_id'], 'person')
            assert (await _row(kernel, task['task_id']))['waiting_reason'] == PERSON_PAUSE
            # a host pause for its spend (none left) is a real end
            await _set(kernel, task['task_id'], waiting_reason=LIMITS_PAUSE, spend_limit=0)
            with pytest.raises(GuardViolation, match='task is not active'):
                await _critic_claim(kernel, actor, task['task_id'], 'no-spend')
            assert (await _row(kernel, task['task_id']))['state'] == 'paused'
            # the live shape: paused for limits by its deadline alone, runs and spend left: the claim opens it again
            await _set(kernel, task['task_id'], spend_limit=task['spend_limit'])
            claim = await _critic_claim(kernel, actor, task['task_id'], 'live')
            reopened = await _row(kernel, task['task_id'])
            assert reopened['state'] == 'active' and reopened['waiting_reason'] is None, reopened['state']
            assert RunScope.model_validate(reopened['scope_snapshot']).deadline > kernel.runtime.default._clock()
            assert claim.task_id == task['task_id']
    run_async(scenario())


def _scope(actor):
    from agentogami.kernel.policy import scope_of
    return scope_of(actor)


@pytest.mark.postgres
def test_a_person_paused_improvement_task_past_its_window_resumes_and_its_next_claim_gets_a_renewed_window(
        brain_api_db, brain_client, tmp_path):
    """Round-10 review: the person's own pause is never opened by the renewal, so their Resume is the way back; it read the
    frozen deadline (`TaskControls.allowance_ended`) and refused for good. Now the improvement task's time ends nothing (its
    window is renewed per claim); its spend still does. The Resume is offered and works, and the next critic claim is admitted
    with a renewed window. Plants: the deadline read in `allowance_ended` (TaskAllowanceEnded); no renewal at the claim."""
    from agentogami.capabilities.tasks.mutations import PERSON_PAUSE
    from agentogami.hosts.task_control_routes import REASONS
    from agentogami.hosts.task_controls import TaskAllowanceEnded
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', [*_script(products, wid, shared, settings)])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _without_window(api, wid)
            await _built_and_admitted(api, kernel, wid)
            actor = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
            starter = kernel.runtime.default._task_starts
            async with kernel.host.engine.connect() as conn:
                task = dict((await conn.execute(select(tasks).where(tasks.c.client_id == settings.client_id,
                    tasks.c.source_message['origin'].astext == 'improvement'))).mappings().one())
            # attack first: its spend still ends it (a paused task with no spend left is not resumed, its window or not)
            await _set(kernel, task['task_id'], state='paused', waiting_reason=PERSON_PAUSE, scope_snapshot=_past(task),
                       spend_limit=0)
            spent = await _row(kernel, task['task_id'])
            with pytest.raises(TaskAllowanceEnded):
                await starter.control(actor, task['task_id'], spent['revision'], 'active', REASONS['active'])
            assert await _row(kernel, task['task_id']) == spent
            await _set(kernel, task['task_id'], spend_limit=task['spend_limit'])
            paused = await _row(kernel, task['task_id'])
            # the one allowance rule the list (`can_resume`) and the Resume share says it has not ended
            async with kernel.host.units(_scope(actor)) as uow:
                assert await starter.controls.allowance_ended(uow, paused, person=True) is False
            resumed = await starter.control(actor, task['task_id'], paused['revision'], 'active', REASONS['active'])
            assert resumed['state'] == 'open', resumed   # round 11: its resting state; the claim below activates it
            before = kernel.runtime.default._clock()
            claim = await _critic_claim(kernel, actor, task['task_id'], 'after-resume')
            renewed = await _row(kernel, task['task_id'])
            assert RunScope.model_validate(renewed['scope_snapshot']).deadline >= before + timedelta(
                seconds=kernel.root_scope.deadline_s)
            run_id = await kernel.runtime._start_task(claim)
            async with kernel.host.engine.connect() as conn:
                run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
            assert run['status'] == 'admitted' and run['deadline'] > before
    run_async(scenario())
