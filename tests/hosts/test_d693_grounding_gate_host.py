"""on the real routes (study ra2-uc22b): a case whose own criteria all passed and which only the platform's fact check held back
no longer counts against `overall`; it is its own gate, `grounding`, which the client may accept by name on the review card.
A report, never a condition: Go live and (after it) the export do not wait for it.

The report is a real stored report (the 98-J journal writers and `complete()`), the ledger is the workspace ledger, and every click
goes through the designer's HTTP routes. Postgres, offline.
"""
import pytest
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.grading import JudgeCriterion, JudgeVerdict
from agentogami.capabilities.quality.models import digest
from agentogami.hosts.brain_designer import DesignerFlow
from agentogami.hosts.quality_evaluation import RISK_SUBJECT
from agentogami.hosts.quality_judge import judged_grade
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from brain.ext.workspace import WorkspaceError
from tests.capabilities.test_quality_grading import case
from tests.capabilities.test_quality_report_rollup import V1, JobRig, Pins, evaluate
from tests.hosts.test_brain_designer_review import Facts, events
from tests.hosts.test_d650_client_request_gate_host import ALICE, _deliver, _review, app_of
from tests.hosts.test_quality_judge import JUDGED, observed
from tests.hosts.test_quality_named_risk import committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres

OWN = tuple(case({'answer': f'A{n}'}, input=f'Q{n} hard', difficulty='hard', tile='orders') for n in range(5))
# regression data, shortened from run 2's last full test (2e8b530e, case 28fc): a Day 4 email that says "a few days ago"
SAID = 'I wrote to you a few days ago about the spring webinar.'
REASON = 'It says "a few days ago", a time the passages do not give.'
GROUNDING_ONLY = {0: 'grounding', 1: 'grounding'}    # 3 of 5 by the full result (60 %): before `overall` was unmet


@pytest.fixture
def judged(monkeypatch):
    """The rig's grade for the result 'grounding': the judge's grade of a case whose own criterion passed and whose platform fact
    check failed, with the quote it gave."""
    original = JobRig.grade

    def grade(self, index, result='passed', **kwargs):
        if result != 'grounding':
            return original(self, index, result, **kwargs)
        return original(self, index, 'failed', **kwargs).model_copy(update={
            'mode': 'judge', 'own_result': 'passed', 'fact_check': 'missed', 'platform_quote': SAID,
            'evidence': ('passed: "It answers A0."', 'passed: "English."', 'failed: "' + REASON.replace('"', '\\"') + '"')})
    monkeypatch.setattr(JobRig, 'grade', grade)


def pins_of(wid):
    return Pins(cases=OWN, scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))


def test_the_judges_grade_keeps_the_sentence_it_objected_to_only_for_a_platform_only_miss():
    approved = case({'criteria': ['Says the order is cancelled.']}, kind='question')

    def grade(*criteria):
        return judged_grade(approved, observed(), settings=JUDGED, extra=2, verdict=JudgeVerdict(criteria=tuple(
            JudgeCriterion(result=result, reason='r', quote=quote) for result, quote in criteria)))
    miss = grade(('passed', 'Order A is cancelled.'), ('passed', 'Order A'), ('failed', 'today it is open'))
    assert (miss.result, miss.own_result, miss.platform_quote) == ('failed', 'passed', 'today it is open')
    own = grade(('failed', 'Order A'), ('passed', 'Order A'), ('failed', 'today it is open'))
    assert own.own_result == 'failed' and own.platform_quote is None
    clean = grade(('passed', 'Order A is cancelled.'), ('passed', 'Order A'), ('passed', 'Order A'))
    assert clean.platform_quote is None and 'platform_quote' not in clean.model_dump(mode='json')


def test_the_card_lists_each_grounding_case_and_go_live_and_then_the_export_do_not_wait_for_it(state_db, owned, monkeypatch,
                                                                                                 judged):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1, GROUNDING_ONLY)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            gates = card['gates']
            assert gates['gates']['overall'] is True and gates['gates']['grounding'] is False
            assert gates['eligible'] is False and card['can_accept_risk'] == ['grounding']
            assert gates['grounding'][0] == {'id': digest(OWN[0]), 'question': 'Q0 hard', 'quote': SAID, 'reason': REASON,
                                         'outcome': 'missed'}
            assert len(gates['grounding']) == 2
            # the line a model reads (gate_now, the blockers) is one fixed sentence, never a case's words
            line = next(item for item in gates['failing'] if item.startswith("the platform's fact check"))
            assert SAID not in line and 'Q0 hard' not in line and REASON not in line
            flow = DesignerFlow(host(engine, products, alice), units=host(engine, products, alice).units, facts=Facts())
            with pytest.raises(HTTPException) as export:     # Before Go live the export is refused, by that reason alone
                await flow.export_gate(alice, wid)
            assert export.value.status_code == 409 and 'press Go live' in export.value.detail
            assert (await _deliver(client, wid, 'go-live-1')).status_code == 200
            spec_ref, quality = await flow.export_gate(alice, wid)
            assert spec_ref == V1 and quality['eligible'] is False and quality['delivered'] is True
        assert len(events(store, wid, DELIVER_SUBJECT)) == 1
    state_db.run(scenario)


def test_only_the_clients_named_risk_on_this_report_meets_grounding_and_a_new_self_test_needs_a_new_one(state_db, owned,
                                                                                                         monkeypatch, judged):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        pins = pins_of(wid)
        _, first, _ = await evaluate(engine, pins, V1, GROUNDING_ONLY)
        with pytest.raises(WorkspaceError):     # invariant 1: a tool or helper cannot write the client's acceptance
            store.record_event(wid, 'user_confirmed', {'subject': RISK_SUBJECT, 'gates': ['grounding']})
        async with app_of(engine, products, alice) as client:
            risk = {'spec_hash': V1.spec_hash, 'evaluation_id': first.evaluation_id, 'request_id': 'risk-1',
                    'name': 'Go live with the answers the fact check objected to', 'gates': ['grounding']}
            forged = await client.post(f'/api/workspaces/{wid}/designer/review/risk', headers=ALICE,
                                       json={**risk, 'user_confirmed': True})
            assert forged.status_code == 422
            assert (await _review(client, wid))['gates']['eligible'] is False
            accepted = await client.post(f'/api/workspaces/{wid}/designer/review/risk', headers=ALICE, json=risk)
            assert accepted.status_code == 200, accepted.text
            card = accepted.json()
            assert card['gates']['eligible'] is True and card['gates']['accepted_exceptions'] == ['grounding']
            assert card['deliver']['available'] is True
        # invariant 3: the next self-test's report has its own sha256, and the acceptance of the first does not apply to it
        _, second, b = await evaluate(engine, pins, V1, GROUNDING_ONLY)
        assert b.sha256 != card['gates']['report_sha256']
        view = await host(engine, products, alice).report_card(alice, wid, second.evaluation_id)
        assert view['gates']['raw']['grounding'] is False and view['gates']['eligible'] is False
        assert view['gates']['accepted_exceptions'] == []
    state_db.run(scenario)
