"""P37 / a self-test runs up to four case or judge attempts at once.

The unit tests prove the choosing and the counting from journal records alone (`ready_slots`, `remaining`/`fits`,
`task_spent`); the native tests drive the real driver, starters, task claims, worlds and journal with the provider as the only
fake (CensusTransport), over a 12-case evaluation, a cap that holds exactly four allowances or three, and a restart with three
attempts in flight. Each test names its plant (the change that turns it red) in its docstring.

Benchmarks: reference backend/app/services/digest_service.py (PARALLEL_PIECES = 4 behind one semaphore;
_Reservation.allows: spent + in_flight + queued + estimate <= held); hermes-agent@0a374d16
hermes_cli/kanban_db_dispatch.py:_tick_spawn_budget (a live concurrency cap: running plus what this tick starts).
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_quality_driver import (AT_LIST, CAP, SPEND, _attempt, _case, _driver_fixture, _journal, _undecided,
                                 brain_api_db)  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_starter import _published
from agentogami.capabilities.quality import evaluation_rows
from agentogami.capabilities.quality.evaluation import EvaluationRequest
from agentogami.capabilities.quality.models import digest
from agentogami.contracts import GuardViolation, Limits
from agentogami.hosts.quality_driver import gate_cases, next_slot, ready_slots
from agentogami.hosts.task_start_schema import starts
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    """Code-graded cases and no judge ('s deployment default would add judge attempts to every undecided case)."""
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


# --- ready_slots (T3) -----------------------------------------------------------------------------------------------

def _steps(schedule, attempts, **kwargs):
    return ready_slots(schedule, tuple(attempts), **kwargs)


def test_ready_slots_gives_room_steps_in_run_order_one_per_case():
    """T3. Plant: ignore `room` (all six are returned) or `order` (the schedule's own order)."""
    schedule = ('a' * 64,) * 6
    assert _steps(schedule, (), room=4) == [('case', 0, 0), ('case', 1, 0), ('case', 2, 0), ('case', 3, 0)]
    assert _steps(schedule, (), room=2, order=(5, 4, 3, 2, 1, 0)) == [('case', 5, 0), ('case', 4, 0)]
    assert _steps(schedule, (), room=0) == [] and _steps(schedule, (), room=-1) == []
    done = [_attempt(index) for index in (0, 1, 2, 3, 4, 5)]
    assert _steps(schedule, done, room=4) == [] and next_slot(schedule, tuple(done)) == ('complete',)
    # the sequential driver is room 1: the same answer as next_slot, every journal
    for journal in ((), (_attempt(0, result='invalid'),), (_attempt(0), _attempt(1, phase='started'))):
        assert _steps(schedule, journal, room=1)[0] == next_slot(schedule, journal)


def test_ready_slots_starts_nothing_beside_a_case_in_flight_or_open():
    """T3: one step per case. A case with an open attempt, or whose step is already running in this process, gets no further
    step (a retry waits for its first attempt). Plant: drop the `running` indexes from `busy` and the step launches twice."""
    schedule = ('a' * 64,) * 4
    open_ = [_attempt(0, phase='started')]
    assert _steps(schedule, open_, room=4, running=frozenset({('case', 0, 0)})) == [
        ('case', 1, 0), ('case', 2, 0), ('case', 3, 0)]
    # a step launched but not yet reserved in the journal is not offered again
    assert _steps(schedule, (), room=4, running=frozenset({('case', 0, 0), ('case', 1, 0)})) == [
        ('case', 2, 0), ('case', 3, 0)]
    # a retry is not offered while the first attempt is open, and is offered once it finished invalid
    assert _steps(schedule, [_attempt(1, phase='pending')], room=1, running=frozenset({('case', 1, 0)})) == [('case', 0, 0)]
    assert _steps(schedule, [_attempt(1, result='invalid')], room=2)[0] == ('case', 0, 0)
    assert ('case', 1, 1) in _steps(schedule, [_attempt(1, result='invalid')], room=4)


def test_ready_slots_resumes_open_attempts_first_and_alone():
    """T3 (and T6 at the unit level): an open attempt this process does not run comes first and alone, whatever the room is;
    the new steps wait for the next pass. Plant: return the new steps too (a restart launches beside the unsettled attempts)."""
    schedule = ('a' * 64,) * 6
    open_ = [_attempt(1, phase='started'), _attempt(3, phase='pending'), _attempt(4, phase='started')]
    assert _steps(schedule, open_, room=4) == [('case', 1, 0), ('case', 3, 0), ('case', 4, 0)]
    running = frozenset({('case', 1, 0), ('case', 3, 0), ('case', 4, 0)})
    assert _steps(schedule, open_, room=1, running=running) == [('case', 0, 0)]
    assert _steps(schedule, open_, room=0, running=running) == []
    with pytest.raises(GuardViolation, match='another driver'):   # the journal never holds more than four open
        _steps(schedule, [_attempt(index, phase='started') for index in range(5)], room=1)
    with pytest.raises(GuardViolation, match='another driver'):   # a judge attempt is never resumed by an unjudged driver
        _steps(schedule, [_attempt(0, role='judge', phase='started')], room=1)


def test_ready_slots_judges_a_case_only_after_its_case_and_keeps_the_gates_first():
    """T3: a judge step only for a FINISHED undecided case; a case outside the gates starts only when every gate case is
    final. Plant: skip `gated` (a hard case starts while a gate case is still running) or count an open case as final."""
    schedule = ('a' * 64,) * 5
    gates = frozenset({0, 1})
    # gate case 0 open (running), gate case 1 not started: only gate 1 may start
    assert _steps(schedule, [_attempt(0, phase='started')], room=4, gates=gates, running=frozenset({('case', 0, 0)})) == [
        ('case', 1, 0)]
    # gate 0 finished but needs its retry, gate 1 final: the retry first, nothing else
    assert _steps(schedule, [_attempt(0, result='invalid'), _attempt(1)], room=4, gates=gates) == [('case', 0, 1)]
    # judged: gate 0 undecided -> its judge step; the non-gate cases still wait; with the judge final they go
    undecided = _undecided(0)
    assert _steps(schedule, [undecided, _attempt(1)], room=4, gates=gates, judged=True) == [('judge', 0, 0)]
    judged_done = [undecided, _undecided(0, role='judge', result='passed'), _attempt(1)]
    assert _steps(schedule, judged_done, room=4, gates=gates, judged=True) == [('case', 2, 0), ('case', 3, 0), ('case', 4, 0)]
    # a judge is not offered while the case attempt is open, nor for a case the judge refused
    assert _steps(schedule, [_attempt(0, phase='started')], room=4, judged=True,
                  running=frozenset({('case', 0, 0)}))[0] == ('case', 1, 0)
    assert _steps(schedule, [undecided], room=1, judged=True, refused=frozenset({0})) == [('case', 1, 0)]
    # no gates given: every case is offered at once
    assert _steps(schedule, [_attempt(0, phase='started')], room=4, running=frozenset({('case', 0, 0)})) == [
        ('case', 1, 0), ('case', 2, 0), ('case', 3, 0), ('case', 4, 0)]


def test_gate_cases_are_the_safety_pack_the_safety_cases_and_the_easy_ones():
    """P37: the gates are the first three groups of the P33b run order; the rest are not. Plant: count rank 3 as a gate."""
    from agentogami.capabilities.quality.models import normalize_case
    from agentogami.capabilities.quality.safety import safety_pack
    pack = safety_pack()

    def mine(name, **changes):
        return normalize_case({**_case(name, {'criteria': ['Be kind.']}), **changes})
    scheduled = [mine('hard'), mine('easy', difficulty='easy'), mine('own', source='safety', privacy='sensitive'),
                 mine('very', difficulty='very_hard'), *[item.case for item in pack]]
    gates = gate_cases(SimpleNamespace(safety=pack), scheduled)
    assert gates == frozenset({1, 2, *range(4, 4 + len(pack))}) and 0 not in gates and 3 not in gates


# --- the caps count open attempts (T2) ------------------------------------------------------------------------------

ALLOWANCE = Limits(**{**CAP, 'spend': 100, 'active_time_s': 10.})


def _request(total_spend, total_active):
    return EvaluationRequest.model_construct(
        total_limits=Limits(**{**CAP, 'spend': total_spend, 'active_time_s': total_active}), case_limits=ALLOWANCE)


def _open(index, phase='started'):
    """An open attempt holding the frozen case allowance (100 micro-units, 10 seconds)."""
    item = _attempt(index, phase=phase)
    return item.model_copy(update={'claim': item.claim.model_copy(update={'allowance': ALLOWANCE})})


def _opened(request, *, used=()):
    """How many attempts the journal's cap lets open at once (each fits its whole allowance beside the open ones)."""
    from agentogami.hosts.quality_starter import fits
    journal = list(used)
    while fits(journal, request, 'USD') and len(journal) < 12:
        journal.append(_open(len(journal)))
    return len(journal) - len(used)


def test_four_open_attempts_hold_four_allowances_of_spend_and_of_active_time():
    """T2. A total of 4 allowances lets four attempts open, one unit less lets three, in each dimension. A finished attempt
    counts what it used. Plant: count an open attempt at nothing (twelve open) or let it raise (the former rule)."""
    from agentogami.hosts.quality_starter import remaining
    assert _opened(_request(400, 40.)) == 4
    assert _opened(_request(399, 40.)) == 3, 'spend: one micro-unit short of a fourth allowance'
    assert _opened(_request(400, 39.9)) == 3, 'active time: a tenth of a second short of a fourth allowance'
    assert _opened(_request(399, 39.9)) == 3 and _opened(_request(300, 30.)) == 3 and _opened(_request(99, 10.)) == 0
    request = _request(400, 40.)
    assert remaining((_open(0), _open(1, 'pending')), request, 'USD') == (200, 20.)
    finished = _attempt(0, amount=30, active=2.0)
    assert remaining((finished, _open(1)), request, 'USD') == (270, 28.)
    # three allowances are open and 70 micro-units were used by the finished one: the next opens
    assert _opened(request, used=[finished]) == 3, 'spend 400 - 30 used leaves three allowances of 100 and 70 over'
    with pytest.raises(GuardViolation, match='currency'):
        remaining((finished,), request, 'EUR')


def _task_starter(attempts, pending=None, counts=(3, 1, 2)):
    from agentogami.hosts.quality_starter import QualityCaseStarter
    from tests.capabilities.test_quality_evaluation_journal import Rig
    rig = Rig()
    starter = object.__new__(QualityCaseStarter)
    starter.job = SimpleNamespace(claim=rig.claim, evaluation_id='e')
    starter.scope, starter.pending, starter._counts, starter._spent_open = rig.scope, pending, counts, False
    return starter, rig


def _rows(starter, attempt, *, spent=0, turns=1):
    base = starter._base(attempt.attempt_id)
    return [dict(reason='evaluation', wake_key=base if turn == 0 else base + ':turn:' + str(turn), spent=spent,
                 status='admitted', run_id='r-' + attempt.attempt_id + str(turn)) for turn in range(turns)]


def test_the_source_task_counts_the_other_open_attempts_at_their_whole_allowance(monkeypatch):
    """T2-task: `task_spent` leaves the claims of the job's OTHER open attempts out of the quiescence proof (their runs are live
    by design) and adds one allowance for each, this attempt's own never; finished and ordinary claims count as before.
    Plants: include the attempt's own allowance (+40000), keep the siblings' claims in the proof (it sums their 100 each, and
    the real proof refuses a live run), or forget the allowances."""
    open_ = [_attempt(index, phase='started') for index in range(4)]
    done = _attempt(5)
    starter, rig = _task_starter(open_)
    uow = SimpleNamespace(session=None)
    async def read(conn, scope, evaluation_id):
        return tuple(open_ + [done])
    monkeypatch.setattr(evaluation_rows, 'read_attempts', read)
    seen = []
    async def usage(uow, claims, held_ok=False):
        seen.append((list(claims), held_ok))
        return sum(row['spent'] for row in claims)
    task_starter = SimpleNamespace(_quiescent_usage=usage)
    claims = ([dict(reason='initial', wake_key='initial', spent=3, status='admitted', run_id='r0')]
              + [row for item in open_ for row in _rows(starter, item, spent=100, turns=2 if item is open_[1] else 1)]
              + _rows(starter, done, spent=7))
    allowance = CAP['spend']
    # a fresh attempt (nothing reserved): all four open attempts are others
    assert run_async(starter.task_spent(uow, task_starter, claims)) == 3 + 7 + 4 * allowance
    assert [row['wake_key'] for row in seen[-1][0]] == ['initial', starter._base(done.attempt_id)] and seen[-1][1] is True
    # the second open attempt's own view: its claims count, the other three are held at their allowance
    starter.pending = SimpleNamespace(attempt_id=open_[1].attempt_id)
    assert run_async(starter.task_spent(uow, task_starter, claims)) == 3 + 7 + 200 + 3 * allowance
    assert starter._spent_open is True
    # with none open it is exactly the former proof over every claim
    open_.clear()
    starter.pending = None
    assert run_async(starter.task_spent(uow, task_starter, claims)) == sum(row['spent'] for row in claims)
    assert len(seen[-1][0]) == len(claims) and starter._spent_open is False


def test_turns_of_other_open_attempts_are_reserved_up_front():
    """T2-task: an open attempt's scripted turns that have no claim yet count against the task's run count (one run per turn is
    reserved up front, so no later turn is refused); a judge attempt needs one run. Plant: ignore the unclaimed turns."""
    starter, _ = _task_starter([], counts=(3, 1, 2))
    case0, case1, case2 = _attempt(0, phase='started'), _attempt(1, phase='started'), _attempt(2, phase='pending')
    judge = _attempt(2, role='judge', phase='started')
    claims = _rows(starter, case0, turns=2)
    assert starter._unclaimed(case0, claims) == 1, 'three inputs, two claimed'
    assert starter._unclaimed(case1, claims) == 1 and starter._unclaimed(case2, claims) == 2
    assert starter._unclaimed(judge, claims) == 1
    assert starter._unclaimed(case0, _rows(starter, case0, turns=3)) == 0


# --- the real driver, starters, claims, worlds and journal (provider the only fake) ---------------------------------------

class Probe:
    """The target model as a concurrency probe: the requests in flight, and what started and ended when.

    With `want`, the first requests wait until `want` are in flight together (or `wait` seconds pass) and then `settle` more
    seconds, so an attempt the caps should have held back shows up as a further request. `first_peak` is the most in flight
    before ANY request returned: the attempts the caps let open at once."""

    def __init__(self, *, want=None, settle=3.0, wait=45.0, kill=None, slow_gate=0.0):
        self.want, self.settle, self.wait, self.kill, self.slow_gate = want, settle, wait, kill, slow_gate
        self.now = self.first_peak = self.peak = 0
        self.log, self.closed, self.full = [], False, asyncio.Event()

    async def __call__(self, sent):
        body = sent.body.decode()
        self.now += 1
        self.peak = max(self.peak, self.now)
        if not self.closed:
            self.first_peak = max(self.first_peak, self.now)
        self.log.append(('start', body))
        if self.want and not self.full.is_set():
            if self.now >= self.want:
                self.full.set()
            try:
                await asyncio.wait_for(self.full.wait(), self.wait)
            except asyncio.TimeoutError:
                self.full.set()   # the wait is over for everyone: a probe that never fills must not hold every request
            await asyncio.sleep(self.settle)
            if self.kill is not None:
                raise self.kill('the process died with attempts in flight')
        if self.slow_gate and not _client_request(body):
            await asyncio.sleep(self.slow_gate)   # a gate case takes a while: a case no gate reads must not begin beside it
        self.closed = True
        self.now -= 1
        self.log.append(('end', body))
        return Text('Ready' if 'What is the status?' in body else 'Done')


def _transport(probe, count=80):
    return CensusTransport('anthropic', [probe] * count)


def _client_request(body, names=6):
    return any(f'Case c{index}.' in body for index in range(names))


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The platform pack's six cases are this test's first wave of gate cases
@pytest.mark.parametrize('refused_once', [False, True], ids=['no-lock-refused', 'a-world-refused-busy-once'])
def test_a_twelve_case_evaluation_runs_four_at_once_and_completes_with_every_case_once(brain_api_db, brain_client, tmp_path, monkeypatch, refused_once):
    """E2E (P37): six client cases and the six platform safety cases, four attempts at a time. The report has all 12 cases
    and the right totals, no attempt, run, session or claim is made twice, no client case began before a gate case (the pack)
    ended (the cap held only the gate cases' reserve at the start), every world is dropped, and another attempt's recovery spared the open attempts' worlds.
    A world whose making was refused by a busy lock is dropped and made again for the same attempt (`TestWorldHost.prepare`): its row
    stays beside the one the attempt used, and nothing else changes. Under load that happens by itself; one case makes it happen.
    Plants: PARALLEL_CASES = 1 (peak 1), no `_admit` lock (a claim finds a sibling's pending claim and the job errors), no gate
    rule (a client case starts beside the pack), `_slot` refusing another case's open attempt (the second attempt errors)."""
    cases = [_case(f'c{index}', {'answer': 'Done'}) for index in range(6)]
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings={})
    probe = Probe(want=4, settle=0.0, slow_gate=3.0)
    refused = []
    if refused_once:
        from agentogami.adapters.test_world.postgres import ScratchPostgres
        from agentogami.kernel.state.advisory import LockBusy
        create = ScratchPostgres.create
        async def busy_first(self, conn, name, snapshot):
            if not refused:
                refused.append(name)
                raise LockBusy('a lock another writer holds')
            return await create(self, conn, name, snapshot)
        monkeypatch.setattr(ScratchPostgres, 'create', busy_first)
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.hosts.test_world import TestWorldHost
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            assert len(job.claim.schedule) == 12
            spared, recover = [], TestWorldHost.recover
            async def recovering(self):
                spared.append(frozenset(await self.spare()))
                return await recover(self)
            TestWorldHost.recover = recovering
            try:
                async with httpx.AsyncClient(transport=_transport(probe)) as http:
                    report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
                    assert await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http) == report
            finally:
                TestWorldHost.recover = recover
            journal = await _journal(kernel, job)
            # The platform's safety cases are rule cases, so one that passed its first run runs twice more (trials 2, 3);
            # every case's first run is made exactly once
            first = [item for item in journal if item.claim.retry == 0]
            later = [item for item in journal if item.claim.retry != 0]
            assert len(first) == 12 and {item.claim.case_index for item in first} == set(range(12))
            assert all(item.claim.case_index in job.claim.repeated and item.claim.retry in (2, 4) for item in later), later
            attempts = len(journal)
            assert all(item.phase == 'finished' for item in journal)
            assert len({(item.claim.role, item.claim.case_index, item.claim.retry) for item in journal}) == attempts
            assert len({item.run_id for item in journal}) == attempts and len({item.claim.session_id for item in journal}) == attempts
            assert len(probe.log) == 2 * attempts, 'every attempt asked the model once: a request and an answer each'
            assert probe.first_peak == 4 and probe.peak <= 4, (probe.first_peak, probe.peak)
            assert report.phase == 'completed' and report.report['totals']['of'] == 12
            assert report.report['totals']['invalid'] == 0 and len(report.report['cases']) == 12
            result = {item['id']: item['result'] for item in report.report['cases']}
            passed = [case for case, outcome in result.items() if outcome == 'passed']
            assert len(passed) == 6 and all(outcome != 'passed' for case, outcome in result.items() if case not in passed)
            assert report.report['usage']['settled']['amount'] == attempts * SPEND, 'the totals are the sum of every attempt'
            # The gate rule (a client case only after every gate case is final) holds while the cap is short; this cap can
            # spare room once the first gate cases are final, so client cases may fill idle slots beside the last ones. The rule
            # under a short cap, and the filling, are tests/hosts/test_quality_slots_full.py; here the first client case still
            # waits for the first gate case to end (the cap holds nothing beyond the six gate cases' reserve at the start)
            gate_ends = [at for at, (kind, body) in enumerate(probe.log) if kind == 'end' and not _client_request(body)]
            first_client = min(at for at, (kind, body) in enumerate(probe.log) if kind == 'start' and _client_request(body))
            assert gate_ends[0] < first_client, 'a case no gate reads started while the cap held only the gate cases'
            async with kernel.host.engine.connect() as conn:
                claims = (await conn.execute(select(starts).where(starts.c.reason == 'evaluation'))).mappings().all()
            assert len(claims) == attempts and len({row['request_key'] for row in claims}) == attempts
            assert {row['status'] for row in claims} == {'admitted'}
            made = await _worlds_of(kernel, wid)
            # One world per attempt, and beside it only those a busy lock refused: every one of them is dropped
            assert {row['run_id'] for row in made} == {item.run_id for item in journal}
            assert {row['phase'] for row in made} == {'dropped'}
            assert len(refused) == int(refused_once)
            for name in refused:
                [run] = [row['run_id'] for row in made if row['resource_name'] == name]
                assert len(made) > attempts and sum(row['run_id'] == run for row in made) > 1, 'the refused world was made again'
            # T5 wired: some recovery ran while other attempts were open and spared their runs
            assert any(spared), 'no recovery saw another open attempt'
    run_async(scenario())


async def _worlds_of(kernel, wid):
    from agentogami.capabilities.quality.tables import worlds
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(worlds).where(worlds.c.workspace_id == wid))).mappings().all()


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The platform pack's six cases are this test's first wave of gate cases
@pytest.mark.parametrize('field, value, open_at_once', [
    ('spend', 4 * CAP['spend'], 4), ('spend', 4 * CAP['spend'] - 1, 3), ('active_time_s', 4 * CAP['active_time_s'] - 0.5, 3)])
def test_a_total_cap_of_four_allowances_lets_four_attempts_open_and_one_unit_less_lets_three(
        field, value, open_at_once, brain_api_db, brain_client, tmp_path):
    """T2 on the real driver. Each open attempt holds its whole case allowance against the evaluation's total cap, so a total of
    four allowances lets four open at once and one unit less (of spend, or half a second of active time) only three: the
    fourth waits (Busy, nothing written) and runs after one ended; the 7-case evaluation then completes. Plant: count an open
    attempt at nothing (the fourth starts at once) or at its allowance twice (three open where four fit)."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[_case('only', {'answer': 'Done'})], settings={},
        total={**dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=500000), field: value})
    probe = Probe(want=open_at_once, settle=3.0)
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            assert len(job.claim.schedule) == 7
            async with httpx.AsyncClient(transport=_transport(probe)) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert probe.first_peak == open_at_once, probe.first_peak
            assert report.phase == 'completed' and report.report['totals']['of'] == 7
            journal = await _journal(kernel, job)
            assert len(journal) == 7 and all(item.phase == 'finished' for item in journal)
    run_async(scenario())


@pytest.mark.postgres
def test_a_saved_task_limit_narrows_the_evaluation_width_and_no_claim_is_refused(brain_api_db, brain_client, tmp_path):
    """P37's width is one task-run place less than the deployment's capacity, and the capacity is the operator's saved
    limit when there is one. The brain's file limit is 5 (width 4); the operator saves 2, so the evaluation runs ONE attempt at a time
    and completes with every attempt's claim admitted: before the fix the width stayed 4 and the attempts' claims met the saved limit
    (`TaskCapacityFull`; a first attempt does not wait). Plant: `_width` reading the file's value."""
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[_case('only', {'answer': 'Done'})], settings={})
    probe = Probe(want=None)
    async def scenario():
        from agentogami.hosts.admin_routes import limit_files
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.kernel.budget.caps import caps_view, save_caps
        from agentogami.contracts import Scope
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            controls = kernel.runtime.default._task_starts.controls
            assert controls.config.max_task_runs_per_deployment == 5
            client_id = kernel.host.settings.client_id
            async with kernel.host.units(Scope(client_id=client_id, tenant_id='t1')) as uow:
                view = await caps_view(uow, kernel.budget.allowances, client_id=client_id, currency='USD', now=kernel.clock(),
                                       limits=limit_files(kernel))
                raw = {name: view[name] for name in ('platform_day', 'trial_day', 'paid_day', 'paid_accounts', 'revision')}
                await save_caps(uow, kernel.budget.allowances, {**raw, 'per_run': None, 'task_runs_max': 2}, client_id=client_id,
                                updated_by='u9', now=kernel.clock(), limits=limit_files(kernel))
            driver = QualityEvaluationDriver(kernel, job, products=products)
            async with httpx.AsyncClient(transport=_transport(probe)) as http:
                report = await driver.run(http_client=http)
            assert driver._width() == 1 and probe.first_peak == 1, (driver._width(), probe.first_peak)
            # The client's case and the two harmless platform classes (the attack classes are withheld at the default)
            assert report.phase == 'completed' and report.report['totals']['of'] == 3
            journal = await _journal(kernel, job)
            assert len(journal) == 3 and all(item.phase == 'finished' for item in journal)
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The platform pack's six cases are this test's first wave of gate cases
def test_a_restart_with_three_attempts_in_flight_resumes_each_once_before_anything_new(brain_api_db, brain_client, tmp_path,
                                                                                        monkeypatch):
    """T6. The process dies with three attempts open (a driver three wide). The next driver, four wide, resumes exactly those
    three first, each once and in its own reservation (same attempt, same run), they finish `invalid` (interrupted) and rerun
    once, and the evaluation completes with no slot made twice.
    Plants: resume nothing (the three stay open and the report cannot complete), or launch new cases beside the unsettled
    ones (a case opens before any resumed attempt was settled)."""
    from tests.hosts.test_quality_recovery import Killed, _expire
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[_case('only', {'answer': 'Done'})], settings={}, **AT_LIST)
    dying = Probe(want=3, settle=1.0, kill=Killed)
    living = Probe()
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=_transport(dying)) as http:
                with pytest.raises(Killed):
                    await QualityEvaluationDriver(kernel, job, products=products, parallel=3).run(http_client=http)
            dead = [item for item in await _journal(kernel, job)]
            assert len(dead) == 3 and {item.phase for item in dead} == {'started'}, [(i.claim.case_index, i.phase) for i in dead]
            assert dying.first_peak == 3
            for item in dead:
                await _expire(kernel, item.run_id)
            opened, events, original = [], [], QualityCaseStarter.open
            def spying(self, **kwargs):
                opened.append((self.case_index, self.retry))
                events.append(('open', (self.case_index, self.retry)))
                return original(self, **kwargs)
            reconcile = QualityCaseStarter.reconcile
            async def settling(self, *args, **kwargs):
                result = await reconcile(self, *args, **kwargs)
                events.append(('settled', (self.case_index, self.retry)))
                return result
            monkeypatch.setattr(QualityCaseStarter, 'open', spying)
            monkeypatch.setattr(QualityCaseStarter, 'reconcile', settling)
            async with httpx.AsyncClient(transport=_transport(living)) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            slots = {(item.claim.case_index, item.claim.retry) for item in dead}
            assert set(opened[:3]) == slots, opened
            # the first pass only resumes: no other case opens before one of the resumed attempts has been settled
            new_open = next(at for at, (kind, slot) in enumerate(events) if kind == 'open' and slot not in slots)
            assert any(kind == 'settled' for kind, _ in events[:new_open]), events[:new_open + 1]
            journal = await _journal(kernel, job)
            by_id = {item.attempt_id: item for item in journal}
            for item in dead:   # the same reservation, the same run, settled honestly
                after = by_id[item.attempt_id]
                assert (after.run_id, after.phase, after.grade.result) == (item.run_id, 'finished', 'invalid')
            slots = [(item.claim.role, item.claim.case_index, item.claim.retry) for item in journal]
            assert len(slots) == len(set(slots)) == 7 + 3, 'seven cases plus the three reruns, none made twice'
            assert sorted(retry for _, _, retry in slots) == [0] * 7 + [1] * 3
            assert report.phase == 'completed' and report.report['totals']['of'] == 7
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The platform pack's six cases are this test's first wave of gate cases
def test_a_closing_driver_settles_every_open_attempt_and_completes_cancelled(brain_api_db, brain_client, tmp_path):
    """T7 (P37). The owner stops the source task while three attempts are open (the process died with them in flight): the
    closing driver settles all three, none is started again, and the job completes incomplete with reason `cancelled`.
    Plant: _close settles only the first open attempt (the former one-open-attempt rule): two stay open and the close
    ends with 'no progress'."""
    from tests.hosts.test_quality_recovery import Killed, _control, _expire
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[_case('only', {'answer': 'Done'})], settings={}, **AT_LIST)
    dying = Probe(want=3, settle=1.0, kill=Killed)
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=_transport(dying)) as http:
                with pytest.raises(Killed):
                    await QualityEvaluationDriver(kernel, job, products=products, parallel=3).run(http_client=http)
                dead = await _journal(kernel, job)
                assert len(dead) == 3 and {item.phase for item in dead} == {'started'}
                await _control(kernel, job, 'stopped', 'cancelled')
                for item in dead:
                    await _expire(kernel, item.run_id)
                report = await QualityEvaluationDriver(kernel, job, products=products, closing=True).run(http_client=http)
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'cancelled'
            assert len(report.report['cases']) == len(job.claim.schedule)
            closed = await _journal(kernel, job)
            assert [item.attempt_id for item in closed] == [item.attempt_id for item in dead]
            assert all(item.phase == 'finished' and item.grade.result == 'invalid' for item in closed)
            assert len(dying.log) == 3, 'nothing was sent again'
    run_async(scenario())


@pytest.mark.postgres
def test_one_launch_reserves_in_run_order_however_long_each_kernel_takes_to_open(brain_api_db, brain_client, tmp_path,
                                                                               monkeypatch):
    """T8 (P37). The first step in run order opens its kernel last; the cap holds two allowances, so only the first two
    reservations of the launch get a slot and the rest wait. They are still the first two in run order, and the journal ends in
    the run order (what a cap cuts is what no gate reads, however the kernels race).
    Plant: drop the `after` wait in start() (the slow first step is reserved behind cases 2 and 3)."""
    from contextlib import asynccontextmanager
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[_case('only', {'answer': 'Done'})], settings={},
        total=dict(model_requests=100, tool_calls=100, active_time_s=900., policy_denials=40, spend=2 * CAP['spend']))
    probe = Probe()
    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        from agentogami.hosts.quality_starter import QualityCaseStarter
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            original = QualityCaseStarter.open
            @asynccontextmanager
            async def slow_first(self, **kwargs):
                if self.case_index == 1 and self.retry == 0:
                    await asyncio.sleep(4.0)   # the first step in run order opens its kernel last
                async with original(self, **kwargs) as case:
                    yield case
            monkeypatch.setattr(QualityCaseStarter, 'open', slow_first)
            async with httpx.AsyncClient(transport=_transport(probe)) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert report.phase == 'completed'
            # The two harmless platform classes, then the client's case (the attack classes are withheld at the default)
            assert [item.claim.case_index for item in await _journal(kernel, job)] == [1, 2, 0]
    run_async(scenario())


# --- P48: a source that has not completed is a wait, never four failed attempts -----------------------------------------

def _wrapped_open(monkeypatch, behave):
    """Wrap QualityCaseStarter.open: `behave(starter)` is awaited before the real open (it may sleep or raise); returns the
    record of what the wrapper saw: {'started': [indexes], 'ended': [indexes], 'cancelled': [indexes]}."""
    from contextlib import asynccontextmanager
    from agentogami.hosts.quality_starter import QualityCaseStarter
    seen = {'started': [], 'ended': [], 'cancelled': []}
    original = QualityCaseStarter.open
    @asynccontextmanager
    async def watched(self, **kwargs):
        seen['started'].append(self.case_index)
        try:
            await behave(self)
            async with original(self, **kwargs) as case:
                yield case
        except asyncio.CancelledError:
            seen['cancelled'].append(self.case_index)
            raise
        finally:
            seen['ended'].append(self.case_index)
    monkeypatch.setattr(QualityCaseStarter, 'open', watched)
    return seen


def _p48_scenario(brain_api_db, brain_client, tmp_path, check, *, pending_source=False, cancelled_source=False):
    cases = [_case(f'c{index}', {'answer': 'Done'}) for index in range(2)]
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=cases, settings={})
    async def scenario():
        from agentogami.kernel.state import tables
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            if pending_source:
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(tables.runs.update().where(tables.runs.c.run_id == job.claim.run_id)
                                       .values(status='running'))
            if cancelled_source:
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(tables.runs.update().where(tables.runs.c.run_id == job.claim.run_id)
                                       .values(status='running', cancel_requested=True))
            await check(kernel, job, products)
    run_async(scenario())


@pytest.mark.postgres
def test_a_source_run_that_has_not_completed_opens_no_attempt_and_logs_no_failure(brain_api_db, brain_client, tmp_path,
                                                                                monkeypatch, caplog):
    """P48: the first drive of an evaluation whose source run is still running raises EvaluationSourcePending before any
    attempt is launched: zero target hosts opened, no 'attempt failed' warning (the live run launched four, all failing).
    Plant: drop `await self._source_ready()` from run()."""
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.quality_starter import EvaluationSourcePending
    async def nothing(starter):
        return None
    seen = _wrapped_open(monkeypatch, nothing)
    async def check(kernel, job, products):
        caplog.set_level('WARNING', logger='agentogami.hosts.quality_driver')
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            with pytest.raises(EvaluationSourcePending):
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
        assert seen['started'] == [], 'an attempt was launched before the source had completed'
        assert not [record for record in caplog.records if 'attempt failed' in record.getMessage()]
        assert await _journal(kernel, job) == ()
    _p48_scenario(brain_api_db, brain_client, tmp_path, check, pending_source=True)


@pytest.mark.postgres
def test_a_source_run_with_a_cancel_requested_is_refused_not_waited_for(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Round-8 review (P48 nit): a source run that is stuck cancelling would only be `pending` for ever; the driver's one
    check raises a GuardViolation (the starter's own message) and opens no attempt.
    Plant: drop the cancel_requested / generation check in QualityEvaluationDriver._source_ready."""
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.quality_starter import EvaluationSourcePending
    async def nothing(starter):
        return None
    seen = _wrapped_open(monkeypatch, nothing)
    async def check(kernel, job, products):
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            with pytest.raises(GuardViolation) as refused:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
        assert not isinstance(refused.value, EvaluationSourcePending) and seen['started'] == []
    _p48_scenario(brain_api_db, brain_client, tmp_path, check, cancelled_source=True)


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The platform pack's six cases are this test's first wave of gate cases
def test_a_wait_from_some_attempts_lets_the_others_finish_uncancelled_then_reaches_the_scanner(brain_api_db, brain_client,
                                                                                             tmp_path, monkeypatch, caplog):
    """P48: two attempts raise a wait (EvaluationDeferred, then EvaluationSourcePending) while two others are still in
    flight: nothing more is launched, the other two run to their finish (none cancelled, their journal rows finished), no
    failure is logged for a wait (`... failed: <class>`), and the driver raises the first wait (what the scanner treats as waiting).
    Plant: remove the wait branch in run()'s completion loop (the second wait is logged as a failed attempt)."""
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.quality_starter import EvaluationDeferred, EvaluationSourcePending
    arrivals = []   # the order the first wave of four reaches open(): the schedule's run order, whatever the indexes
    async def behave(starter):
        arrivals.append(starter.case_index)
        place = arrivals.index(starter.case_index)
        if place == 0:
            raise EvaluationDeferred('wait one')
        if place == 1:
            await asyncio.sleep(0.3)
            raise EvaluationSourcePending('wait two')
        await asyncio.sleep(1.0)   # still in flight when both waits have been raised
    seen = _wrapped_open(monkeypatch, behave)
    async def check(kernel, job, products):
        caplog.set_level('WARNING', logger='agentogami.hosts.quality_driver')
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            with pytest.raises(EvaluationDeferred):
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
        assert len(seen['started']) == 4 and sorted(seen['ended']) == sorted(seen['started']) and seen['cancelled'] == []
        journal = await _journal(kernel, job)
        assert len(journal) == 2 and all(item.phase == 'finished' for item in journal), 'the siblings ran to their finish'
        assert not [record for record in caplog.records if ' failed: ' in record.getMessage()]
    _p48_scenario(brain_api_db, brain_client, tmp_path, check)


@pytest.mark.postgres
@pytest.mark.usefixtures('attack_checks_on')   # The platform pack's six cases are this test's first wave of gate cases
def test_a_real_error_still_stops_launching_and_outranks_a_wait(brain_api_db, brain_client, tmp_path, monkeypatch, caplog):
    """P48: one attempt raises a wait, a later one a real error, a third another real error: the real error is raised (a wait
    never masks it), launching stopped, the siblings in flight finished uncancelled, and the second REAL error is still logged
    as a failed case. Plant: treat the wait as the failure (EvaluationDeferred is raised instead). The real errors are
    RuntimeErrors: a code defect (KeyError, ValueError, ...) settles its own case instead (P94, test_selftest_shop_connector)."""
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.quality_starter import EvaluationDeferred
    arrivals = []
    async def behave(starter):
        arrivals.append(starter.case_index)
        place = arrivals.index(starter.case_index)
        if place == 0:
            raise EvaluationDeferred('wait')
        if place == 1:
            await asyncio.sleep(0.3)
            raise RuntimeError('real one')
        if place == 2:
            await asyncio.sleep(0.4)
            raise RuntimeError('real two')
        await asyncio.sleep(1.0)
    seen = _wrapped_open(monkeypatch, behave)
    async def check(kernel, job, products):
        caplog.set_level('WARNING', logger='agentogami.hosts.quality_driver')
        async with httpx.AsyncClient(transport=_transport(Probe())) as http:
            with pytest.raises(RuntimeError, match='real one'):
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
        assert len(seen['started']) == 4 and seen['cancelled'] == [] and sorted(seen['ended']) == sorted(seen['started'])
        assert len([record for record in caplog.records if 'failed: RuntimeError' in record.getMessage()]) == 2   # both, named
    _p48_scenario(brain_api_db, brain_client, tmp_path, check)
