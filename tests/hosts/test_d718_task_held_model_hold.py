"""An ordinary task whose run ended while a model request was cut by a read timeout continues: the request's hold,
which the gateway recorded as final (`attempt.unsettled`, its settle's last word: no settlement follows), is spend at its whole
bound on the task's next claim and its admission. A model hold with no such record (a request that may still be streaming) and
everything else unsettled still refuse, by class.

The real flow: a task made by the real `create_task` tool, its first claim and admission, its run executed through the real gateway,
whose provider stream stalls after its first delta until the client's read timeout ends it (`Cut(read_timeout=True)`, only the
provider's bytes are scripted). The run ends and its reservation stays `held`. The next claim is a person's plain continuation of
the same task (`continue_task`), then its admission (`_start_task`). The attacks change one thing of the first run's tree each: a
non-model hold (a tool's or a child's allowance), an operation whose outcome is unknown (I7) before the claim and before its
admission, a run still going, a missing root ledger, and a cap the hold reaches; then a model hold with no final record (a request
that may still be streaming) and its late settlement above its bound, a crash before the gateway's record, and the record's one
writer. Postgres, offline.
"""
import ast
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, insert, select, update

from agentogami.contracts import Cost, EventType, GuardViolation
from agentogami.hosts import task_accounting
from agentogami.hosts.task_schema import tasks as task_table
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from agentogami.testing.census import CensusTransport
from agentogami.testing.census.models import Cut
from tests.hosts.test_task_control_routes import _claims, _hold_on, _new_task, _run, _task_harness

pytestmark = pytest.mark.postgres

LIMITS = {'spend': 1_000_000, 'max_runs': 3}


async def _timed_out_task(kernel, harness, key, *, limits=LIMITS):
    """A task whose first run ended with its model request cut by a read timeout: (task row, the first run row)."""
    task = await _new_task(harness, kernel, key, limits=limits)
    claim = await kernel.runtime._task_starts.claim(harness.principal, task['task_id'])
    run_id = await kernel.runtime._start_task(claim)
    # every request stalls after its first delta: the gateway's own retry of the cut stream (P42) too
    harness._transports[run_id] = CensusTransport('anthropic', [Cut('Working on the report', after_deltas=1, read_timeout=True)] * 3)
    with pytest.raises(httpx.ReadTimeout):   # the worker's own error; the run is recorded as ended
        await tasks.execute(harness, kernel, run_id)
    run = await _run(kernel, run_id)
    async with kernel.host.engine.connect() as conn:
        holds = (await conn.execute(select(tables.reservations).where(
            tables.reservations.c.run_id == run_id))).mappings().all()
    assert run['status'] in task_accounting.TERMINAL, run['status']
    assert holds and {row['status'] for row in holds} == {'held'}, holds
    assert {row['purpose'] for row in holds} <= {'main', 'retry'}, 'model holds only'
    async with kernel.host.engine.connect() as conn:
        final = set((await conn.execute(select(tables.outbox_events.c.attempt_id).where(
            tables.outbox_events.c.run_id == run_id,
            tables.outbox_events.c.type == EventType.ATTEMPT_UNSETTLED.value))).scalars())
    assert final == {row['attempt_id'] for row in holds}, 'the gateway recorded each cut attempt as final'
    return task, run


async def _ledger(kernel, run):
    async with kernel.host.engine.connect() as conn:
        row = (await conn.execute(select(tables.budget_scopes).where(tables.budget_scopes.c.kind == 'root_run',
            tables.budget_scopes.c.key == run['root_run_id'], tables.budget_scopes.c.period == 'run'))).mappings().one()
    return row['settled'], row['held']


def _continue(kernel, harness, task):
    return kernel.runtime._task_starts.continue_task(harness.principal, task['task_id'], 'Go on with the report.',
                                                     'person-' + uuid4().hex)


def test_an_ordinary_task_whose_run_timed_out_mid_model_call_continues_with_the_hold_counted_at_its_bound(pg_schema):
    """Before the continuation raised TaskUnresolvedWork (the strict proof), so the task was refused for good: the timed-out
    request's cost is unknown and its hold is never released. Now the claim is written and admitted; the hold stays held, and the new
    run's spend allowance is the task's limit less the first run's settled plus held cost (never undercounted)."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, first = await _timed_out_task(kernel, harness, 'timed-out')
        settled, held = await _ledger(kernel, first)
        assert held > 0
        claim = await _continue(kernel, harness, task)
        second = await kernel.runtime._start_task(claim)
        [_, new] = await _claims(kernel, harness, task['task_id'])
        assert (new['status'], new['run_id'], new['reason']) == ('admitted', second, 'input')
        limits = (await _run(kernel, second))['scope']['limits']
        assert limits['spend'] <= LIMITS['spend'] - (settled + held), (limits, settled, held)
        async with kernel.host.engine.connect() as conn:
            kept = (await conn.execute(select(tables.reservations.c.status, tables.reservations.c.held).where(
                tables.reservations.c.run_id == first['run_id']))).all()
        assert {row.status for row in kept} == {'held'} and sum(row.held for row in kept) == held, 'never released'
        assert await _ledger(kernel, first) == (settled, held)

    harness._drive(scenario)


async def _non_model_hold(kernel, harness, run):
    await _hold_on(kernel, harness, run['run_id'], 'tool')


async def _child_hold(kernel, harness, run):
    await _hold_on(kernel, harness, run['run_id'], 'child')


async def _unknown_operation(kernel, harness, run):
    """An operation of the first run whose outcome is unknown (an effect cut mid-flight): I7 keeps it unresolved."""
    async with kernel.host.engine.begin() as conn:
        await conn.execute(insert(tables.operations).values(
            client_id=run['client_id'], tenant_id=run['tenant_id'], op_id=uuid4().hex, run_id=run['run_id'],
            tool_call_id=uuid4().hex, tool='test_scaffold', tool_version='1', effect='execute', args={}, preconditions={},
            description='test_scaffold', digest='d', status='unknown', generation=run['generation'],
            admitted_at=datetime.now(timezone.utc), idempotency_key=uuid4().hex, resource_key='exec:task:t'))


async def _still_running(kernel, harness, run):
    async with kernel.host.engine.begin() as conn:
        await conn.execute(update(tables.runs).where(tables.runs.c.run_id == run['run_id']).values(status='running'))


async def _no_ledger(kernel, harness, run):
    async with kernel.host.engine.begin() as conn:
        await conn.execute(delete(tables.budget_scopes).where(tables.budget_scopes.c.kind == 'root_run',
            tables.budget_scopes.c.key == run['root_run_id'], tables.budget_scopes.c.period == 'run'))


@pytest.mark.parametrize('attack, refusal', [
    pytest.param(_non_model_hold, 'TaskUnresolvedWork', id='a-tool-hold-still-refuses'),
    pytest.param(_child_hold, 'TaskUnresolvedWork', id='a-child-allowance-still-refuses'),
    pytest.param(_unknown_operation, 'TaskUnresolvedWork', id='an-unknown-operation-still-refuses'),
    pytest.param(_still_running, 'TaskAccountingActive', id='an-active-run-still-refuses'),
    pytest.param(_no_ledger, 'TaskAccountingUnavailable', id='a-missing-root-ledger-still-refuses'),
])
def test_only_a_terminal_runs_model_hold_is_counted_anything_else_unsettled_still_refuses_the_claim(pg_schema, attack, refusal):
    """Beside the timed-out model hold, the first run's tree holds one more thing: the continuation is refused by its class and
    nothing is written (no new claim)."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, first = await _timed_out_task(kernel, harness, 'attack')
        await attack(kernel, harness, first)
        before = await _claims(kernel, harness, task['task_id'])
        with pytest.raises(getattr(task_accounting, refusal)):
            await _continue(kernel, harness, task)
        assert await _claims(kernel, harness, task['task_id']) == before, 'no claim written'

    harness._drive(scenario)


def test_an_unknown_operation_after_the_claim_still_refuses_its_admission(pg_schema):
    """The admission's own proof keeps the same narrow rule: a claim written while only the model hold was unsettled is not
    admitted once an operation of the tree is unknown, and no run is admitted for it."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, first = await _timed_out_task(kernel, harness, 'late-unknown')
        claim = await _continue(kernel, harness, task)
        await _unknown_operation(kernel, harness, first)
        with pytest.raises(task_accounting.TaskUnresolvedWork):
            await kernel.runtime._start_task(claim)
        [_, pending] = await _claims(kernel, harness, task['task_id'])
        assert (pending['status'], pending['run_id']) == ('pending', None)

    harness._drive(scenario)


def test_the_held_bound_counts_against_the_tasks_cap_so_a_task_it_fills_is_refused_for_the_cap(pg_schema):
    """The task's spend limit is exactly the first run's settled plus held cost: settled alone is below it, so only a rule that
    counts the hold at its bound refuses. The refusal is the cap's own ("task total allowance ended", the task paused for limits),
    not the accounting's."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, first = await _timed_out_task(kernel, harness, 'cap')
        settled, held = await _ledger(kernel, first)
        assert settled < settled + held
        async with kernel.host.engine.begin() as conn:
            await conn.execute(update(task_table).where(task_table.c.task_id == task['task_id']).values(
                spend_limit=settled + held))
        before = await _claims(kernel, harness, task['task_id'])
        with pytest.raises(GuardViolation, match='task total allowance ended') as refused:
            await _continue(kernel, harness, task)
        assert not isinstance(refused.value, task_accounting.TaskUnresolvedWork)
        assert await _claims(kernel, harness, task['task_id']) == before
        async with kernel.host.engine.connect() as conn:
            state = (await conn.execute(select(task_table.c.state, task_table.c.waiting_reason).where(
                task_table.c.task_id == task['task_id']))).one()
        assert tuple(state) == ('paused', 'limits')

    harness._drive(scenario)


def test_a_schedules_occurrence_reads_the_hold_as_spent_at_its_bound(pg_schema):
    """The scheduler's usage read (`trigger_lock`, before it writes an occurrence's claim) follows the same rule: the timed-out
    request's hold is spend at its bound, not a refusal; beside a tool's hold it still refuses."""
    from agentogami.contracts import PrincipalKind
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, first = await _timed_out_task(kernel, harness, 'schedule')
        settled, held = await _ledger(kernel, first)
        starter = kernel.runtime._task_starts
        trigger = harness.principal.model_copy(update={'kind': PrincipalKind.TRIGGER})
        async with kernel.runtime._units(scope_of(trigger)) as uow:
            _, _, spent = await starter.trigger_lock(uow, task['task_id'], trigger)
        assert spent == settled + held
        await _non_model_hold(kernel, harness, first)
        async with kernel.runtime._units(scope_of(trigger)) as uow:
            with pytest.raises(task_accounting.TaskUnresolvedWork):
                await starter.trigger_lock(uow, task['task_id'], trigger)

    harness._drive(scenario)


async def _in_flight_hold(kernel, harness, run, bound=40_000):
    """A MAIN reservation of the run with no final record: what a request still streaming leaves when its run was cancelled or
    its lease recovered (the gateway has not settled it yet). Returns its attempt id."""
    async with kernel.host.engine.begin() as conn:
        ledger = (await conn.execute(select(tables.budget_scopes).where(tables.budget_scopes.c.kind == 'root_run',
            tables.budget_scopes.c.key == run['root_run_id'], tables.budget_scopes.c.period == 'run'))).mappings().one()
        attempt = uuid4().hex
        await conn.execute(insert(tables.reservations).values(
            client_id=run['client_id'], tenant_id=run['tenant_id'], attempt_id=attempt, run_id=run['run_id'],
            root_run_id=run['root_run_id'], segment_id=uuid4().hex, generation=run['generation'], purpose='main', role='main',
            model='m', currency=ledger['currency'], bound=bound, held=bound, actual=None,
            scopes=[{'kind': 'root_run', 'key': run['root_run_id'], 'period': 'run'}], status='held'))
        await conn.execute(update(tables.budget_scopes).where(tables.budget_scopes.c.kind == 'root_run',
            tables.budget_scopes.c.key == run['root_run_id'], tables.budget_scopes.c.period == 'run').values(
            held=ledger['held'] + bound))
    return attempt


def test_a_model_hold_with_no_final_record_refuses_until_its_late_settlement_lands_and_then_counts_in_full(pg_schema):
    """The pinned rule of `test_task_successor_waits_for_immutable_accounting`, on this task: a request that may still be streaming
    can settle above its bound, so its hold refuses the continuation; once its late settlement lands (here above the bound), the
    continuation is admitted and its allowance is the task's limit less the actual, never less the bound."""
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task, first = await _timed_out_task(kernel, harness, 'in-flight')
        attempt = await _in_flight_hold(kernel, harness, first, bound=40_000)
        before = await _claims(kernel, harness, task['task_id'])
        with pytest.raises(task_accounting.TaskUnresolvedWork):
            await _continue(kernel, harness, task)
        assert await _claims(kernel, harness, task['task_id']) == before, 'no claim written'
        async with kernel.runtime._units(scope_of(harness.principal)) as uow:   # the late settlement, above the 40_000 bound
            await kernel.runtime._budget.settle(uow, attempt, Cost(amount=90_000, currency='USD'))
        settled, held = await _ledger(kernel, first)
        claim = await _continue(kernel, harness, task)
        second = await kernel.runtime._start_task(claim)
        limits = (await _run(kernel, second))['scope']['limits']
        assert limits['spend'] <= LIMITS['spend'] - (settled + held), (limits, settled, held)
        assert settled >= 90_000, 'the late actual above the bound is counted whole'

    harness._drive(scenario)


def test_a_crash_before_the_gateways_final_record_leaves_the_hold_unproved_and_the_continuation_refused(pg_schema, monkeypatch):
    """The record is written in the settle's own unit: if that unit never commits (the process dies, the store is lost), the hold
    stays with no record, and the strict refusal stays with it."""
    from agentogami.contracts import StateUnavailable
    from agentogami.kernel.budget.brake import Budget
    original = Budget.settle

    async def lost(self, uow, attempt_id, actual, **kwargs):
        if kwargs.get('final'):
            raise StateUnavailable('scripted: the settle unit was lost before it committed')
        return await original(self, uow, attempt_id, actual, **kwargs)
    monkeypatch.setattr(Budget, 'settle', lost)
    harness = _task_harness(pg_schema)

    async def scenario(kernel):
        task = await _new_task(harness, kernel, 'crash', limits=LIMITS)
        claim = await kernel.runtime._task_starts.claim(harness.principal, task['task_id'])
        run_id = await kernel.runtime._start_task(claim)
        harness._transports[run_id] = CensusTransport('anthropic', [Cut('Working', after_deltas=1, read_timeout=True)] * 3)
        with pytest.raises(httpx.ReadTimeout):
            await tasks.execute(harness, kernel, run_id)
        async with kernel.host.engine.connect() as conn:
            holds = (await conn.execute(select(tables.reservations.c.status).where(
                tables.reservations.c.run_id == run_id))).scalars().all()
            final = (await conn.execute(select(tables.outbox_events.c.event_id).where(
                tables.outbox_events.c.run_id == run_id,
                tables.outbox_events.c.type == EventType.ATTEMPT_UNSETTLED.value))).all()
        assert holds and set(holds) == {'held'} and final == []
        before = await _claims(kernel, harness, task['task_id'])
        with pytest.raises(task_accounting.TaskUnresolvedWork):
            await _continue(kernel, harness, task)
        assert await _claims(kernel, harness, task['task_id']) == before

    harness._drive(scenario)


ROOT = Path(__file__).resolve().parents[2]


def _python_files():
    for top in ('agentogami', 'clients'):
        yield from (path for path in (ROOT / top).rglob('*.py') if '/testing/' not in path.as_posix())


def test_only_the_gateways_settle_can_mark_a_hold_final():
    """The final record has one writer path: `Budget.settle(final=True)`, which only the model gateway's `_settle` passes, queues
    `attempt.unsettled`; no other module names the event type to write it, and nothing else passes `final` to a settle. A model or
    a tool has no budget handle (they act only through dispatch), and no host route calls a settle with it: so none can mark a
    hold final."""
    named, finals = set(), set()
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding='utf-8'))
        where = path.relative_to(ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == 'ATTEMPT_UNSETTLED':
                named.add(where)
            if isinstance(node, ast.Constant) and node.value == 'attempt.unsettled':
                named.add(where)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'settle':
                if any(keyword.arg in ('final', None) for keyword in node.keywords):
                    finals.add(where)
            if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == 'final'
                    and isinstance(node.value, ast.Name) and node.value.id == 'extra'):
                finals.add(where)
    # the type is declared (contracts), registered (events) and read (the accounting proof); only the budget writes it
    assert named == {'agentogami/contracts.py', 'agentogami/kernel/events/registry.py', 'agentogami/kernel/budget/brake.py',
                     'agentogami/hosts/task_accounting.py'}, named
    assert 'agentogami/kernel/gateway/model.py' in finals
    callers = finals - {'agentogami/kernel/gateway/model.py'}
    # a settle call that passes keywords through `**` is one the scan cannot read: each must be one that never names `final`
    for where in callers:
        assert "'final'" not in (ROOT / where).read_text(encoding='utf-8') and '"final"' not in (ROOT / where).read_text(
            encoding='utf-8'), where
