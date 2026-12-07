"""A model request on a build's improvement task that timed out leaves its hold, and the task's next claim counts it
as spent at its whole bound instead of refusing every later claim for good; anything else unsettled still refuses.

The real flow: a build, its host-made improvement task, the client-request writer's first request through the real
critic runner and gateway, whose provider times out (only the provider's answer is scripted). Its run ends `completed` and its
reservation stays `held`. The next claim on the same task is the critic host's own (`continue_task` with the `critic:` key, as
`QualityCriticRunner` makes it) and its admission (`_start_task`). The attacks change one thing of the first run's tree each: a
non-model hold, an operation whose outcome is unknown (I7), a run still going and a cap the hold reaches; a plain continuation of
the same task that is not the critic host's now counts the hold too, which the gateway recorded as final. Postgres, offline.
"""
import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_d638_client_request_host import ASK, _Routed, _say, _timed_out
from test_quality_native import built
from tests.capabilities.test_quality_sets import CASE
from agentogami.contracts import GuardViolation
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


async def _timed_out_writer(settings, client, products, wid, model, api, kernel):
    """Build, then the first staging, whose writer request times out: (owner, improvement task id, the writer's first run)."""
    from agentogami.hosts.improvement_task import committed_improvement_task
    from agentogami.hosts.task_start_schema import starts
    from agentogami.kernel.state import tables
    await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
    await _say(api, kernel, wid, 'ask', ASK)
    await built(api, kernel, wid, 'd660-build')
    model.writer = _timed_out
    await _turn(api, kernel, wid, 'd660-stage')
    assert model.writer_requests >= 1
    who = _who(settings.client_id)
    task_id = await committed_improvement_task(kernel, products, who, wid, authority=kernel.composer._authority)
    owner = (await kernel.composer._authority.current(settings.client_id, 't1', 'u1')).principal
    async with kernel.host.engine.connect() as conn:
        [claim] = (await conn.execute(select(starts).where(starts.c.task_id == task_id))).mappings().all()
        run = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == claim['run_id']))).mappings().one()
        holds = (await conn.execute(select(tables.reservations).where(
            tables.reservations.c.run_id == run['run_id']))).mappings().all()
    assert claim['wake_key'].startswith('input:critic:writer:') and run['status'] == 'completed'
    # the gateway's own retries of the timeout are attempts of their own (`retry`), each held at its bound: model holds all
    assert holds and {row['status'] for row in holds} == {'held'} and {row['purpose'] for row in holds} <= {'main', 'retry'}, holds
    return owner, task_id, run


def _writer_key():
    return 'critic:writer:' + 'a' * 16 + ':' + uuid4().hex[:12]


async def _claims(kernel, task_id):
    from agentogami.hosts.task_start_schema import starts
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(starts.c.seq).where(starts.c.task_id == task_id))).scalars().all()


async def _ledger(kernel, run):
    from agentogami.kernel.state import tables
    async with kernel.host.engine.connect() as conn:
        row = (await conn.execute(select(tables.budget_scopes).where(tables.budget_scopes.c.kind == 'root_run',
            tables.budget_scopes.c.key == run['root_run_id'], tables.budget_scopes.c.period == 'run'))).mappings().one()
    return row['settled'], row['held']


def _flow(brain_api_db, brain_client, tmp_path):
    from test_quality_starter import _fixture
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    content = products.store().read_file(wid, 'design/proposed-spec.json')
    designer = CensusTransport('anthropic', [Text('Noted'),
        ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()}),
        Text('Built'), ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'expected_revision': None,
                                                       'payload': {'cases': [CASE], 'settings': {}}}), Text('Staged')])
    return settings, client, products, wid, _Routed(designer)


@pytest.mark.postgres
def test_a_timed_out_model_request_on_the_improvement_task_is_spend_at_its_bound_and_the_next_claim_is_admitted(
        brain_api_db, brain_client, tmp_path):
    """Before the claim raised TaskUnresolvedWork (the strict proof), so the build's writer retry and every later critic and
    improvement claim on its task were refused for good. Now the claim is written and admitted; the hold stays held at its bound
    and the new run's spend allowance is the task's limit less the earlier run's settled plus held cost (never undercounted)."""
    settings, client, products, wid, model = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        from agentogami.hosts.quality_critic_run import CRITIC_INPUT
        from agentogami.hosts.task_schema import tasks
        from agentogami.hosts.task_starter import CRITIC_HOST
        from agentogami.kernel.state import tables
        async with _serve(settings, client, products, model) as (api, kernel):
            owner, task_id, first = await _timed_out_writer(settings, client, products, wid, model, api, kernel)
            settled, held = await _ledger(kernel, first)
            assert held > 0
            starter = kernel.runtime.default._task_starts
            claim = await starter.continue_task(owner, task_id, CRITIC_INPUT, _writer_key(), critic_host=CRITIC_HOST)
            second = await kernel.runtime._start_task(claim)
            async with kernel.host.engine.connect() as conn:
                limit = (await conn.execute(select(tasks.c.spend_limit).where(tasks.c.task_id == task_id))).scalar_one()
                run = (await conn.execute(select(tables.runs.c.scope).where(tables.runs.c.run_id == second))).scalar_one()
                kept = (await conn.execute(select(tables.reservations.c.status, tables.reservations.c.held).where(
                    tables.reservations.c.run_id == first['run_id']))).all()
            assert run['limits']['spend'] <= limit - (settled + held), (run['limits'], limit, settled, held)
            assert {row.status for row in kept} == {'held'} and sum(row.held for row in kept) == held, 'never released'
            assert await _ledger(kernel, first) == (settled, held)
    run_async(scenario())


async def _non_model_hold(kernel, run):
    """An unsettled child allowance of the first run, as `admit_child` leaves it, with the root row holding its bound."""
    from agentogami.kernel.state import tables
    async with kernel.host.engine.begin() as conn:
        await conn.execute(insert(tables.reservations).values(
            client_id=run['client_id'], tenant_id=run['tenant_id'], attempt_id=uuid4().hex, run_id=run['run_id'],
            root_run_id=run['root_run_id'], segment_id=uuid4().hex, generation=run['generation'], purpose='child', role='main',
            model='m', currency='USD', bound=7, held=7, actual=None,
            scopes=[{'kind': 'root_run', 'key': run['root_run_id'], 'period': 'run'}], status='held'))
        await conn.execute(text("UPDATE budget_scopes SET held = held + 7 WHERE client_id = :client AND kind = 'root_run' "
                                "AND key = :run AND period = 'run'"), {'client': run['client_id'], 'run': run['root_run_id']})


async def _unknown_operation(kernel, run):
    """An operation of the first run whose outcome is unknown (an effect cut mid-flight): I7 keeps it unresolved."""
    from datetime import datetime, timezone
    from agentogami.kernel.state import tables
    async with kernel.host.engine.begin() as conn:
        await conn.execute(insert(tables.operations).values(
            client_id=run['client_id'], tenant_id=run['tenant_id'], op_id=uuid4().hex, run_id=run['run_id'],
            tool_call_id=uuid4().hex, tool='test_scaffold', tool_version='1', effect='execute', args={}, preconditions={},
            description='test_scaffold', digest='d', status='unknown', generation=run['generation'],
            admitted_at=datetime.now(timezone.utc), idempotency_key=uuid4().hex, resource_key='exec:task:t'))


async def _still_running(kernel, run):
    from agentogami.kernel.state import tables
    async with kernel.host.engine.begin() as conn:
        await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run['run_id']).values(status='running'))


@pytest.mark.postgres
@pytest.mark.parametrize('attack, refusal', [
    pytest.param(_non_model_hold, 'TaskUnresolvedWork', id='a-non-model-hold-still-refuses'),
    pytest.param(_unknown_operation, 'TaskUnresolvedWork', id='an-unknown-operation-still-refuses'),
    pytest.param(_still_running, 'TaskAccountingActive', id='an-active-run-still-refuses'),
])
def test_only_a_terminal_runs_model_hold_is_counted_anything_else_unsettled_still_refuses_the_claim(
        brain_api_db, brain_client, tmp_path, attack, refusal):
    """Beside the timed-out model hold, the first run's tree holds one more thing: the critic host's claim is refused by its class
    and nothing is written (no new claim)."""
    settings, client, products, wid, model = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        from agentogami.hosts import task_accounting
        from agentogami.hosts.quality_critic_run import CRITIC_INPUT
        from agentogami.hosts.task_starter import CRITIC_HOST
        async with _serve(settings, client, products, model) as (api, kernel):
            owner, task_id, first = await _timed_out_writer(settings, client, products, wid, model, api, kernel)
            await attack(kernel, first)
            before = await _claims(kernel, task_id)
            with pytest.raises(getattr(task_accounting, refusal)):
                await kernel.runtime.default._task_starts.continue_task(owner, task_id, CRITIC_INPUT, _writer_key(),
                                                                        critic_host=CRITIC_HOST)
            assert await _claims(kernel, task_id) == before, 'no claim written'
    run_async(scenario())


@pytest.mark.postgres
def test_an_unknown_operation_after_the_claim_still_refuses_its_admission(brain_api_db, brain_client, tmp_path):
    """The admission's own proof keeps the same narrow rule: a claim written while only the model hold was unsettled is not
    admitted once an operation of the tree is unknown."""
    settings, client, products, wid, model = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        from agentogami.hosts.task_accounting import TaskUnresolvedWork
        from agentogami.hosts.quality_critic_run import CRITIC_INPUT
        from agentogami.hosts.task_starter import CRITIC_HOST
        async with _serve(settings, client, products, model) as (api, kernel):
            owner, task_id, first = await _timed_out_writer(settings, client, products, wid, model, api, kernel)
            claim = await kernel.runtime.default._task_starts.continue_task(owner, task_id, CRITIC_INPUT, _writer_key(),
                                                                            critic_host=CRITIC_HOST)
            await _unknown_operation(kernel, first)
            with pytest.raises(TaskUnresolvedWork):
                await kernel.runtime._start_task(claim)
    run_async(scenario())


@pytest.mark.postgres
def test_the_held_bound_counts_against_the_tasks_cap_so_a_task_it_fills_is_refused_for_the_cap(
        brain_api_db, brain_client, tmp_path):
    """The task's spend limit is exactly the earlier run's settled plus held cost: settled alone is below it, so only a rule that
    counts the hold at its bound refuses. The refusal is the cap's own ("task total allowance ended", the task paused for limits),
    not the accounting's."""
    settings, client, products, wid, model = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        from agentogami.hosts.quality_critic_run import CRITIC_INPUT
        from agentogami.hosts.task_accounting import TaskUnresolvedWork
        from agentogami.hosts.task_schema import tasks
        from agentogami.hosts.task_starter import CRITIC_HOST
        async with _serve(settings, client, products, model) as (api, kernel):
            owner, task_id, first = await _timed_out_writer(settings, client, products, wid, model, api, kernel)
            settled, held = await _ledger(kernel, first)
            async with kernel.host.engine.begin() as conn:
                await conn.execute(update(tasks).where(tasks.c.task_id == task_id).values(spend_limit=settled + held))
            before = await _claims(kernel, task_id)
            with pytest.raises(GuardViolation, match='task total allowance ended') as refused:
                await kernel.runtime.default._task_starts.continue_task(owner, task_id, CRITIC_INPUT, _writer_key(),
                                                                        critic_host=CRITIC_HOST)
            assert not isinstance(refused.value, TaskUnresolvedWork)
            assert await _claims(kernel, task_id) == before
            async with kernel.host.engine.connect() as conn:
                state = (await conn.execute(select(tasks.c.state, tasks.c.waiting_reason).where(
                    tasks.c.task_id == task_id))).one()
            assert tuple(state) == ('paused', 'limits')
    run_async(scenario())


@pytest.mark.postgres
def test_a_plain_continuation_of_the_improvement_task_counts_the_gateways_final_hold(brain_api_db, brain_client, tmp_path):
    """The owner's own continuation of the same task (no `critic:` key) counts the writer's timed-out hold too, because the
    gateway recorded it as final (`attempt.unsettled`); under alone it was refused. Its claim is written as it would be without
    the hold, and the hold stays held at its bound (tests/hosts/test_d718_task_held_model_hold.py has the attacks)."""
    settings, client, products, wid, model = _flow(brain_api_db, brain_client, tmp_path)

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            owner, task_id, first = await _timed_out_writer(settings, client, products, wid, model, api, kernel)
            settled, held = await _ledger(kernel, first)
            before = await _claims(kernel, task_id)
            claim = await kernel.runtime.default._task_starts.continue_task(owner, task_id, 'Go on.', 'person-' + uuid4().hex)
            assert await _claims(kernel, task_id) == [*before, claim.seq]
            assert await _ledger(kernel, first) == (settled, held), 'never released'
    run_async(scenario())
