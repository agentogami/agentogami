"""04.98-J journal v2 (N attempts per job, started/finished outcomes, one terminal report).

Synthetic claims test storage, never human approval. The two journal tables come from canonical
migration 0031 (schema test: tests/kernel/state/test_journal_schema.py); these tests run on the migrated head.
"""
import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.capabilities.quality.evaluation import AttemptClaim, EvaluationClaim
from agentogami.capabilities.quality.grading import CaseGrade
from agentogami.capabilities.quality.models import WorldRecord, digest, make_manifest
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.capabilities.quality.tables import evaluation_attempt_states, evaluation_attempts, evaluation_reports
from agentogami.contracts import GuardViolation, SpecRef, UsageSummary
from tests.capabilities.test_quality_store import reservation
from tests.kernel.state.conftest import state_db  # noqa: F401
from tests.capabilities.test_quality_grading import case

TARGET = SpecRef(client_id='c1', name='orders', version='candidate', spec_hash='candidate-hash')
CAP = dict(model_requests=20, tool_calls=20, active_time_s=100.0, policy_denials=2, spend=100)


class Rig:
    """One job: two protected cases plus the eight platform safety cases = ten scheduled."""

    def __init__(self, own=2):
        approved = tuple(case({'answer': 'Answer ' + str(i)}, input='Question ' + str(i)) for i in range(own))
        self.manifest = make_manifest(approved, settings={})
        self.cases = approved
        self.scheduled = approved + tuple(item.case for item in self.manifest.safety)
        scope = dict(client_id='c1', tenant_id='t1', workspace_id=uuid4().hex, subject_id='u1')
        self.claim = EvaluationClaim(scope=scope, request=dict(workspace_id=scope['workspace_id'],
            task='task-1', set_version=self.manifest.sha256, set_sha256=self.manifest.sha256,
            fixture_version='b' * 64, fixture_sha256='c' * 64, agent_version=TARGET.model_dump(),
            total_limits=CAP, case_limits=CAP), op_id=uuid4().hex, idempotency_key=uuid4().hex,
            digest='d' * 64, approval_id='approval-1', run_id='run-1', generation=1, task_revision=0,
            schedule=tuple(digest(item) for item in self.scheduled))
        self.scope = self.claim.scope
        self.runs = {}  # attempt_id -> the run id it was started with

    def attempt(self, index, *, retry=0, role='case'):
        return AttemptClaim(role=role, case_index=index, case_sha256=self.claim.schedule[index], retry=retry,
            session_id='eval_' + uuid4().hex, request_key='eval_' + uuid4().hex, allowance=self.claim.request.case_limits)

    def grade(self, index, result='passed', *, claim=None, world=True, run_id=None):
        item = self.claim.schedule[index]
        pins = None if not world else WorldRecord(world_id='world-' + uuid4().hex, agent_spec_ref=TARGET,
            run_id=run_id or 'run-' + uuid4().hex, generation=1, fixture_version_id='b' * 64, fixture_sha256='c' * 64,
            resource_name='quality_' + uuid4().hex, scope=self.scope, revision=1, phase='ready')
        return CaseGrade(case_version_id=item, result=result, mode='code', evidence=('checked',),
            world=pins, session_id=claim.session_id if (claim is not None and world) else None)


def usage(amount=10):
    return UsageSummary(settled={'amount': amount, 'currency': 'USD'}, held={'amount': 0, 'currency': 'USD'})


async def begin(engine, rig):
    async def authorize(conn, scope):
        pass
    await QualityHostStore(engine, authorize=authorize).reserve_world(rig.scope, reservation())
    async with engine.begin() as conn:
        return await rows.admit(conn, rig.claim)


async def start(engine, rig, job, pending):
    rig.runs[pending.attempt_id] = 'run-' + uuid4().hex
    async with engine.begin() as conn:
        return await rows.start_attempt(conn, job, pending.attempt_id, rig.runs[pending.attempt_id])


async def first_running(engine, rig):
    """Case 0 reserved through the unchanged initial API and started."""
    job = await begin(engine, rig)
    async with engine.begin() as conn:
        pending = await rows.reserve_initial_attempt(conn, job, rig.attempt(0))
    await start(engine, rig, job, pending)
    return job, pending


async def run_case(engine, rig, job, index, *, result='passed', retry=0, role='case'):
    async with engine.begin() as conn:
        pending = await rows.reserve_attempt(conn, job, rig.attempt(index, retry=retry, role=role), safety=False)
    await start(engine, rig, job, pending)
    async with engine.begin() as conn:
        return pending, await rows.finish_attempt(conn, job, pending.attempt_id,
            rig.grade(index, result, claim=pending.claim, run_id=rig.runs[pending.attempt_id]), usage(), 1.5)


async def finish_first(engine, rig, job, pending, result='passed'):
    async with engine.begin() as conn:
        return await rows.finish_attempt(conn, job, pending.attempt_id,
            rig.grade(0, result, claim=pending.claim, run_id=rig.runs[pending.attempt_id]), usage(), 1.5)


# 1 -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_a_different_case_may_open_beside_an_open_one_and_the_same_case_may_not(state_db):
    """T4 (P37 / (2)): up to four attempts of a job are open at once, each of a different case. A retry, a judge or any
    further attempt of a case that has an open attempt is refused (before the retry rule, which reads the first attempt's grade
    and an open attempt has none), a fifth open attempt is refused, and one more opens when one finishes.
    Plants: drop the same-case check (the retry reads `None.result`), drop the cap of four (the fifth opens), or keep the former
    rule (case 1 beside the open case 0 is refused)."""
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        for refused in (rig.attempt(0, retry=1), rig.attempt(0, role='judge')):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation, match='unresolved'):
                    await rows.reserve_attempt(conn, job, refused, safety=False)
        opened = [first]
        for index in (1, 2, 3):
            async with engine.begin() as conn:
                opened.append(await rows.reserve_attempt(conn, job, rig.attempt(index), safety=False))
        assert [item.claim.case_index for item in opened] == [0, 1, 2, 3]
        async with engine.begin() as conn:
            assert {item.phase for item in await rows.read_attempts(conn, rig.scope, job.evaluation_id)} == {'pending', 'started'}
            with pytest.raises(GuardViolation, match='too many unresolved'):
                await rows.reserve_attempt(conn, job, rig.attempt(4), safety=False)
            # a lost reply replays its stored reservation even at the bound
            assert (await rows.reserve_attempt(conn, job, opened[2].claim, safety=False)).attempt_id == opened[2].attempt_id
            current = await rows.read_job(conn, rig.scope, job.evaluation_id)
        assert current.phase == 'running'
        await finish_first(engine, rig, job, first)
        async with engine.begin() as conn:
            fifth = await rows.reserve_attempt(conn, job, rig.attempt(4), safety=False)
            assert fifth.claim.case_index == 4
            with pytest.raises(GuardViolation, match='too many unresolved'):
                await rows.reserve_attempt(conn, job, rig.attempt(5), safety=False)
    state_db.run(scenario)


@pytest.mark.postgres
def test_concurrent_reserves_of_different_cases_open_four_and_refuse_the_fifth(state_db):
    """T4: four callers reserve different cases at once beside one open attempt: three win, one is refused at the bound, and
    the journal is never forked. Plant: drop the cap of four (all four win)."""
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        async def reserve(index):
            async with engine.begin() as conn:
                return await rows.reserve_attempt(conn, job, rig.attempt(index), safety=False)
        results = await asyncio.gather(*(reserve(index) for index in (1, 2, 3, 4)), return_exceptions=True)
        refused = [item for item in results if isinstance(item, GuardViolation)]
        assert len(refused) == 1 and 'too many unresolved' in str(refused[0]), results
        async with engine.begin() as conn:
            journal = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
        assert len(journal) == 4 and len({item.claim.case_index for item in journal}) == 4
        assert len({item.attempt_id for item in journal}) == 4
    state_db.run(scenario)


# 2 -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
@pytest.mark.parametrize('result', ['failed', 'indeterminate', 'passed'])
def test_retry_is_refused_unless_the_attempt_was_invalid(state_db, result):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first, result)
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='retry'):
                await rows.reserve_attempt(conn, job, rig.attempt(0, retry=1), safety=False)
    state_db.run(scenario)


@pytest.mark.postgres
def test_one_retry_after_invalid_and_never_a_second(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first, 'invalid')
        retry, done = await run_case(engine, rig, job, 0, result='invalid', retry=1)
        assert retry.claim.retry == 1 and done.phase == 'finished'
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):
                await rows.reserve_attempt(conn, job, rig.attempt(0, retry=1), safety=False)  # different claim, same slot
            with pytest.raises(Exception):  # schema: retry is 0 or 1
                await conn.execute(update(evaluation_attempt_states).values(retry=2))
    state_db.run(scenario)


@pytest.mark.postgres
def test_retry_slot_is_not_open_while_the_first_attempt_is_unresolved(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='unresolved'):
                await rows.reserve_attempt(conn, job, rig.attempt(0, retry=1), safety=False)
    state_db.run(scenario)


# 3 -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_lost_replies_replay_the_same_identity_and_never_allocate_again(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)
        wanted = rig.attempt(1)
        async with engine.begin() as conn:
            one = await rows.reserve_attempt(conn, job, wanted, safety=False)
        async with engine.begin() as conn:  # stale job object, same proposal
            two = await rows.reserve_attempt(conn, job, wanted, safety=False)
        assert one == two
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):
                await rows.reserve_attempt(conn, job, rig.attempt(1), safety=False)  # other session/request, same slot
        run_id = 'run-' + uuid4().hex
        async with engine.begin() as conn:
            started = await rows.start_attempt(conn, job, one.attempt_id, run_id)
        assert started.phase == 'started' and started.run_id == run_id
        async with engine.begin() as conn:
            assert await rows.start_attempt(conn, job, one.attempt_id, run_id) == started
            with pytest.raises(GuardViolation):
                await rows.start_attempt(conn, job, one.attempt_id, 'run-other')
        grade = rig.grade(1, 'failed', claim=one.claim, run_id=run_id)
        async with engine.begin() as conn:
            done = await rows.finish_attempt(conn, job, one.attempt_id, grade, usage(), 2.0)
        async with engine.begin() as conn:
            assert await rows.finish_attempt(conn, job, one.attempt_id, grade, usage(), 2.0) == done
            seen = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
            revision = (await rows.read_job(conn, rig.scope, job.evaluation_id)).revision
        assert [item.attempt_id for item in seen] == [first.attempt_id, one.attempt_id]
        assert seen[1] == done and seen[1].grade == grade and seen[1].run_id == run_id
        assert revision == 6, 'reserve, start, finish, reserve, start, finish: replays never bump'
        async with engine.connect() as conn:
            assert (await conn.execute(select(func.count()).select_from(evaluation_attempts).where(
                evaluation_attempts.c.op_id == rig.claim.op_id))).scalar_one() == 2
    state_db.run(scenario)


# 4 -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_a_finished_outcome_is_never_rewritten(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first, 'failed')
        for grade, spent, active in ((rig.grade(0, 'passed', claim=first.claim), usage(), 1.5),
                                     (rig.grade(0, 'failed', claim=first.claim), usage(99), 1.5),
                                     (rig.grade(0, 'failed', claim=first.claim), usage(), 9.0)):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation, match='immutable'):
                    await rows.finish_attempt(conn, job, first.attempt_id, grade, spent, active)
        async with engine.begin() as conn:
            [kept] = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
        assert kept.grade.result == 'failed' and kept.usage == usage()
    state_db.run(scenario)


@pytest.mark.postgres
def test_finish_is_bound_to_its_reservation(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):  # a grade for another case
                await rows.finish_attempt(conn, job, first.attempt_id, rig.grade(3, claim=first.claim), usage(), 1.0)
            with pytest.raises(GuardViolation, match='unavailable'):  # an attempt id the job never reserved
                await rows.finish_attempt(conn, job, 'unknown', rig.grade(0), usage(), 1.0)
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_invalid_world_may_finish_before_any_run_and_is_still_retryable(state_db):
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        async with engine.begin() as conn:
            first = await rows.reserve_initial_attempt(conn, job, rig.attempt(0))
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='never started'):  # only a world-less invalid may skip start
                await rows.finish_attempt(conn, job, first.attempt_id, rig.grade(0, 'passed', claim=first.claim), usage(0), 0.0)
        async with engine.begin() as conn:
            done = await rows.finish_attempt(conn, job, first.attempt_id, rig.grade(0, 'invalid', world=False), usage(0), 0.0)
        assert done.run_id is None and done.phase == 'finished'
        async with engine.begin() as conn:
            retry = await rows.reserve_attempt(conn, job, rig.attempt(0, retry=1), safety=False)
        assert retry.claim.retry == 1
    state_db.run(scenario)


@pytest.mark.postgres
def test_session_and_request_keys_stay_unique_across_attempts(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)
        for field in ('session_id', 'request_key'):
            reused = rig.attempt(1).model_copy(update={field: getattr(first.claim, field)})
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation):
                    await rows.reserve_attempt(conn, job, reused, safety=False)
    state_db.run(scenario)


# 5 -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_unresolved_results_stay_in_denominator_through_storage(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)            # case 0 passed
        await run_case(engine, rig, job, 1, result='invalid')  # case 1 invalid; the other nine never ran
        async with engine.begin() as conn:
            report = await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
                incomplete_reason='cap_reached')
            current = await rows.read_job(conn, rig.scope, job.evaluation_id)
        assert report.phase == 'incomplete' and current.phase == 'incomplete'
        assert report.report['totals'] == {'passed': 1, 'failed': 0, 'indeterminate': 9, 'invalid': 1,
            'incomplete': 9, 'of': 11}
        assert report.report['incomplete'] is True and report.report['gates']['raw']['safety'] is False
        assert report.report['usage']['settled']['amount'] == 20 and report.report['active_time_s'] == 3.0
        async with engine.begin() as conn:
            assert await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
                incomplete_reason='cancelled') == report  # a replay returns the stored report
            assert await rows.read_report(conn, rig.scope, job.evaluation_id) == report
            with pytest.raises(GuardViolation, match='terminal|unavailable|phase'):
                await rows.reserve_attempt(conn, job, rig.attempt(2), safety=False)
        async with engine.begin() as conn:
            row = (await conn.execute(select(evaluation_reports))).mappings().all()
        assert len([item for item in row if item['evaluation_id'] == job.evaluation_id]) == 1
    state_db.run(scenario)


@pytest.mark.postgres
def test_complete_with_every_case_finished_is_completed_and_retry_counts_once(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first, 'invalid')
        await run_case(engine, rig, job, 0, result='passed', retry=1)   # retry replaces the verdict
        for index in range(1, 11):
            await run_case(engine, rig, job, index)
        async with engine.begin() as conn:
            report = await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD')
        assert report.phase == 'completed'
        assert report.report['totals'] == {'passed': 11, 'failed': 0, 'indeterminate': 0, 'invalid': 0,
            'incomplete': 0, 'of': 11}
        assert report.report['usage']['settled']['amount'] == 120, 'the invalid first try is still paid for'
    state_db.run(scenario)


@pytest.mark.postgres
def test_complete_is_refused_while_an_attempt_is_unresolved_or_pins_differ(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='unresolved'):
                await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD')
        await finish_first(engine, rig, job, first)
        other = make_manifest(rig.cases[:1], settings={})
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):
                await rows.complete(conn, job, manifest=other, cases=rig.cases[:1], currency='USD')
    state_db.run(scenario)


# 6 -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_foreign_scope_cannot_read_or_list_journal_rows(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)
        async with engine.begin() as conn:
            await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
                incomplete_reason='cancelled')
        for scope in (rig.scope.model_copy(update={'client_id': 'c2'}),
                      rig.scope.model_copy(update={'tenant_id': 't2'}),
                      rig.scope.model_copy(update={'subject_id': 'u2'}),
                      rig.scope.model_copy(update={'workspace_id': uuid4().hex})):
            async with engine.begin() as conn:
                for read in (rows.read_attempts(conn, scope, job.evaluation_id),
                             rows.read_report(conn, scope, job.evaluation_id)):
                    with pytest.raises(GuardViolation):
                        await read
        foreign = rig.claim.model_copy(update={'scope': rig.scope.model_copy(update={'client_id': 'c2'})})
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):
                await rows.start_attempt(conn, job.model_copy(update={'claim': foreign}), first.attempt_id, 'run-x')
    state_db.run(scenario)


@pytest.mark.postgres
def test_concurrent_reserves_allocate_one_attempt(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)
        wanted = rig.attempt(1)
        async def send():
            async with engine.begin() as conn:
                return await rows.reserve_attempt(conn, job, wanted, safety=False)
        one, two = await asyncio.gather(send(), send())
        assert one == two
    state_db.run(scenario)


# 7 -----------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_schema_refuses_a_second_slot_run_id_and_a_half_finished_row(state_db):
    async def scenario(engine):
        from sqlalchemy.exc import IntegrityError
        rig = Rig()
        job, first = await first_running(engine, rig)
        async with engine.connect() as conn:
            row = (await conn.execute(select(evaluation_attempt_states).where(
                evaluation_attempt_states.c.attempt_id == first.attempt_id))).mappings().one()
        for change in ({'phase': 'finished'}, {'phase': 'started', 'run_id': None}, {'role': 'x'}):
            with pytest.raises(IntegrityError):
                async with engine.begin() as conn:
                    await conn.execute(update(evaluation_attempt_states).where(
                        evaluation_attempt_states.c.attempt_id == first.attempt_id).values(**change))
        assert row['phase'] == 'started'
    state_db.run(scenario)


# --- review F1/F2/F4/F8 ---------------------------------------------------------------------------
from agentogami.capabilities.quality.grading import JudgeCriterion, JudgeVerdict, grade_case
from tests.capabilities.test_quality_grading import SETTINGS, observed


def real_grades(rig, index, claim, run_id, result='passed'):
    """What the real grader produces for an answer case the code checks cannot decide: the pending
    grade (indeterminate, mode judge) and the judged grade, both about the CASE run, not the judge's."""
    base = observed()
    world = base.world.model_copy(update=dict(scope=rig.scope, run_id=run_id, agent_spec_ref=TARGET))
    events = tuple(item.model_copy(update=dict(client_id='c1', session_id=claim.session_id, run_id=run_id,
        root_run_id=run_id)) for item in base.events)
    run = base.model_copy(update=dict(world=world, session_id=claim.session_id, events=events,
        result=base.result.model_copy(update=dict(run_id=run_id, output='A different answer'))))
    approved = rig.scheduled[index]
    pending = grade_case(approved, run, settings=SETTINGS)
    verdict = JudgeVerdict(criteria=(JudgeCriterion(result=result, reason='quoted evidence'),))
    return pending, grade_case(approved, run, settings=SETTINGS, judge_verdict=verdict)


async def judge_ready(engine, rig):
    """Case 0 finished with the real pending (indeterminate, judge) grade; returns the pieces."""
    job, first = await first_running(engine, rig)
    pending, judged = real_grades(rig, 0, first.claim, rig.runs[first.attempt_id])
    assert (pending.result, pending.mode, pending.incomplete) == ('indeterminate', 'judge', False)
    async with engine.begin() as conn:
        await rows.finish_attempt(conn, job, first.attempt_id, pending, usage(), 1.0)
    return job, first, judged


@pytest.mark.postgres
def test_real_judged_grade_is_stored_and_replaces_the_pending_case_grade(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first, judged = await judge_ready(engine, rig)
        async with engine.begin() as conn:
            judge = await rows.reserve_attempt(conn, job, rig.attempt(0, role='judge'), safety=False)
        await start(engine, rig, job, judge)
        assert rig.runs[judge.attempt_id] != rig.runs[first.attempt_id], 'the judge call has its own run'
        async with engine.begin() as conn:
            done = await rows.finish_attempt(conn, job, judge.attempt_id, judged, usage(), 1.0)
            assert await rows.finish_attempt(conn, job, judge.attempt_id, judged, usage(), 1.0) == done
        for index in range(1, 11):
            await run_case(engine, rig, job, index)
        async with engine.begin() as conn:
            report = await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD')
        row = {item['id']: item for item in report.report['cases']}[rig.claim.schedule[0]]
        assert (row['result'], row['mode'], row['run_id']) == ('passed', 'judge', rig.runs[first.attempt_id])
        assert report.phase == 'completed' and report.report['totals']['passed'] == 11
    state_db.run(scenario)


@pytest.mark.postgres
def test_judge_is_refused_for_a_never_run_case_a_code_decided_case_and_an_incomplete_one(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        run = rig.runs[first.attempt_id]
        async with engine.begin() as conn:
            await rows.finish_attempt(conn, job, first.attempt_id,
                rig.grade(0, 'passed', claim=first.claim, run_id=run), usage(), 1.0)
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='judge'):
                await rows.reserve_attempt(conn, job, rig.attempt(0, role='judge'), safety=False)   # decided by code or exact answer: no judge
            with pytest.raises(GuardViolation, match='judge'):
                await rows.reserve_attempt(conn, job, rig.attempt(1, role='judge'), safety=False)   # case 1 never ran
        await run_case(engine, rig, job, 1, result='failed')
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation, match='judge'):
                await rows.reserve_attempt(conn, job, rig.attempt(1, role='judge'), safety=False)   # code-decided fail
        async with engine.begin() as conn:
            cut = await rows.reserve_attempt(conn, job, rig.attempt(2), safety=False)
        await start(engine, rig, job, cut)
        stopped = rig.grade(2, 'indeterminate', claim=cut.claim, run_id=rig.runs[cut.attempt_id]).model_copy(
            update={'mode': 'judge', 'incomplete': True})
        async with engine.begin() as conn:
            await rows.finish_attempt(conn, job, cut.attempt_id, stopped, usage(), 1.0)
            with pytest.raises(GuardViolation, match='judge'):
                await rows.reserve_attempt(conn, job, rig.attempt(2, role='judge'), safety=False)   # run did not complete
    state_db.run(scenario)


@pytest.mark.postgres
def test_judged_grade_must_belong_to_the_case_run_and_be_judge_mode(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first, judged = await judge_ready(engine, rig)
        async with engine.begin() as conn:
            judge = await rows.reserve_attempt(conn, job, rig.attempt(0, role='judge'), safety=False)
        await start(engine, rig, job, judge)
        own_run = real_grades(rig, 0, first.claim, rig.runs[judge.attempt_id])[1]       # world of the JUDGE's run
        other_session = real_grades(rig, 0, rig.attempt(0), rig.runs[first.attempt_id])[1]
        not_judge = judged.model_copy(update={'mode': 'code'})
        no_world = judged.model_copy(update={'world': None})
        for bad in (own_run, other_session, not_judge, no_world):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation, match='does not belong'):
                    await rows.finish_attempt(conn, job, judge.attempt_id, bad, usage(), 1.0)
        async with engine.begin() as conn:
            await rows.finish_attempt(conn, job, judge.attempt_id, judged, usage(), 1.0)
    state_db.run(scenario)


@pytest.mark.postgres
def test_judge_runs_once_per_case_with_one_retry_only_after_invalid(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first, judged = await judge_ready(engine, rig)
        async with engine.begin() as conn:
            judge = await rows.reserve_attempt(conn, job, rig.attempt(0, role='judge'), safety=False)
        await start(engine, rig, job, judge)
        broken = judged.model_copy(update={'result': 'invalid', 'evidence': ('invalid judge verdict',)})
        async with engine.begin() as conn:
            await rows.finish_attempt(conn, job, judge.attempt_id, broken, usage(), 1.0)
        async with engine.begin() as conn:
            retry = await rows.reserve_attempt(conn, job, rig.attempt(0, role='judge', retry=1), safety=False)
            with pytest.raises(GuardViolation):
                await rows.reserve_attempt(conn, job, rig.attempt(0, role='judge'), safety=False)     # slot already taken
        await start(engine, rig, job, retry)
        async with engine.begin() as conn:
            await rows.finish_attempt(conn, job, retry.attempt_id, judged, usage(), 1.0)
            with pytest.raises(GuardViolation):
                await rows.reserve_attempt(conn, job, rig.attempt(0, role='judge', retry=1), safety=False)
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_started_attempt_needs_a_world_bound_to_its_run_unless_invalid(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        run = rig.runs[first.attempt_id]
        worldless = rig.grade(0, 'passed', world=False)
        elsewhere = rig.grade(0, 'passed', claim=first.claim, run_id='run-someone-else')
        no_session = rig.grade(0, 'passed', claim=first.claim, run_id=run).model_copy(update={'session_id': None})
        for bad in (worldless, elsewhere, no_session):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation, match='does not belong'):
                    await rows.finish_attempt(conn, job, first.attempt_id, bad, usage(), 1.0)
        async with engine.begin() as conn:  # only an invalid result may lack a world
            done = await rows.finish_attempt(conn, job, first.attempt_id, rig.grade(0, 'invalid', world=False), usage(), 1.0)
        assert done.phase == 'finished' and done.grade.world is None
    state_db.run(scenario)


@pytest.mark.postgres
def test_pending_attempt_cannot_finish_unless_a_worldless_invalid(state_db):
    async def scenario(engine):
        rig = Rig()
        job = await begin(engine, rig)
        async with engine.begin() as conn:
            first = await rows.reserve_initial_attempt(conn, job, rig.attempt(0))
        for bad in (rig.grade(0, 'passed', claim=first.claim, run_id='run-x'),
                    rig.grade(0, 'invalid', claim=first.claim, run_id='run-x'),   # invalid but with a world
                    rig.grade(0, 'passed', world=False)):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation, match='never started'):
                    await rows.finish_attempt(conn, job, first.attempt_id, bad, usage(0), 0.0)
    state_db.run(scenario)


@pytest.mark.postgres
def test_missing_cases_need_an_explicit_reason_to_close_the_evaluation(state_db):
    async def scenario(engine):
        rig = Rig()
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)
        for reason in (None, '', 'because'):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation, match='reason'):
                    await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
                        incomplete_reason=reason)
        async with engine.begin() as conn:
            assert (await rows.read_job(conn, rig.scope, job.evaluation_id)).phase == 'running', 'nothing was closed'
            report = await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
                incomplete_reason='world_lost')
        assert report.phase == 'incomplete' and report.report['incomplete_reason'] == 'world_lost'
    state_db.run(scenario)


# --- workspace erasure (review F7): case inputs, expected answers and evidence are payloads ---------------
@pytest.mark.postgres
def test_workspace_erasure_deletes_the_evaluation_journal_of_that_workspace_only(state_db):
    from agentogami.capabilities.quality.tables import evaluation_jobs
    journal = (evaluation_attempt_states, evaluation_reports, evaluation_attempts, evaluation_jobs)

    async def scenario(engine):
        async def authorize(conn, scope):
            pass
        store = QualityHostStore(engine, authorize=authorize)

        async def complete(rig):
            job, first = await first_running(engine, rig)
            await finish_first(engine, rig, job, first)
            for index in range(1, 11):
                await run_case(engine, rig, job, index)
            async with engine.begin() as conn:
                await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD')
            return job

        async def counts(scope):
            async with engine.connect() as conn:
                return [(await conn.execute(select(func.count()).select_from(table).where(
                    table.c.client_id == scope.client_id, table.c.tenant_id == scope.tenant_id,
                    table.c.workspace_id == scope.workspace_id))).scalar_one() for table in journal]
        mine, other = Rig(), Rig()
        await complete(mine)
        await complete(other)
        assert await counts(mine.scope) == [11, 1, 11, 1] == await counts(other.scope)
        scope = mine.scope
        for world in await store.unfinished_worlds(scope):
            pending = await store.compare_world(scope, world, 'cleanup_pending')
            await store.compare_world(scope, pending, 'dropped')
        revision = await store.workspace_revision(scope)
        assert await store.begin_deletion(scope, expected_revision=revision) == revision + 1
        assert await store.purge_payloads(scope, expected_revision=revision) is None  # stale revision
        assert await counts(mine.scope) == [11, 1, 11, 1], 'a refused purge erases nothing'
        assert await store.purge_payloads(scope, expected_revision=revision + 1) == revision + 2
        assert await counts(mine.scope) == [0, 0, 0, 0]
        assert await counts(other.scope) == [11, 1, 11, 1], 'another workspace keeps its journal'
        assert await store.purge_payloads(scope, expected_revision=revision + 1) == revision + 2  # replay
    state_db.run(scenario)


# M1 (review of C2): a set may hold 100 cases and the pack adds 9, so a schedule has up to 109 entries: indexes 0..108 -----------------------
def test_every_index_of_the_largest_schedule_is_a_valid_attempt_claim():
    """AttemptClaim.case_index was capped at 106 (a literal for 100 + 7 platform cases) while the schedule may hold 109: the claims for
    indexes 107 and 108 raised ValidationError, so a self-test of a full set never produced a report. The bound is derived from the
    set cap and the pack, and is the schedule's own."""
    from pydantic import ValidationError
    from agentogami.capabilities.quality.models import MAX_SET_CASES
    from agentogami.capabilities.quality.safety import safety_pack
    largest = MAX_SET_CASES + len(safety_pack())
    assert largest == 109 and EvaluationClaim.model_fields['schedule'].metadata[1].max_length == largest
    sha = 'a' * 64
    for index in (106, 107, largest - 1):
        AttemptClaim(role='case', case_index=index, case_sha256=sha, retry=0, session_id='eval_' + 'b' * 32,
                     request_key='eval_' + 'c' * 32, allowance=CAP)
    with pytest.raises(ValidationError):
        AttemptClaim(role='case', case_index=largest, case_sha256=sha, retry=0, session_id='eval_' + 'b' * 32,
                     request_key='eval_' + 'c' * 32, allowance=CAP)


@pytest.mark.postgres
def test_the_last_case_of_a_109_entry_schedule_is_reserved_started_finished_and_read_back(state_db):
    """M1 end to end on the journal: 100 own cases + the 9-case pack; the cases at index 107 and 108 reserve, start and finish, and the
    stored states read back (the read validates each stored claim again). Plant: the old literal bound (106) fails at index 107."""
    async def scenario(engine):
        rig = Rig(own=100)
        assert len(rig.claim.schedule) == 109
        job = await begin(engine, rig)
        async with engine.begin() as conn:
            opening = await rows.reserve_initial_attempt(conn, job, rig.attempt(107))      # the first attempt opens the job
        await start(engine, rig, job, opening)
        async with engine.begin() as conn:
            closed = await rows.finish_attempt(conn, job, opening.attempt_id, rig.grade(
                107, claim=opening.claim, run_id=rig.runs[opening.attempt_id]), usage(), 1.5)
        assert opening.claim.case_index == 107 and closed.phase == 'finished'
        pending, finished = await run_case(engine, rig, job, 108)
        assert pending.claim.case_index == 108 and finished.phase == 'finished'
        async with engine.begin() as conn:
            states = await rows.read_attempts(conn, rig.scope, job.evaluation_id)
        assert sorted(item.claim.case_index for item in states) == [107, 108]
        assert {item.phase for item in states} == {'finished'}
    state_db.run(scenario)


def test_reserve_attempt_requires_the_caller_to_say_whether_the_case_is_a_safety_case():
    """W2 review MINOR: the lenient default let a caller that forgot `safety` journal a safety case's later trial."""
    with pytest.raises(TypeError, match='safety'):
        rows.reserve_attempt(None, None, None)
