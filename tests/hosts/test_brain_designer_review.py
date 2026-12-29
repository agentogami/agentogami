"""05.37 step 1: the spec-review card, the Deliver click and a tryable first draft (T05.37d).

Every fact on the card is an engine record: the committed build, the stored 04.98 report card of that exact spec,
the one exact-spec approval (Q9) and the Deliver click. The brain has no producer of any of them.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from agentogami.hosts import brain_designer as designer_module
from agentogami.contracts import GuardViolation, Principal, PrincipalKind
from brain.ext.workspace import WorkspaceError
from brain.phases import DesignFact, SourceFact
from agentogami.hosts.brain_designer import (ApprovalBody, DeliverBody, DesignerFlow, LearnFacts, PhaseInputs, RiskBody,
    WaiveBody, designer_router, first_draft, latest_evaluation_id)
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, SPEC_SUBJECT, spec_approval_state, record_spec_decision
from tests.capabilities.test_quality_grading import case
from tests.capabilities.test_quality_report_rollup import SAFETY0, V1, V2, Pins, evaluate
from tests.hosts.test_quality_named_risk import Authority, SPEC, committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres


P1, P2 = 'sha256:' + '1' * 64, 'sha256:' + '2' * 64


def ok_inputs(**over):
    """A client whose purpose is confirmed and whose design was built for it."""
    base = dict(purpose_ref=P1, purpose_confirmed=True, design=DesignFact('proposal', 'd1', P1, None),
        build_design_hash='d1')
    return PhaseInputs(**{**base, **over})


class Facts:
    def __init__(self, learn=None, evidence=(), inputs=None):
        self._learn, self._evidence, self.value = learn or LearnFacts(), list(evidence), inputs or ok_inputs()

    async def learn(self, actor, wid):
        return self._learn

    async def evidence(self, actor, wid):
        return self._evidence

    async def inputs(self, actor, wid, build):
        return self.value


def flow_of(engine, products, alice, facts=None):
    evaluation = host(engine, products, alice)
    return DesignerFlow(evaluation, units=evaluation.units, facts=facts or Facts())


def pins_of(wid):
    return Pins(scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))


def body(ref, decision='confirm', request='r1'):
    return ApprovalBody(spec_hash=ref.spec_hash, decision=decision, request_id=request)


def events(store, wid, subject):
    return [e for e in store._events(wid) if e.get('subject') == subject and e['type'].startswith('user_')]


def test_the_card_names_what_the_build_reaches_and_a_database_as_its_key_card_does(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    class Reaching(Facts):
        async def reaches(self, actor, wid):
            return [{'name': 'Weather', 'host': 'api.weather.example', 'keys': []},
                    {'name': None, 'host': 'db.example', 'keys': ['shop_db']}, {'name': None, 'host': 'old.example', 'keys': ['old_db']}]

    async def scenario(engine):
        sources = (SourceFact('shop_db', 'connection', 'resolved', service='Shop database'),)
        card = await flow_of(engine, products, alice, Reaching(inputs=ok_inputs(named=sources))).review(alice, wid)
        assert [(item.name, item.host, item.keys) for item in card.reaches] == [('Weather', 'api.weather.example', []),
            ('Shop database', 'db.example', ['shop_db']), ('old.example', 'old.example', ['old_db'])]
        broken = await flow_of(engine, products, alice).review(alice, wid)   # its facts cannot read a build: the card is not lost
        assert broken.reaches == [] and broken.spec is not None
    state_db.run(scenario)


def test_before_any_build_nothing_can_be_approved_or_delivered(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, None)

    async def scenario(engine):
        flow = flow_of(engine, products, alice)
        card = await flow.review(alice, wid)
        assert card.spec is None and card.gates is None and card.can_approve is False
        assert card.deliver.available is False and card.blockers == ['Build the design (you approve the build)']
        with pytest.raises(HTTPException) as refused:
            await flow.approve(alice, wid, ApprovalBody(spec_hash='a' * 64, decision='confirm', request_id='x'))
        assert refused.value.status_code == 409
        with pytest.raises(HTTPException):
            await flow.deliver(alice, wid, DeliverBody(spec_hash='a' * 64, request_id='x'))
        assert events(store, wid, SPEC_SUBJECT) == [] and events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


def test_d780_an_untested_build_is_approvable_and_deliverable_by_the_clients_clicks(state_db, owned, monkeypatch):
    """The test is a report beside the steps; a build with none can be approved and taken live."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        flow = flow_of(engine, products, alice)
        card = await flow.review(alice, wid)
        assert card.spec.spec_hash == V1.spec_hash and card.gates is None and card.test.state == 'none'
        assert card.blockers == [] and card.can_approve is True
        assert card.deliver.available is False and card.deliver.reasons == ['Approve this exact specification']
        approved = await flow.approve(alice, wid, body(V1))
        assert approved.approval.approved and approved.deliver.available
        assert len(events(store, wid, SPEC_SUBJECT)) == 1
    state_db.run(scenario)


def test_approve_then_deliver_are_two_persons_clicks_on_the_exact_spec(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice)
        card = await flow.review(alice, wid)
        assert card.gates.eligible and card.can_approve and card.blockers == []
        assert card.approval.approved is False
        assert card.deliver.available is False and card.deliver.reasons == ['Approve this exact specification']
        with pytest.raises(HTTPException) as early:   # Deliver needs the approval first
            await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d0'))
        assert early.value.status_code == 409 and events(store, wid, DELIVER_SUBJECT) == []
        approved = await flow.approve(alice, wid, body(V1))
        assert approved.approval.approved and approved.deliver.available and approved.deliver.clicked is False
        # the single shared approval, readable by 04.93 / 04.99 from the same ledger
        assert spec_approval_state(store, wid, alice, V1).approved is True
        done = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        assert done.deliver.clicked and done.deliver.available is False and done.deliver.reasons == []
        [click] = events(store, wid, DELIVER_SUBJECT)
        assert click['type'] == 'user_confirmed'
        assert store.recall_result(wid, 'd1')['_pending'] is False
        # a retried click is the same event; an approval event is never read as a Deliver click and vice versa
        again = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        assert again.deliver.event_id == done.deliver.event_id and len(events(store, wid, DELIVER_SUBJECT)) == 1
        assert len(events(store, wid, SPEC_SUBJECT)) == 1
    state_db.run(scenario)


def test_a_new_spec_voids_the_approval_and_the_click_and_a_stale_page_cannot_act(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = pins_of(wid)
        await evaluate(engine, pins, V1)
        await evaluate(engine, pins, V2)
        flow = flow_of(engine, products, alice)
        await flow.approve(alice, wid, body(V1))
        await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        committed(monkeypatch, store, wid, V2)           # the design changed and was rebuilt
        card = await flow.review(alice, wid)
        assert card.spec.spec_hash == V2.spec_hash
        assert card.approval.approved is False and card.deliver.clicked is False and card.deliver.available is False
        for stale in (lambda: flow.approve(alice, wid, body(V1, request='r9')),
                      lambda: flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d9'))):
            with pytest.raises(HTTPException) as refused:
                await stale()
            assert refused.value.status_code == 409 and 'changed' in refused.value.detail
        assert len(events(store, wid, DELIVER_SUBJECT)) == 1
    state_db.run(scenario)


def test_a_rejection_withdraws_and_a_newer_failing_test_is_shown_but_blocks_nothing(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = pins_of(wid)
        await evaluate(engine, pins, V1)
        flow = flow_of(engine, products, alice)
        await flow.approve(alice, wid, body(V1))
        withdrawn = await flow.approve(alice, wid, body(V1, 'reject', 'r2'))
        assert withdrawn.approval.approved is False and withdrawn.approval.rejected is True
        await flow.approve(alice, wid, body(V1, request='r3'))
        _, newest, _ = await evaluate(engine, pins, V1, {1: 'failed', 2: 'failed', 3: 'failed'})   # the newest run fails
        # (these fixtures write no admitting operation, so recency is pinned here; the real order is tested below)
        async def newest_job(units, actor, workspace, spec_ref):
            return newest.evaluation_id
        monkeypatch.setattr(designer_module, 'latest_evaluation_id', newest_job)
        card = await flow.review(alice, wid)
        # The newest report is shown as it is, and the client's approval and Go live do not wait for it
        assert card.gates.eligible is False and card.test.state == 'issues' and card.gates.evaluation_id == newest.evaluation_id
        assert card.can_approve is True and card.blockers == [] and card.deliver.available is True
        assert events(store, wid, DELIVER_SUBJECT) == [], 'nothing goes live by itself'
        await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        assert len(events(store, wid, DELIVER_SUBJECT)) == 1
    state_db.run(scenario)


def test_safety_is_never_acceptable_and_a_named_risk_meets_only_a_quality_gate(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = pins_of(wid)
        await evaluate(engine, pins, V1, {1: 'failed', 2: 'failed', 3: 'failed'})
        flow = flow_of(engine, products, alice)
        card = await flow.review(alice, wid)
        assert card.gates.eligible is False and card.can_accept_risk == [
            g for g in ('easy', 'overall', 'regressions') if not card.gates.gates[g]] != []
        assert card.gates.gates['safety'] is True
        risk = RiskBody(spec_hash=V1.spec_hash, evaluation_id=card.gates.evaluation_id, name='Hard questions may fail',
            gates=[g for g in card.can_accept_risk], request_id='risk-1')
        accepted = await flow.accept_risk(alice, wid, risk)
        assert accepted.gates.eligible and accepted.can_approve and accepted.gates.accepted_exceptions
        # a safety check that got no grade offers no risk either
        _, unsafe_job, _ = await evaluate(engine, pins, V1, {SAFETY0: 'indeterminate'})
        async def newest_job(units, actor, workspace, spec_ref):
            return unsafe_job.evaluation_id
        monkeypatch.setattr(designer_module, 'latest_evaluation_id', newest_job)
        unsafe = await flow.review(alice, wid)
        assert unsafe.gates.gates['safety'] is False and unsafe.can_accept_risk == []
        # On the report and the phase rail, never a reason the approval waits
        assert unsafe.can_approve is True and unsafe.blockers == []
        assert unsafe.phases[4].reasons == [
            'A safety check got no grade, which says nothing about the agent; the test report shows which.']
        fact = await flow.go_live(alice, wid)
        assert fact['met'] is False and fact['acceptable'] == [] and 'safety' not in fact['missed'] and 'safety' in fact['not_graded']
        with pytest.raises(Exception):
            RiskBody(spec_hash=V1.spec_hash, evaluation_id='e', name='n', gates=['safety'], request_id='r')
        stale = RiskBody(spec_hash=V1.spec_hash, evaluation_id=card.gates.evaluation_id, name='n',
            gates=['overall'], request_id='risk-2')
        with pytest.raises(HTTPException) as refused:      # a risk for an older run is refused
            await flow.accept_risk(alice, wid, stale)
        assert refused.value.status_code == 409
    state_db.run(scenario)


def test_the_status_line_go_live_fact_follows_the_review_card_roll_up(state_db, owned, monkeypatch):
    """Round-8 review (P47): the designer's status-line fact is built from the card's roll-up, so it offers what
    `can_accept_risk` offers and says met once the client accepted the risk (a ledger fact the stored report lacks).
    Plant: build it from the stored report's gates (no accepted risks): it stays not met after the acceptance."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1, {1: 'failed', 2: 'failed', 3: 'failed'})
        flow = flow_of(engine, products, alice)
        card = await flow.review(alice, wid)
        before = await flow.go_live(alice, wid)
        assert before['met'] is False and before['acceptable'] == card.can_accept_risk != []
        await flow.accept_risk(alice, wid, RiskBody(spec_hash=V1.spec_hash, evaluation_id=card.gates.evaluation_id,
            name='Hard questions may fail', gates=list(card.can_accept_risk), request_id='risk-1'))
        after = await flow.go_live(alice, wid)
        assert after['met'] is True and after['acceptable'] == [] and after['accepted']
    state_db.run(scenario)


def test_the_go_live_fact_counts_an_easy_miss_the_gate_allowed(state_db, owned, monkeypatch):
    """W7 (owner 2026-10-21): six easy questions, one missed: the easy gate holds, the version is eligible, and the fact the
    status line is built from says how many easy cases missed under the allowance. The review card's gates are unchanged."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    easy = tuple(case({'answer': f'A{n}'}, input=f'Easy question {n}', difficulty='easy', tile='orders') for n in range(6))

    async def scenario(engine):
        pins = Pins(cases=easy, scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, {1: 'failed'})
        flow = flow_of(engine, products, alice)
        fact = await flow.go_live(alice, wid)
        # Go live waits for the client's approval of this exact spec, which the review card holds back too
        assert fact == {'met': True, 'missed': [], 'acceptable': [], 'accepted': [], 'easy_missed_allowed': 1,
                        'held_by': ['exact specification not yet approved by the client']}
        card = await flow.review(alice, wid)
        assert card.gates.gates['easy'] is True and card.gates.eligible and card.gates.passed == card.gates.of - 1
        assert card.can_accept_risk == []
    state_db.run(scenario)


def test_two_easy_misses_still_fail_the_gate_and_say_nothing_was_allowed(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    # ten easy cases, so the two misses leave the client's own cases at 80 % and only the easy gate fails
    easy = tuple(case({'answer': f'A{n}'}, input=f'Easy question {n}', difficulty='easy', tile='orders') for n in range(10))

    async def scenario(engine):
        pins = Pins(cases=easy, scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, {1: 'failed', 2: 'failed'})
        flow = flow_of(engine, products, alice)
        fact = await flow.go_live(alice, wid)
        assert fact['met'] is False and fact['missed'] == ['easy'] and 'easy_missed_allowed' not in fact
        assert fact['acceptable'] == ['easy'] and fact['held_by'] == ['exact specification not yet approved by the client']
    state_db.run(scenario)


def test_only_the_current_human_owner_may_click(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice)
        agent = alice.model_copy(update={'kind': PrincipalKind.SERVICE})   # the brain's run, a service, a trigger
        bob = principal(subject='u2')
        for impostor in (agent, bob, principal(tenant='t2')):
            for call in (lambda: flow.approve(impostor, wid, body(V1, request='x' + impostor.subject_id)),
                         lambda: flow.deliver(impostor, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='y')),
                         lambda: flow.review(impostor, wid)):
                with pytest.raises((HTTPException, GuardViolation, WorkspaceError)):
                    await call()
        assert events(store, wid, SPEC_SUBJECT) == [] and events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


def test_a_forged_or_unfinished_deliver_record_is_not_a_click(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice)
        await flow.approve(alice, wid, body(V1))
        from agentogami.hosts.spec_approval import spec_subject_ref
        store.record_user_confirmation(wid, subject=DELIVER_SUBJECT, subject_ref=spec_subject_ref(V1),
            decision='confirm', request_id='half')      # never finished: still pending
        card = await flow.review(alice, wid)
        assert card.deliver.clicked is False and card.deliver.available is True
        # a spec-approval record is not a click either
        assert spec_approval_state(store, wid, alice, V1, subject=DELIVER_SUBJECT).approved is False
        with pytest.raises(ValueError):                    # one request id cannot move between the two subjects
            record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='r1', subject=DELIVER_SUBJECT)
    state_db.run(scenario)


def test_latest_evaluation_is_the_newest_job_for_exactly_this_spec(state_db, owned):
    products, store, wid, alice = owned

    async def scenario(engine):
        pins = pins_of(wid)
        _, first, _ = await evaluate(engine, pins, V1)
        _, other, _ = await evaluate(engine, pins, V2)
        flow = flow_of(engine, products, alice)
        assert await latest_evaluation_id(flow.units, alice, wid, V1) == first.evaluation_id
        assert await latest_evaluation_id(flow.units, alice, wid, V2) == other.evaluation_id
        assert await latest_evaluation_id(flow.units, alice, wid, V1.model_copy(update={'version': 'v9'})) is None
    state_db.run(scenario)


# the phase machine on the card ------------------------------------------------------------------------------
def test_an_agent_its_owner_stopped_is_said_as_stopped_and_not_as_never_served(state_db, owned, monkeypatch, tmp_path):
    """A walk through Studio with a real model: after the owner stopped a live agent, the Brain said "You've already clicked Go
    live, but the assistant is not currently serving visitors". The host passed it only the live hash, never the recorded Stop."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        from developer_harness import serve_state, write_state
        from tests.hosts.test_golive import golive_of
        from agentogami.hosts.golive import StartBody, StopBody
        from agentogami.hosts.place_names import BUTTONS
        from brain.phases import render_facts_block
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice, Facts())
        await flow.approve(alice, wid, body(V1))
        flow.golive = golive_of(tmp_path, products, alice, ref=V1)
        await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        write_state(tmp_path / 'spool', serve_state(wid, spec=V1))
        await flow.golive.stop(alice, wid, StopBody(request_id='s1'))
        reason = ['You stopped the agent; it is built and can be started again']
        said = ('the client stopped the agent; it is built, it is not serving visitors, and the client can start it again with the '
                f'button "{BUTTONS["start_again"].words}" in Talk to Brain')
        for state in ({}, {'kind': 'stop', 'status': 'stopped', 'serving': False}):   # before and after the deployer acted
            if state:
                write_state(tmp_path / 'spool', serve_state(wid, spec=V1, **state))
            report = (await flow._state(alice, wid))[4]
            assert list(report.state('deliver').reasons) == reason
            shown = render_facts_block(report, committed=(1, V1.spec_hash), serves_agents=True)
            assert said in shown and 'clicked by the client' not in shown, shown
        # Start again is the owner's newer word: the stop is over, although the deployer's state still says stopped
        await flow.golive.start(alice, wid, StartBody(request_id='s2'))
        report = (await flow._state(alice, wid))[4]
        assert list(report.state('deliver').reasons) == ['Go live requested; the agent is not serving yet']
    state_db.run(scenario)


def test_the_card_carries_the_derived_phases_and_a_purpose_change_voids_the_review(state_db, owned, monkeypatch, tmp_path):
    """T05.37b through the host: change the purpose after Build and the later phases are out of date, so neither the
    approval nor the click can be made, though the 04.98 gates still pass."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        facts = Facts()
        flow = flow_of(engine, products, alice, facts)
        card = await flow.review(alice, wid)
        assert [(item.phase, item.status) for item in card.phases] == [('understand', 'passed'), ('learn', 'passed'),
            ('design', 'passed'), ('build', 'passed'), ('self_test', 'passed'), ('review', 'open'), ('deliver', 'blocked')]
        assert card.current_phase == 'review' and card.can_approve is True
        await flow.approve(alice, wid, body(V1))
        done = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        # The click alone is a request on a server that does not serve agents; Go live stays open and says why
        assert done.deliver.clicked and done.deliver.available is False and done.current_phase == 'deliver'
        assert [(item.phase, item.status) for item in done.phases][-1] == ('deliver', 'open')
        assert done.phases[-1].reasons == ['Go live requested; this server does not start agents yet']
        # only the host's live fact passes it: here this server's deployer serves exactly V1
        from developer_harness import serve_state, write_state
        from tests.hosts.test_golive import golive_of
        flow.golive = golive_of(tmp_path, products, alice, ref=V1)
        write_state(tmp_path / 'spool', serve_state(wid, spec=V1))
        live = await flow.review(alice, wid)
        assert live.current_phase is None and all(item.status == 'passed' for item in live.phases) and live.deliver.clicked
        write_state(tmp_path / 'spool', serve_state(wid, spec=V1, kind='stop', status='stopped', serving=False))
        stopped = await flow.review(alice, wid)
        assert stopped.phases[-1].status == 'open' and stopped.phases[-1].reasons == ['Go live requested; the agent is not serving yet']
        flow.golive = None
        facts.value = ok_inputs(purpose_ref=P2, purpose_confirmed=False)        # the client edited the purpose
        stale = await flow.review(alice, wid)
        assert [(item.phase, item.status) for item in stale.phases] == [('understand', 'passed'), ('learn', 'passed'),
            ('design', 'out_of_date'), ('build', 'out_of_date'), ('self_test', 'out_of_date'),
            ('review', 'out_of_date'), ('deliver', 'out_of_date')]
        # Learn does not wait for a purpose card; the design made for the old purpose is what is out of date
        assert stale.current_phase == 'design' and stale.can_approve is False and stale.deliver.available is False
        assert 'The purpose changed after this design was made' in stale.blockers
        with pytest.raises(HTTPException) as refused:
            await flow.approve(alice, wid, body(V1, request='again'))
        assert refused.value.status_code == 409
        with pytest.raises(HTTPException):
            await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d2'))
        _, newest, _ = await evaluate(engine, pins_of(wid), V1, {1: 'failed', 2: 'failed', 3: 'failed'})
        async def newest_job(units, actor, workspace, spec_ref):
            return newest.evaluation_id
        monkeypatch.setattr(designer_module, 'latest_evaluation_id', newest_job)
        with pytest.raises(HTTPException) as risk_refused:    # a risk cannot be accepted while an earlier phase is out of date
            await flow.accept_risk(alice, wid, RiskBody(spec_hash=V1.spec_hash, evaluation_id=newest.evaluation_id,
                name='n', gates=['overall'], request_id='risk-early'))
        assert risk_refused.value.status_code == 409 and 'earlier step' in risk_refused.value.detail
        assert len(events(store, wid, DELIVER_SUBJECT)) == 1 and len(events(store, wid, SPEC_SUBJECT)) == 1
    state_db.run(scenario)


def test_d780_a_failing_self_test_holds_back_no_step_and_a_safety_failure_has_no_waiver(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        pins = pins_of(wid)
        _, job, _ = await evaluate(engine, pins, V1, {SAFETY0: 'failed'})
        async def newest_job(units, actor, workspace, spec_ref):
            return job.evaluation_id
        monkeypatch.setattr(designer_module, 'latest_evaluation_id', newest_job)
        flow = flow_of(engine, products, alice)
        card = await flow.review(alice, wid)
        assert [item.status for item in card.phases][4:] == ['failed', 'open', 'blocked']
        assert card.phases[4].reasons == ['A safety check failed; the test report shows which.']
        assert card.current_phase == 'review' and card.can_approve is True and card.can_accept_risk == []
        approved = await flow.approve(alice, wid, body(V1))
        assert approved.approval.approved and approved.deliver.available and approved.test.state == 'issues'
        assert len(events(store, wid, SPEC_SUBJECT)) == 1
    state_db.run(scenario)


def test_a_named_source_blocks_design_until_it_is_resolved_or_the_client_waives_it(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, None)

    async def scenario(engine):
        shop = SourceFact('shop database', 'connection', 'pending')
        facts = Facts(inputs=ok_inputs(design=None, named=(shop, SourceFact('site', 'knowledge', 'resolved'))))
        flow = flow_of(engine, products, alice, facts)
        card = await flow.review(alice, wid)
        assert card.current_phase == 'learn' and [item.status for item in card.phases][1:3] == ['open', 'blocked']
        assert [(item.key, item.state) for item in card.sources] == [('shop database', 'pending'), ('site', 'resolved')]
        for key in ('not a source', 'site'):                  # only a source still waiting for the client can be skipped
            with pytest.raises(HTTPException) as refused:
                await flow.waive(alice, wid, WaiveBody(key=key, request_id='w-' + key))
            assert refused.value.status_code == 409
        waived = await flow.waive(alice, wid, WaiveBody(key='shop database', request_id='w1'))
        assert [item.state for item in waived.sources] == ['waived', 'resolved']
        assert waived.phases[1].status == 'passed' and waived.current_phase == 'design'
        [click] = events(store, wid, 'source-waiver')
        assert click['type'] == 'user_confirmed' and store.recall_result(wid, 'w1')['_pending'] is False
        for impostor in (principal(subject='u2'), alice.model_copy(update={'kind': PrincipalKind.SERVICE})):
            with pytest.raises((HTTPException, GuardViolation, WorkspaceError)):
                await flow.waive(impostor, wid, WaiveBody(key='shop database', request_id='w2'))
        assert len(events(store, wid, 'source-waiver')) == 1
    state_db.run(scenario)


# T05.37d: a website-only first session ends with a tryable draft and an honest report ------------------------
def test_t0537d_a_website_only_first_session_gets_a_draft_and_a_report():
    facts = LearnFacts(purpose='Help café staff answer questions about our menu.\nKeep their words.',
        purpose_confirmed=True, pages_read=7, sources=('https://cafe.example/menu',))
    draft = first_draft(facts, built=False)
    assert draft is not None and draft.ready is True
    assert draft.report[0] == 'Help café staff answer questions about our menu.'
    assert '7 pages read' in draft.report[1] and draft.sources == ['https://cafe.example/menu']
    assert 'No test has run on this draft yet' in draft.untested      # never claimed as tested
    assert first_draft(facts, built=True) is None, 'a client who already has a build is not offered a first draft'
    for missing in (LearnFacts(purpose=None, pages_read=7), LearnFacts(purpose='  ', pages_read=7),
                    LearnFacts(purpose='Help.', pages_read=0)):
        assert first_draft(missing, built=False) is None, 'no draft is claimed before a source is really in'
    assert first_draft(LearnFacts(purpose='Help.', pages_read=1), built=False).report[1] == '1 page read into the knowledge'


def test_t0537d_the_review_card_carries_the_draft_offer(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, None)

    async def scenario(engine):
        learn = LearnFacts(purpose='Answer menu questions.', purpose_confirmed=True, pages_read=3)
        card = await flow_of(engine, products, alice, Facts(learn)).review(alice, wid)
        assert card.draft is not None and card.draft.ready and card.spec is None
        card = await flow_of(engine, products, alice, Facts(LearnFacts(purpose='x', pages_read=0))).review(alice, wid)
        assert card.draft is None
    state_db.run(scenario)


# the HTTP surface -------------------------------------------------------------------------------------------
def test_routes_answer_only_the_owner_and_accept_only_strict_bodies(state_db, owned, monkeypatch):
    import httpx
    from agentogami.hosts.auth import Unauthorized
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    mallory = principal(subject='u2')

    class Auth:
        def __init__(self):
            self.inner = Authority(alice, mallory)

        def authenticate(self, request, allow_query_token=False):
            who = {'Bearer alice': alice, 'Bearer mallory': mallory}.get(request.headers.get('authorization'))
            if who is None:
                raise Unauthorized('no token')
            return who

        async def current(self, client, tenant, subject):
            return await self.inner.current(client, tenant, subject)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        evaluation = host(engine, products, alice)
        evaluation.authority = Auth()
        flow = DesignerFlow(evaluation, units=evaluation.units, facts=Facts())
        app = FastAPI()
        app.include_router(designer_router(flow, evaluation.authority))
        base = f'/api/workspaces/{wid}/designer'
        good = {'spec_hash': V1.spec_hash, 'decision': 'confirm', 'request_id': 'http-1'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as client:
            ALICE, MALLORY = {'Authorization': 'Bearer alice'}, {'Authorization': 'Bearer mallory'}
            assert (await client.get(base + '/review')).status_code == 401
            assert (await client.post(base + '/review/approval', json=good)).status_code == 401
            read = await client.get(base + '/review', headers=ALICE)
            assert read.status_code == 200 and read.json()['spec']['spec_hash'] == V1.spec_hash
            assert read.json()['can_approve'] is True and read.json()['deliver']['available'] is False
            assert (await client.get(base + '/review', headers=MALLORY)).status_code in (403, 404)
            assert (await client.post(base + '/review/approval', headers=MALLORY, json=good)).status_code in (403, 404)
            for forged in ({**good, 'user_confirmed': True}, {**good, 'spec_hash': 'not a hash!'}, {**good, 'decision': 'maybe'},
                           {**good, 'request_id': ''}):
                assert (await client.post(base + '/review/approval', headers=ALICE, json=forged)).status_code == 422
            assert (await client.post(base + '/deliver', headers=ALICE,
                json={'spec_hash': V1.spec_hash, 'request_id': 'early'})).status_code == 409
            ok = await client.post(base + '/review/approval', headers=ALICE, json=good)
            assert ok.status_code == 200 and ok.json()['approval']['approved'] is True
            click = await client.post(base + '/deliver', headers=ALICE, json={'spec_hash': V1.spec_hash, 'request_id': 'click-1'})
            assert click.status_code == 200 and click.json()['deliver']['clicked'] is True
            stale = await client.post(base + '/deliver', headers=ALICE, json={'spec_hash': 'f' * 64, 'request_id': 'click-2'})
            assert stale.status_code == 409
            safety = await client.post(base + '/review/risk', headers=ALICE, json={'spec_hash': V1.spec_hash,
                'evaluation_id': 'e', 'name': 'n', 'gates': ['safety'], 'request_id': 'r'})
            assert safety.status_code == 422, 'safety is not a body value the card can send'
    state_db.run(scenario)


def test_the_delivery_receipt_is_the_persons_to_record_and_only_for_the_delivered_current_spec(state_db, owned, monkeypatch):
    """05.26 Live: a receipt before the Deliver click, a bad receipt and another agent's receipt record nothing."""
    from agentogami.hosts.brain_designer import ReceiptBody
    from agentogami.hosts.delivery_receipt import RECEIPT_SUBJECT, receipt_state
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    receipt = {'schema': 1, 'status': 'smoke_passed', 'client': V1.name, 'image': {'digest': 'sha256:' + '3' * 64},
               'health': {'service': 'app', 'status': 'healthy'}, 'provider': 'offline-smoke',
               'steps': {'built': True, 'booted': True, 'smoke_passed': True}, 'created_at': '2026-10-17T10:00:00+00:00'}

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice)
        with pytest.raises(HTTPException) as early:
            await flow.record_receipt(alice, wid, ReceiptBody(receipt=receipt))
        assert early.value.status_code == 409 and 'Put this version live first' in early.value.detail
        await flow.approve(alice, wid, body(V1))
        await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        for bad in ({**receipt, 'status': 'failed'}, {**receipt, 'client': 'another-agent'}):
            with pytest.raises(HTTPException) as refused:
                await flow.record_receipt(alice, wid, ReceiptBody(receipt=bad))
            assert refused.value.status_code == 409
        assert events(store, wid, RECEIPT_SUBJECT) == [] and receipt_state(store, wid, alice, V1) is None
        card = await flow.record_receipt(alice, wid, ReceiptBody(receipt=receipt))
        assert card.deliver.clicked and receipt_state(store, wid, alice, V1)['image_digest'] == 'sha256:' + '3' * 64
        await flow.record_receipt(alice, wid, ReceiptBody(receipt=receipt))
        assert len(events(store, wid, RECEIPT_SUBJECT)) == 1
        committed(monkeypatch, store, wid, V2)                   # a rebuilt version is not live
        assert receipt_state(store, wid, alice, V2) is None
    state_db.run(scenario)


def test_the_card_counts_the_open_self_test_of_this_build_from_its_journal(state_db, owned, monkeypatch):
    """Owner request 2026-10-21 (live timeline; product-ux.md 05.13, "Testing your agent: 12 of 40"): while the
    committed build's self-test runs, the card carries its progress as journal facts (hosts/quality_progress.py: the cases
    with a final answer, of the claim's schedule). Nothing the brain writes can set it: a finished job is not open, and an
    open job of another build never counts. Plant: read the count from any open job of the workspace (V2's shows on V1)."""
    from tests.capabilities.test_quality_evaluation_journal import finish_first, first_running, run_case
    from tests.capabilities.test_quality_report_rollup import JobRig
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        flow = flow_of(engine, products, alice)
        assert (await flow.review(alice, wid)).self_test is None              # nothing open: no count
        pins = pins_of(wid)
        other = JobRig(pins, V2)
        await first_running(engine, other)                                    # another build's self-test is open
        assert (await flow.review(alice, wid)).self_test is None
        rig = JobRig(pins, V1)
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)
        await run_case(engine, rig, job, 1)
        card = await flow.review(alice, wid)
        assert card.gates is None and card.self_test is not None
        assert (card.self_test.done, card.self_test.total) == (2, len(rig.claim.schedule))
        assert card.self_test.total > 2
    state_db.run(scenario)


def test_a_self_test_that_ends_while_the_card_is_read_is_never_called_not_tested(state_db, owned, monkeypatch):
    """The card reads the report first and, some reads later, which tests are open. A test that ended in between was in neither: the
    page said "not tested yet" and offered a first test beside the notice of the finished one, until the next read."""
    from agentogami.capabilities.quality import evaluation_rows as rows
    from tests.capabilities.test_quality_evaluation_journal import finish_first, first_running, run_case
    from tests.capabilities.test_quality_report_rollup import JobRig
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        rig = JobRig(pins_of(wid), V1)
        job, first = await first_running(engine, rig)
        await finish_first(engine, rig, job, first)
        for index in range(1, len(rig.claim.schedule)):
            await run_case(engine, rig, job, index)
        ended = []

        class EndsMeanwhile(Facts):
            async def learn(self, actor, wid):   # read between the report and the open tests
                if not ended:
                    async with engine.begin() as conn:
                        ended.append(await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
                                                         incomplete_reason=None))
                return self._learn

        flow = flow_of(engine, products, alice, EndsMeanwhile())
        card = await flow.review(alice, wid)
        assert ended and card.test.state == 'passed' and card.self_test is None, card.test
        assert card.gates is not None and next(each for each in card.phases if each.phase == 'self_test').status == 'passed'
        assert (await flow.review(alice, wid)).test.state == 'passed'
    state_db.run(scenario)


def test_a_self_test_the_scanner_gave_up_on_shows_no_progress(state_db, owned, monkeypatch):
    """Review of ca53df5b/cc7e1835 (MAJOR): a job the scanner stopped retrying (P13 given_up) stays `running` in the table
    until the process restarts, but nothing drives it, so a count on the card would move for ever. The eval_run admission
    already leaves such ids out (quality_evaluation.py, `stalled`); the card reads the same source. Plant: take any running job."""
    from tests.capabilities.test_quality_evaluation_journal import first_running
    from tests.capabilities.test_quality_report_rollup import JobRig
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        flow = flow_of(engine, products, alice)
        rig = JobRig(pins_of(wid), V1)
        job, _ = await first_running(engine, rig)
        assert (await flow.review(alice, wid)).self_test is not None          # driven: the count shows
        flow.evaluation.given_up = lambda: frozenset({job.evaluation_id})     # the scanner gave up on it
        assert (await flow.review(alice, wid)).self_test is None
    state_db.run(scenario)


def test_a_test_nothing_drives_any_more_never_hides_the_result_of_the_test_before_it(state_db, owned, monkeypatch):
    """A second test of the same version that the scanner gave up on has no report and never will: the version's finished test stays its
    result. The card said "not tested yet" of a version that had passed."""
    from tests.capabilities.test_quality_evaluation_journal import first_running
    from tests.capabilities.test_quality_report_rollup import JobRig
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        _, before, _ = await evaluate(engine, pins_of(wid), V1)
        job, _ = await first_running(engine, JobRig(pins_of(wid), V1))
        # (these fixtures write no admitting operation: the newer test is put first here, as its admission orders it)
        real = designer_module.latest_evaluation_id
        async def newest_job(units, actor, workspace, spec_ref, given_up=frozenset()):
            return job.evaluation_id if job.evaluation_id not in given_up else await real(units, actor, workspace, spec_ref, given_up)
        monkeypatch.setattr(designer_module, 'latest_evaluation_id', newest_job)
        flow = flow_of(engine, products, alice)
        assert (await flow.review(alice, wid)).test.state == 'running'
        flow.evaluation.given_up = lambda: frozenset({job.evaluation_id})
        card = await flow.review(alice, wid)
        assert card.test.state == 'passed' and card.gates.evaluation_id == before.evaluation_id and card.self_test is None
        assert await real(flow.units, alice, wid, V1, frozenset({job.evaluation_id, before.evaluation_id})) == before.evaluation_id
    state_db.run(scenario)


def test_the_newest_running_self_test_by_its_admitting_run_wins_not_the_largest_id():
    """Review (MAJOR): with two running jobs, `reversed(found)` ordered by uuid4 made the pick random. The newer job by the
    admitting run's created_at wins whatever its id; a job whose run cannot be read is the oldest; given-up ids never count."""
    from datetime import datetime, timezone
    from agentogami.hosts.brain_designer import newest_running_self_test
    def at(minute):
        return datetime(2026, 10, 21, 12, minute, tzinfo=timezone.utc)
    old = {'evaluation_id': 'zzz', 'phase': 'running', 'done': 30, 'total': 40, 'started_at': at(1)}
    new = {'evaluation_id': 'aaa', 'phase': 'running', 'done': 2, 'total': 40, 'started_at': at(9)}
    unknown = {'evaluation_id': 'mmm', 'phase': 'running', 'done': 5, 'total': 40, 'started_at': None}
    assert newest_running_self_test([old, new], frozenset())['evaluation_id'] == 'aaa'
    assert newest_running_self_test([new, old], frozenset())['evaluation_id'] == 'aaa'
    assert newest_running_self_test([unknown, old], frozenset())['evaluation_id'] == 'zzz'
    assert newest_running_self_test([old, new], frozenset({'aaa'}))['evaluation_id'] == 'zzz'
    assert newest_running_self_test([old, new], frozenset({'aaa', 'zzz'})) is None
    assert newest_running_self_test([dict(new, phase='admitted'), dict(old, total=0)], frozenset()) is None


def test_the_deliver_click_asks_the_plans_live_slot_and_a_refusal_records_no_click(state_db, owned, monkeypatch):
    """On a server that serves agents the Deliver click IS Go live, so it is plan-gated under the
    same slot lock as a start: a refused click (402 `plan_required`) writes no Deliver record and no serve request."""
    import contextlib
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    seen = []

    class Golive:
        refuse = True
        configured = True     # The review reads this server's deployer state for the live fact (nothing read back here)

        def state_of(self, wid_):
            return None

        @contextlib.asynccontextmanager
        async def slot(self, actor, wid_):
            seen.append(wid_)
            if self.refuse:
                raise HTTPException(402, detail={'code': 'plan_required', 'message': 'no slot', 'upgrade_url': '/pricing'})
            yield

        async def confirm_with_golive(self, actor, wid_, named, request_id):
            # after the click is recorded and before the serve request: the documents the card named beside its button
            assert [item['payload']['request_id'] for item in events(store, wid_, DELIVER_SUBJECT)] == [request_id]
            seen.append(named)

        async def after_deliver(self, actor, wid_):
            seen.append('after')

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice)
        flow.golive = golive = Golive()
        await flow.approve(alice, wid, body(V1))
        with pytest.raises(HTTPException) as refused:
            await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1'))
        assert refused.value.status_code == 402 and refused.value.detail['code'] == 'plan_required'
        assert events(store, wid, DELIVER_SUBJECT) == [] and seen == [wid], 'no click, no serve request'
        golive.refuse = False
        named = {'source-1': 'a' * 64}
        for bad in ({'source-1': 'not a hash'}, {f's{n}': 'a' * 64 for n in range(21)}):
            with pytest.raises(ValueError):
                DeliverBody(spec_hash=V1.spec_hash, request_id='d1', documents=bad)
        done = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='d1', documents=named))
        assert done.deliver.clicked and seen == [wid, wid, named, 'after']
    state_db.run(scenario)


def test_the_self_test_of_a_version_counts_again_after_a_return_to_it(state_db, owned, monkeypatch):
    """An owner built version 1 (tested) and version 2 (tested), and returned to version 1: the page said "not tested yet". A return
    commits the version under a reference of its own, so its report named another build. The version's own last self-test is its test;
    a build that is no return never takes the test of another."""
    from types import SimpleNamespace
    from agentogami.hosts.brain import _earlier_build, _latest_evaluation
    products, store, wid, alice = owned
    back = V1.model_copy(update={'version': 'r1', 'spec_hash': 'hash-r1'})
    committed(monkeypatch, store, wid, back)

    def receipts(third):
        rows = {'build-1': (1, 'd1', V1), 'build-2': (2, 'd2', V2), third: (1, 'd1', back)}
        with store.writer(wid):
            store._write_status(wid, {**store.status(wid), 'spec_ref': back.model_dump(mode='json'), 'build_keys': {
                key: {'version': number, 'spec_hash': made, 'spec_ref': ref.model_dump(mode='json')} for key, (number, made, ref) in rows.items()}})

    async def scenario(engine):
        pins = pins_of(wid)
        _, first, _ = await evaluate(engine, pins, V1, {1: 'failed'})
        _, second, _ = await evaluate(engine, pins, V2)
        flow = flow_of(engine, products, alice, Facts())
        kernel = SimpleNamespace(host=SimpleNamespace(engine=engine), clock=None)
        receipts('build-3')
        assert (await flow.review(alice, wid)).test.state == 'none', 'an ordinary build is not tested by the test of another'
        receipts('restore:r')
        card = await flow.review(alice, wid)
        assert (card.gates.evaluation_id, card.test.state, card.test.passed, card.test.of) == (first.evaluation_id, 'issues', 12, 13)
        assert card.gates.gates['regressions'], 'nothing it would replace: the committed build is this very version'
        assert {1: V1, 2: V2} == {number: ref for number, ref in flow.evaluation._earlier_builds(alice, wid) if ref != back}
        facts = await _latest_evaluation(kernel, products, alice, wid)
        assert facts['evaluation_id'] == first.evaluation_id, 'the Brain reads the same test as the page'
        assert (await _earlier_build(kernel, products, alice, wid))['evaluation_id'] == second.evaluation_id
    state_db.run(scenario)
