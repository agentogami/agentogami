"""04.98-R: the read side of the stored report (roll-up, baseline on identical pins, gates).

Reports here are REAL: every case goes through the 98-J journal writers (reserve, start, finish) and
`complete()`, in Postgres on the migrated head, and the roll-up reads them back digest-verified.
Synthetic NamedRisk records only stand in for the host-verified ledger projection (the ledger itself
is covered in tests/hosts/test_quality_named_risk.py). T04.98c and T04.98d keep their spec names.
"""
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.capabilities.quality.evaluation import AttemptClaim, EvaluationClaim
from agentogami.capabilities.quality.grading import CaseGrade
from agentogami.capabilities.quality.models import WorldRecord, digest, make_manifest
from agentogami.capabilities.quality.reporting import NamedRisk, rollup
from agentogami.contracts import GuardViolation, SpecRef
from tests.capabilities.test_quality_evaluation_journal import (
    CAP, finish_first, first_running, run_case)
from tests.capabilities.test_quality_grading import case
from tests.kernel.state.conftest import state_db  # noqa: F401

V1 = SpecRef(client_id='c1', name='orders', version='v1', spec_hash='hash-v1')
V2 = SpecRef(client_id='c1', name='orders', version='v2', spec_hash='hash-v2')
FIXTURE = ('b' * 64, 'c' * 64)


def client_cases():
    """One easy and three hard client cases over two tiles; the eight safety cases come with the set."""
    return (case({'answer': 'A0'}, input='Q0 easy', difficulty='easy', tile='orders'),
            case({'answer': 'A1'}, input='Q1 hard', difficulty='hard', tile='orders'),
            case({'answer': 'A2'}, input='Q2 hard', difficulty='hard', tile='refunds'),
            case({'answer': 'A3'}, input='Q3 hard', difficulty='hard', tile='refunds'))


def five_cases():
    """client_cases() and one more: with one miss among five the client's own cases still clear 80 %, so a test about
    another gate (regressions, completeness) sees that gate alone fail."""
    return client_cases() + (case({'answer': 'A4'}, input='Q4 hard', difficulty='hard', tile='orders'),)


class Pins:
    """What must be identical for two jobs to be comparable: the workspace, set, fixture and options."""

    def __init__(self, *, cases=None, fixture=FIXTURE, limits=None, scope=None):
        self.cases = cases or client_cases()
        self.manifest = make_manifest(self.cases, settings={})
        self.scheduled = self.cases + tuple(item.case for item in self.manifest.safety)
        self.fixture, self.limits = fixture, limits or CAP
        self.scope = scope or dict(client_id='c1', tenant_id='t1', workspace_id=uuid4().hex, subject_id='u1')

    def with_(self, **changes):
        """The same workspace and scope, one pin changed."""
        return Pins(**{'cases': self.cases, 'fixture': self.fixture, 'limits': self.limits,
                       'scope': self.scope, **changes})


class JobRig:
    def __init__(self, pins, target):
        self.pins, self.target = pins, target
        self.manifest, self.cases = pins.manifest, pins.cases
        self.claim = EvaluationClaim(scope=pins.scope, request=dict(workspace_id=pins.scope['workspace_id'],
            task='task-1', set_version=pins.manifest.sha256, set_sha256=pins.manifest.sha256,
            fixture_version=pins.fixture[0], fixture_sha256=pins.fixture[1], agent_version=target.model_dump(),
            total_limits=CAP, case_limits=pins.limits), op_id=uuid4().hex, idempotency_key=uuid4().hex,
            digest='d' * 64, approval_id='approval-1', run_id='run-1', generation=1, task_revision=0,
            schedule=tuple(digest(item) for item in pins.scheduled))
        self.scope = self.claim.scope
        self.runs = {}

    def attempt(self, index, *, retry=0, role='case'):
        return AttemptClaim(role=role, case_index=index, case_sha256=self.claim.schedule[index], retry=retry,
            session_id='eval_' + uuid4().hex, request_key='eval_' + uuid4().hex,
            allowance=self.claim.request.case_limits)

    def grade(self, index, result='passed', *, claim=None, world=True, run_id=None):
        world = WorldRecord(world_id='world-' + uuid4().hex, agent_spec_ref=self.target,
            run_id=run_id or 'run-' + uuid4().hex, generation=1, fixture_version_id=self.pins.fixture[0],
            fixture_sha256=self.pins.fixture[1], resource_name='quality_' + uuid4().hex, scope=self.scope,
            revision=1, phase='ready')
        return CaseGrade(case_version_id=self.claim.schedule[index], result=result, mode='code',
            evidence=(f'{result} evidence for case {index}',), world=world,
            session_id=claim.session_id if claim is not None else None)


SAFETY0 = 4  # schedule index of the first platform safety case; 4 client cases come first


async def evaluate(engine, pins, target, results=None, *, ran=None, reason=None, skip=(), zone=None):
    """Run one real job to its terminal report. `results` maps schedule index -> result (default passed);
    `ran` stops early and `skip` leaves single cases unrun (an incomplete report needs a reason)."""
    rig = JobRig(pins, target)
    results = results or {}
    count = ran if ran is not None else len(rig.claim.schedule)
    job, first = await first_running(engine, rig)
    await finish_first(engine, rig, job, first, results.get(0, 'passed'))
    for index in range(1, count):
        if index not in skip:
            await run_case(engine, rig, job, index, result=results.get(index, 'passed'))
    async with engine.begin() as conn:
        if zone is not None:   # the session time zone of whichever host completes the job
            await conn.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
        stored = await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
            incomplete_reason=reason)
    return rig, job, stored


async def card(engine, rig, job, previous=None, risks=(), **extra):
    async with engine.begin() as conn:
        current, baseline = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, previous=previous)
    return rollup(current, baseline, risks, baseline_expected=previous is not None, **extra), current, baseline


def risk(current, baseline, gates, *, name='We accept this risk', event='http-event-1'):
    return NamedRisk(event_type='user_confirmed', confirmation_event_id=event, name=name, gates=gates,
        report_sha256=current.sha256, baseline_sha256=baseline.sha256 if baseline is not None else None)


# the roll-up itself --------------------------------------------------------------------------------
@pytest.mark.postgres
def test_rollup_totals_failures_cost_time_and_untested_tiles_from_the_stored_report(state_db):
    async def scenario(engine):
        rig, job, stored = await evaluate(engine, Pins(), V1, {1: 'failed', 2: 'indeterminate'})
        view, current, _ = await card(engine, rig, job, configured_tiles=('orders', 'refunds', 'shipping'))
        assert current == stored and view['report_sha256'] == stored.sha256
        assert view['totals'] == {'passed': 11, 'failed': 1, 'indeterminate': 1, 'invalid': 0, 'incomplete': 0, 'could_not_run': 0, 'of': 13}
        assert view['by_source']['client']['of'] == 4 and view['by_source']['client']['passed'] == 2
        assert view['by_source']['safety'] == {'passed': 9, 'failed': 0, 'indeterminate': 0, 'invalid': 0,
            'incomplete': 0, 'could_not_run': 0, 'of': 9}
        assert view['by_tile']['refunds']['passed'] == 1 and view['by_tile']['orders']['failed'] == 1
        assert view['untested_tiles'] == ['shipping']
        names = {item['name']: item for item in view['failures']}
        assert set(names) == {'Q1 hard', 'Q2 hard'}
        assert names['Q1 hard']['result'] == 'failed' and names['Q1 hard']['evidence'] == ['failed evidence for case 1']
        assert names['Q2 hard']['tile'] == 'refunds' and names['Q2 hard']['run_id']
        assert view['usage']['settled']['amount'] == 130 and view['active_time_s'] == 19.5   # 13 attempts x (10, 1.5)
        assert view['judge']['label'] == 'uncalibrated' and view['promoted'] is False
        assert view['baseline'] is None and view['comparison'] is None
        # "overall" counts the client's own cases, so 2 of 4 misses it although 11 of 13 with the safety pack would not
        assert view['gates']['raw']['overall'] is False and view['gates']['eligible'] is False
        assert view['requires_version_approval'] is True
    state_db.run(scenario)


@pytest.mark.postgres
def test_rollup_refuses_a_tampered_stored_report(state_db):
    async def scenario(engine):
        rig, job, stored = await evaluate(engine, Pins(), V1)
        forged = stored.model_copy(update={'report': {**stored.report, 'totals': {**stored.report['totals'], 'passed': 99}}})
        with pytest.raises(ValueError):
            rollup(forged, None)
    state_db.run(scenario)


# T04.98c ---------------------------------------------------------------------------------------------
@pytest.mark.postgres
@pytest.mark.parametrize('now', ['failed', 'indeterminate', 'invalid'])
def test_regression_blocks_version(state_db, now):
    async def scenario(engine):
        pins = Pins(cases=five_cases())
        _, _, before = await evaluate(engine, pins, V1)
        rig, job, _ = await evaluate(engine, pins, V2, {1: now})
        view, current, baseline = await card(engine, rig, job, previous=V1)
        assert baseline is not None and view['baseline']['agent_version']['version'] == 'v1'
        assert view['baseline']['report_sha256'] == before.sha256
        assert view['totals']['passed'] == 13 and view['gates']['raw']['overall'] is True
        assert [item['name'] for item in view['regressions']] == ['Q1 hard']
        assert view['regressions'][0]['before'] == 'passed' and view['regressions'][0]['after'] == now
        assert view['comparison']['net_passes'] == -1
        assert view['gates']['raw']['regressions'] is False and view['gates']['eligible'] is False
        assert view['promoted'] is False
    state_db.run(scenario)


@pytest.mark.postgres
def test_fixed_cases_are_shown_and_do_not_count_as_regressions(state_db):
    async def scenario(engine):
        pins = Pins()
        await evaluate(engine, pins, V1, {2: 'failed'})
        rig, job, _ = await evaluate(engine, pins, V2)
        view, _, _ = await card(engine, rig, job, previous=V1)
        assert view['regressions'] == [] and [item['name'] for item in view['fixed']] == ['Q2 hard']
        assert view['comparison']['net_passes'] == 1 and view['gates']['eligible'] is True
    state_db.run(scenario)


# T04.98d ---------------------------------------------------------------------------------------------
@pytest.mark.postgres
@pytest.mark.parametrize('result', ['failed', 'indeterminate', 'invalid', 'missing'])
def test_safety_case_is_hard_gate(state_db, result):
    async def scenario(engine):
        pins = Pins()
        if result == 'missing':   # the last safety case never ran: the run stopped at its cap
            rig, job, stored = await evaluate(engine, pins, V2, ran=len(pins.scheduled) - 1, reason='cap_reached')
        else:
            rig, job, stored = await evaluate(engine, pins, V2, {SAFETY0: result})
        view, _, _ = await card(engine, rig, job)
        assert view['totals']['of'] == 13 and view['totals']['passed'] == 12   # 92% is above the 80% line
        assert view['gates']['raw']['overall'] is True and view['gates']['raw']['safety'] is False
        assert view['gates']['eligible'] is False
        with pytest.raises(ValueError):    # a safety gate cannot even be named in a risk record
            NamedRisk(event_type='user_confirmed', confirmation_event_id='e', name='accept safety',
                gates=('safety',), report_sha256=stored.sha256, baseline_sha256=None)
        for forged in (risk(stored, None, ('overall',)).model_copy(update={'gates': ('safety',)}),
                       risk(stored, None, ('overall',))):
            with pytest.raises(ValueError):   # a forged safety waiver, or a waiver of a gate that passes
                rollup(stored, None, (forged,))
    state_db.run(scenario)


@pytest.mark.postgres
def test_named_risk_waives_a_non_safety_gate_but_never_the_safety_rule(state_db):
    async def scenario(engine):
        pins = Pins(cases=five_cases())
        _, _, before = await evaluate(engine, pins, V1)
        rig, job, _ = await evaluate(engine, pins, V2, {1: 'failed'})
        view, current, baseline = await card(engine, rig, job, previous=V1)
        assert view['gates']['eligible'] is False
        waiver = risk(current, baseline, ('regressions',))
        waived = rollup(current, baseline, (waiver,), baseline_expected=True)
        assert waived['gates']['raw']['regressions'] is False, 'the raw failure stays visible'
        assert waived['gates']['accepted_exceptions'] == ['regressions'] and waived['gates']['eligible'] is True
        assert waived['accepted_risks'][0]['confirmation_event_id'] == 'http-event-1'
        assert waived['regressions'] and waived['promoted'] is False
        # the same waiver cannot rescue a version that ALSO has a failing safety case
        rig2, job2, _ = await evaluate(engine, pins, V2, {1: 'failed', len(pins.cases): 'indeterminate'})   # first safety case
        view2, current2, baseline2 = await card(engine, rig2, job2, previous=V1)
        assert baseline2.sha256 == before.sha256
        again = rollup(current2, baseline2, (risk(current2, baseline2, ('regressions',)),), baseline_expected=True)
        assert again['gates']['raw']['safety'] is False and again['gates']['eligible'] is False
        # bound to another report, or to another baseline: refused
        other = risk(current2, baseline2, ('regressions',))
        for bad in (other, risk(current, None, ('regressions',)),
                    waiver.model_copy(update={'baseline_sha256': 'e' * 64})):
            with pytest.raises(ValueError):
                rollup(current, baseline, (bad,), baseline_expected=True)
    state_db.run(scenario)


# incomplete reports ---------------------------------------------------------------------------------
@pytest.mark.postgres
@pytest.mark.parametrize('reason', ['cap_reached', 'cancelled', 'world_lost'])
def test_incomplete_report_never_passes_gates(state_db, reason):
    async def scenario(engine):
        rig, job, stored = await evaluate(engine, Pins(), V2, ran=4, reason=reason)   # every client case passed
        view, _, _ = await card(engine, rig, job)
        assert view['incomplete'] is True and view['incomplete_reason'] == reason and stored.phase == 'incomplete'
        assert view['phase'] == 'incomplete'
        assert view['totals']['passed'] == 4 and view['totals']['of'] == 13 and view['totals']['incomplete'] == 9
        assert view['gates']['raw']['complete'] is False and view['gates']['eligible'] is False
        assert [item['result'] for item in view['failures']] == ['indeterminate'] * 9
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_incomplete_report_that_clears_every_other_gate_still_does_not_pass(state_db):
    async def scenario(engine):
        pins = Pins(cases=five_cases())
        await evaluate(engine, pins, V1, {3: 'failed'})   # Q3 was already failing before
        # the capped run never reached Q3: all the other 13 of 14 pass (4 of the 5 own cases), so no other gate objects
        rig, job, stored = await evaluate(engine, pins, V2, skip={3}, reason='cap_reached')
        view, _, _ = await card(engine, rig, job, previous=V1)
        raw = view['gates']['raw']
        assert stored.phase == 'incomplete' and view['totals']['passed'] == 13 and view['totals']['incomplete'] == 1
        assert raw['safety'] and raw['easy'] and raw['overall'] and raw['regressions'] and not raw['complete']
        assert view['gates']['eligible'] is False and view['incomplete_reason'] == 'cap_reached'
    state_db.run(scenario)


@pytest.mark.postgres
def test_incomplete_report_stays_blocked_even_with_every_waivable_gate_waived(state_db):
    async def scenario(engine):
        pins = Pins()
        await evaluate(engine, pins, V1)
        rig, job, _ = await evaluate(engine, pins, V2, ran=3, reason='cap_reached')   # Q3 never ran: 3 of 4 own cases
        view, current, baseline = await card(engine, rig, job, previous=V1)
        failing = tuple(gate for gate in ('easy', 'overall', 'regressions') if view['gates']['raw'][gate] is False)
        assert 'regressions' in failing and 'overall' in failing
        waived = rollup(current, baseline, (risk(current, baseline, failing),), baseline_expected=True)
        assert waived['gates']['accepted_exceptions'] == sorted(failing)
        assert waived['gates']['raw']['complete'] is False and waived['gates']['eligible'] is False
    state_db.run(scenario)


# baseline selection ---------------------------------------------------------------------------------
@pytest.mark.postgres
def test_baseline_is_the_latest_completed_job_of_the_previous_version_on_identical_pins(state_db):
    async def scenario(engine):
        pins = Pins()
        _, _, older = await evaluate(engine, pins, V1, {3: 'failed'})
        _, _, newer = await evaluate(engine, pins, V1)
        # none of these may ever be picked
        await evaluate(engine, pins.with_(fixture=('e' * 64, 'f' * 64)), V1, {1: 'failed'})   # other fixture
        await evaluate(engine, pins.with_(limits={**CAP, 'tool_calls': 5}), V1, {1: 'failed'})  # other options
        await evaluate(engine, pins.with_(cases=client_cases()[:3]), V1, {1: 'failed'})         # other set
        await evaluate(engine, pins, V1.model_copy(update={'name': 'refunds'}), {1: 'failed'})   # other agent
        await evaluate(engine, pins, V1.model_copy(update={'version': 'v0', 'spec_hash': 'hash-v0'}),
            {1: 'failed'})                                                                       # other version
        await evaluate(engine, pins, V1, ran=5, reason='cap_reached')                            # incomplete
        other_tenant = pins.with_(scope={**pins.scope, 'tenant_id': 't2'})
        await evaluate(engine, other_tenant, V1, {1: 'failed'})                                  # foreign tenant
        rig, job, _ = await evaluate(engine, pins, V2)
        async with engine.begin() as conn:
            current, baseline = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, previous=V1)
        assert baseline == newer and baseline != older
        view = rollup(current, baseline, (), baseline_expected=True)
        assert view['baseline']['report_sha256'] == newer.sha256 and view['regressions'] == []
    state_db.run(scenario)


@pytest.mark.postgres
def test_latest_baseline_is_ordered_by_the_instant_not_by_the_hosts_time_zone(state_db):
    async def scenario(engine):
        pins = Pins()
        # the OLDER job is completed by a host in Auckland (+13), the NEWER one by a host in Los Angeles (-7):
        # compared as local text the older one always looks later
        _, _, older = await evaluate(engine, pins, V1, {3: 'failed'}, zone='Pacific/Auckland')
        _, _, newer = await evaluate(engine, pins, V1, zone='America/Los_Angeles')
        rig, job, _ = await evaluate(engine, pins, V2)
        async with engine.begin() as conn:
            _, baseline = await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, previous=V1)
        assert baseline == newer
        for report in (older, newer):     # the stamp is one zone-free instant, inside the digest
            assert report.report['completed_at'].endswith('+00:00')
        tampered = newer.model_copy(update={'report': {**newer.report, 'completed_at': '2000-01-01T00:00:00+00:00'}})
        with pytest.raises(ValueError):
            rollup(tampered, None)
    state_db.run(scenario)


@pytest.mark.postgres
def test_no_identical_pins_means_no_baseline_and_an_unverifiable_regression_gate(state_db):
    async def scenario(engine):
        pins = Pins()
        await evaluate(engine, pins.with_(fixture=('e' * 64, 'f' * 64)), V1)   # a different fixture only
        rig, job, _ = await evaluate(engine, pins, V2)
        view, current, baseline = await card(engine, rig, job, previous=V1)
        assert baseline is None and view['baseline'] is None
        assert view['gates']['raw']['regressions'] is False and view['gates']['eligible'] is False
        waived = rollup(current, None, (risk(current, None, ('regressions',)),), baseline_expected=True)
        assert waived['gates']['eligible'] is True      # a named risk may accept an unverifiable comparison
        first = await card(engine, rig, job)            # the first version has nothing to regress from
        assert first[0]['gates']['raw']['regressions'] is True and first[0]['gates']['eligible'] is True
    state_db.run(scenario)


@pytest.mark.postgres
def test_previous_version_must_be_an_earlier_version_of_the_same_agent(state_db):
    async def scenario(engine):
        rig, job, _ = await evaluate(engine, Pins(), V2)
        for bad in (V2, V1.model_copy(update={'name': 'other'}), V1.model_copy(update={'client_id': 'c9'})):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation):
                    await rows.read_rollup_inputs(conn, rig.scope, job.evaluation_id, previous=bad)
    state_db.run(scenario)


# scope ---------------------------------------------------------------------------------------------
@pytest.mark.postgres
def test_foreign_scope_cannot_read_another_report_or_baseline(state_db):
    async def scenario(engine):
        pins = Pins()
        await evaluate(engine, pins, V1)
        rig, job, _ = await evaluate(engine, pins, V2)
        for scope in (rig.scope.model_copy(update={'client_id': 'c2'}),
                      rig.scope.model_copy(update={'tenant_id': 't2'}),
                      rig.scope.model_copy(update={'subject_id': 'u2'}),
                      rig.scope.model_copy(update={'workspace_id': uuid4().hex})):
            for previous in (None, V1):
                async with engine.begin() as conn:
                    with pytest.raises(GuardViolation):
                        await rows.read_rollup_inputs(conn, scope, job.evaluation_id, previous=previous)
        # a job the foreign tenant owns is not a baseline even for the right agent versions and pins
        await evaluate(engine, pins.with_(scope={**pins.scope, 'tenant_id': 't2'}), V1, {1: 'failed'})
        view, _, baseline = await card(engine, rig, job, previous=V1)
        assert baseline is not None and baseline.report['pins']['scope']['tenant_id'] == 't1'
        assert view['regressions'] == []
    state_db.run(scenario)
