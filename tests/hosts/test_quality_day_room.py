"""A self-test fits the day room of the person who runs it (production 2026-12-11).

An unpaid account's self-test of 11 judged cases reported 2 passed and 8 that could not be graded: 6 case runs and 2 judge
runs had ended `limit_reached: budget` while the self-test itself had settled almost nothing. The case runs, the judge runs and
the brain's own turns are admitted against ONE principal day row, the person's (`Budget.scope_keys`: same client, same
principal), and the brake admits an attempt while `settled + held < allowance` on every row and then holds the attempt's whole
request bound. What the person spent earlier that day, plus the holds of the attempts in flight at that moment (the self-test's
four at once and a designer turn), filled the row; the attempt that came next was refused although nothing was used up: its run
ended `limit_reached: budget` and the case became a row the report could not grade.

These tests drive the real driver, starters, judge, brake and journal with the model provider as the only fake. Each names its
plant (the change that turns it red).
"""
import asyncio
from dataclasses import replace
from datetime import timezone

import httpx
import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_client, _who  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import CAP, TOTAL, _case, _driver_fixture, _journal, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_native import judge_pin, verdict
from test_quality_starter import _published
from agentogami.contracts import BudgetScopeKind
from agentogami.hosts.quality_driver import WITHHELD_NOW
from agentogami.kernel.budget.scopes import principal_key
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async
from wiring_harness import edit_yaml

DAY = 2_000_000          # the unpaid person's day allowance, USD 2.00 in micro-units
PER_ANSWER = 800_000     # the build card's per-answer bound, USD 0.80: each case's (and judge's) allowance
SELF_TEST_CAP = 34_110_000
DESIGNER_HOLD = 500_000  # one designer turn's request bound, held while it runs
PRODUCTION_SETTLED = 1_826_000   # what production's person had settled that day before the self-test began
ANSWER = 'Thanks for asking; here is the answer.'
# Production's per-call prices (a model at USD 1 in and USD 5 out per million tokens), so a case's or judge's model call holds a
# bound of about USD 0.047 as production's did (8,192 output tokens at the output price, plus the input at the dearest input price)
PRICES = {'currency': 'USD', 'input': 1_000_000, 'output': 5_000_000, 'cache_read': 100_000, 'cache_write': 1_250_000}
QUESTIONS = [_case(f'q{index}', {'criteria': ['Answers the visitor.']}, kind='question',
                   text=f'Visitor question number {index}?') for index in range(11)]


class Wire:
    """The provider for the target's and the judge's requests: an answer, or a passing verdict. `on_first(sent)`, when given,
    runs inside the first request before it is answered (a designer turn that starts while the first case asks its model).
    `delay`: seconds each answer takes, as a real model's does, so attempts in flight overlap and hold the day row together.
    `read`: the input tokens each reply reports, so its call settles what a real one does (a prompt with the site's pages)."""

    def __init__(self, *, on_first=None, delay=0.0, read=100):
        self.on_first, self.delay, self.read, self.seen, self.now, self.peak = on_first, delay, read, 0, 0, 0

    async def __call__(self, sent):
        body = sent.body.decode()
        self.seen += 1
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            if self.seen == 1 and self.on_first is not None:
                await self.on_first()
            await asyncio.sleep(self.delay)
            if 'untrusted-evaluation' in body:
                return replace(verdict(('passed', f'The answer says "{ANSWER}"'), sent=sent), input_tokens=self.read)
            return Text(ANSWER, input_tokens=self.read)
        finally:
            self.now -= 1


def _unpaid(root):
    def deploy(raw):
        raw.update(budget={'principal_day': {'currency': 'USD', 'amount': DAY}})
        for model in raw['providers']['anthropic']['models'].values():
            model['prices'] = dict(PRICES)
    edit_yaml(root / 'deploy' / 'dev.yaml', deploy)


def _fixture(brain_api_db, tmp_path, brain_client):
    _unpaid(brain_client)
    return _driver_fixture(brain_api_db, tmp_path, brain_client, cases=QUESTIONS, settings=judge_pin, max_runs=80,
        case_cap={**CAP, 'spend': PER_ANSWER, 'model_requests': 10, 'tool_calls': 10},
        total={**TOTAL, 'spend': SELF_TEST_CAP, 'model_requests': 400, 'tool_calls': 400, 'active_time_s': 3600.},
        task_spend=SELF_TEST_CAP + 1)


def _today(kernel):
    return kernel.clock().astimezone(timezone.utc).strftime('%Y-%m-%d')


def _person_row(kernel):
    principal = _who(kernel.spec_ref.client_id)
    rows = tables.budget_scopes
    return (rows.c.client_id == kernel.spec_ref.client_id, rows.c.kind == BudgetScopeKind.PRINCIPAL.value,
            rows.c.key == principal_key(principal.tenant_id, principal.subject_id), rows.c.period == _today(kernel))


async def _row(kernel):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.budget_scopes).where(*_person_row(kernel)))).mappings().one()


async def _set_row(kernel, **values):
    """The person's day row as earlier work that day left it (`settled`) and a designer turn in flight holds it (`held`)."""
    async with kernel.host.engine.begin() as conn:
        await conn.execute(update(tables.budget_scopes).where(*_person_row(kernel)).values(**values))


async def _bounds(kernel, journal):
    """The largest request bound one case attempt and one judge attempt held, from the brake's own reservations."""
    runs = {item.run_id: item.claim.role for item in journal if item.run_id}
    async with kernel.host.engine.connect() as conn:
        held = (await conn.execute(select(tables.reservations.c.run_id, tables.reservations.c.bound).where(
            tables.reservations.c.run_id.in_(list(runs))))).all()
    return {role: max((bound for run, bound in held if runs[run] == role), default=0) for role in ('case', 'judge')}


def _stopped(journal):
    return [item for item in journal if item.grade is not None and 'limit_reached: budget' in ' '.join(item.grade.evidence)]


async def _refused_runs(kernel):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.runs.c.run_id).where(
            tables.runs.c.client_id == kernel.spec_ref.client_id, tables.runs.c.status == 'limit_reached',
            tables.runs.c.limit_reason == 'budget'))).all()


def _designer_turn(shared, *, window=20.0):
    """A designer turn that starts while the first case asks its model: it holds the whole room the person's day row has
    left, and ends (its hold released) once another attempt was refused for budget meanwhile, or after `window` seconds."""
    async def turn():
        kernel = shared['kernel']
        row = await _row(kernel)
        hold = max(0, row['allowance'] - row['settled'] - row['held'])
        rows = tables.budget_scopes
        await _set_row(kernel, held=rows.c.held + hold)
        try:
            for _ in range(int(window * 5)):
                if await _refused_runs(kernel):
                    break
                await asyncio.sleep(0.2)
        finally:
            await _set_row(kernel, held=rows.c.held - hold)
    return turn


async def _drive(kernel, job, products, wire):
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    async with httpx.AsyncClient(transport=CensusTransport('anthropic', [wire] * 160)) as http:
        return await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)


def _graded(report):
    return [item for item in report.report['cases'] if item['result'] in ('passed', 'failed')]


def _not_graded(report):
    """The cases the report could not grade, leaving out the platform's withheld attack cases (never sent to a model)."""
    return [item for item in report.report['cases'] if item['result'] not in ('passed', 'failed')
            and tuple(item['evidence'][:1]) != (WITHHELD_NOW,)]


@pytest.mark.postgres
def test_from_an_empty_day_the_self_test_and_a_designer_turn_fit_the_unpaid_day_room(brain_api_db, brain_client, tmp_path):
    """What did NOT reproduce production: from an empty day, 11 judged cases at the per-answer bound of USD 0.80 beside a
    designer turn's hold on a USD 2.00 day are all admitted and graded. An attempt holds its model call's REQUEST bound on the
    day row (`gateway/pricing.request_bound`: about USD 0.047 at production's prices), not its run's allowance, so the
    per-answer bound alone never fills the day. Plant: hold the case allowance on the day row at admission (cases refused)."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _set_row(kernel, held=tables.budget_scopes.c.held + DESIGNER_HOLD)
            report = await _drive(kernel, job, products, Wire())
            journal = await _journal(kernel, job)
            bounds = await _bounds(kernel, journal)
            # The judge is the deployment's judge role, a model with a smaller output limit here, so its request bound is lower;
            # both stay far below the per-answer allowance of USD 0.80
            assert 40_000 < bounds['case'] < 60_000 and 20_000 < bounds['judge'] < 60_000, bounds
            assert not _stopped(journal) and not await _refused_runs(kernel)
            assert report.phase == 'completed' and len(_graded(report)) >= 11 and not _not_graded(report), _rows(report)
    run_async(scenario())


def _rows(report):
    return [(item['result'], item['evidence'][:1]) for item in report.report['cases']]


@pytest.mark.postgres
def test_production_shape_a_nearly_used_day_still_grades_every_case(brain_api_db, brain_client, tmp_path):
    """Production 2026-12-11, offline: the person's day row of USD 2.00 had settled USD 1.826 before the self-test; each case or
    judge model call holds about USD 0.047. Four attempts at once held about USD 0.19, more than the USD 0.174 left, so the next
    admission was refused (`limit_reached: budget`, no reservation) although the self-test had settled cents, and its case was a
    row the report could not grade. Now the driver starts only what the room holds (here one at a time, then as the attempts'
    real footprint is known), every case is graded, and nothing passes the day's allowance. Plant: `_fit` returning None (the
    old width of four: cases are refused and not graded)."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _set_row(kernel, settled=PRODUCTION_SETTLED, held=0)
            # production's calls took seconds, so its attempts overlapped, and each settled USD 0.001 to 0.010
            wire = Wire(delay=1.5, read=5_000)
            report = await _drive(kernel, job, products, wire)
            row = await _row(kernel)
            assert row['settled'] - PRODUCTION_SETTLED == report.report['usage']['settled']['amount'], 'only the self-test ran'
            assert row['settled'] < DAY and row['held'] == 0
            assert report.phase == 'completed' and len(_graded(report)) >= 11 and not _not_graded(report), _rows(report)
    run_async(scenario())


@pytest.mark.postgres
def test_a_designer_turn_that_fills_the_day_room_mid_test_leaves_no_case_ungraded(brain_api_db, brain_client, tmp_path):
    """While the self-test's attempts are in flight a designer turn holds everything the day row has left: an attempt admitted
    in that window is refused although nothing is used up. The refused try is not a result: it runs once more when room frees
    (the driver's one rerun), and all 11 cases are graded. The refused admission wrote nothing (no reservation of its run).
    Plants: grade a room stop as the run's own stop (a case is not graded), or launch the rerun at once into the held room."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            report = await _drive(kernel, job, products, Wire(on_first=_designer_turn(shared)))
            journal = await _journal(kernel, job)
            refused = {row.run_id for row in await _refused_runs(kernel)}
            assert refused, 'an attempt was refused for budget while the designer turn held the room'
            from agentogami.hosts.quality_evidence import JUDGE_ROOM_RETRY, ROOM_RETRY
            assert any(item.grade is not None and item.grade.evidence[:1] in ((ROOM_RETRY,), (JUDGE_ROOM_RETRY,))
                       for item in journal), 'the refused try is a room stop, run once more'
            async with kernel.host.engine.connect() as conn:
                held = (await conn.execute(select(tables.reservations.c.run_id).where(
                    tables.reservations.c.root_run_id.in_(refused)))).all()
            assert not held, 'a refused admission wrote no reservation'
            assert report.phase == 'completed' and len(_graded(report)) >= 11 and not _not_graded(report), _rows(report)
    run_async(scenario())


@pytest.mark.postgres
def test_a_day_room_that_runs_out_midway_stops_once_and_keeps_the_graded_cases(brain_api_db, brain_client, tmp_path):
    """The person's settled spend reaches the day's allowance during the self-test (a few model calls' cost was left). The next
    admission is refused with nothing of the self-test in flight and the room used by settled spend: the self-test stops once,
    incomplete `day_limit`; the cases it graded stay graded, the others are not graded (never failed), and nothing passes the
    allowance by more than the one call in flight when it was reached. Plants: keep launching after a lone room stop (every
    remaining case is tried and refused), or report the stop as `cap_reached`."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _set_row(kernel, settled=DAY - 3_000, held=0)
            report = await _drive(kernel, job, products, Wire())
            journal = await _journal(kernel, job)
            row = await _row(kernel)
            assert row['held'] == 0 and DAY <= row['settled'] < DAY + 60_000
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'day_limit', _rows(report)
            tried = {item.claim.case_index for item in journal if item.run_id and item.claim.role == 'case'}
            assert len(tried) < 11, 'nothing more started after the stop'
            assert not [item for item in report.report['cases'] if item['result'] == 'failed']
    run_async(scenario())


@pytest.mark.postgres
def test_a_person_at_their_day_limit_gets_no_spend_from_a_self_test_and_one_plain_stop(brain_api_db, brain_client, tmp_path):
    """Attack: the person's settled spend already used today's room. The brake refuses the self-test's attempt (no reservation,
    nothing held or settled: no extra spend by starting a self-test); the self-test tries ONE case, sees nothing of its own
    holding room, and stops once, incomplete `day_limit`, instead of refusing all 11 into a report of ungraded rows. Plants: keep
    launching after a lone room stop (11 case runs), or count holds of others as a used-up room (no stop), or bypass the brake."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            await _set_row(kernel, settled=tables.budget_scopes.c.allowance)
            before = await _row(kernel)
            report = await _drive(kernel, job, products, Wire())
            journal = await _journal(kernel, job)
            after = await _row(kernel)
            assert (after['settled'], after['held']) == (before['settled'], before['held']) == (DAY, 0)
            async with kernel.host.engine.connect() as conn:
                held = (await conn.execute(select(tables.reservations.c.run_id).where(
                    tables.reservations.c.root_run_id.in_([item.run_id for item in journal if item.run_id])))).all()
                stops = (await conn.execute(select(tables.outbox_events.c.payload).where(
                    tables.outbox_events.c.type == 'run.limit_reached',
                    tables.outbox_events.c.run_id.in_([item.run_id for item in journal if item.run_id])))).scalars().all()
            assert not held, 'nothing of the self-test was admitted'
            # the stop names the row that refused: the person's day, not the run's own allowance or the deployment's day
            assert stops and all((stop['limit_reason'], stop.get('limit_scope')) == ('budget', 'principal') for stop in stops), stops
            assert len({item.claim.case_index for item in journal if item.run_id}) == 1, 'one case tried, then the stop'
            assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'day_limit'
            assert not _graded(report)
    run_async(scenario())


def test_a_day_room_smaller_than_one_answer_refuses_the_self_test_before_any_job_with_one_sentence():
    """A self-test is not started into a day room that cannot carry one answer of the built agent (`validation.answer_need`): it
    would only end with cases that are not graded. The refusal is named, says what is left and what one answer needs, that the
    build and going live are not affected (true for an agent already live too), and when the test can run; a room of at least one answer, or no day row, starts it.
    Plants: compare with the case allowance (a fresh USD 2.00 day refuses), or refuse when no day row applies."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.service import QualityRefused
    from agentogami.contracts import Cost
    from agentogami.hosts.quality_evaluation import _BoundEvaluation
    need = Cost(amount=95_000, currency='USD')
    manifest = {'spec': {}}

    def bound(room):
        async def room_of(principal):
            return room
        host = SimpleNamespace(day_room_of=room_of, answer_need=lambda spec: need)
        return SimpleNamespace(host=host)

    import agentogami.hosts.quality_evaluation as module
    real = module.AgentSpec
    module.AgentSpec = SimpleNamespace(model_validate=lambda raw: raw)
    try:
        with pytest.raises(QualityRefused) as refused:
            run_async(_BoundEvaluation._day_room_check(bound((DAY - PRODUCTION_SETTLED - 120_000, False)), None, manifest))
        assert refused.value.code == 'day_limit'
        assert str(refused.value) == ("Today's spending limit is nearly used: USD 0.05 is left today and one test answer needs at "
                                      "least USD 0.10, so the self-test did not start. This does not affect the build or going "
                                      "live; run the test again after midnight UTC, when the limit renews.")
        for room in ((DAY - PRODUCTION_SETTLED, False), (DAY, False), None):   # production's USD 0.174 starts; so does a fresh day
            assert run_async(_BoundEvaluation._day_room_check(bound(room), None, manifest)) is None
    finally:
        module.AgentSpec = real


@pytest.mark.postgres
def test_the_admission_reads_the_day_room_and_one_answers_need_of_the_built_agent(brain_api_db, brain_client, tmp_path):
    """Wiring: the host's evaluation reads today's room for the person and the least one answer of the built agent needs, and that
    need is about two of the model call bounds the self-test's runs then hold (`RETRY_FLOOR_BOUNDS` of the first request's).
    Plant: no `answer_need` set by `open_kernel` (the check never runs)."""
    config, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            evaluation = kernel._quality_evaluation
            room, used = await evaluation.day_room_of(_who(kernel.spec_ref.client_id))
            row = await _row(kernel)
            assert room == DAY - row['settled'] - row['held'] and not used
            from agentogami.hosts.quality_target import immutable_spec
            spec = await immutable_spec(kernel, job.claim.scope, _who(kernel.spec_ref.client_id), job.claim.request.agent_version)
            need = evaluation.answer_need(spec)
            report = await _drive(kernel, job, products, Wire())
            bounds = await _bounds(kernel, await _journal(kernel, job))
            assert need.currency == 'USD' and bounds['case'] <= need.amount <= 3 * bounds['case'], (need, bounds)
            assert report.phase == 'completed'
    run_async(scenario())
