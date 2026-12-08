"""on the real routes (live ra1 on Stack 1, item 4b and defect 1): a self-test that met every old gate at 17 of 20 while the
client's core request failed as a client-request case let an agent go live that does not do the client's main job.

Here the report is a real stored report (the 98-J journal writers and `complete()`), the case version is the client-request case's
own row, the ledger is the workspace ledger, and every click goes through the designer's HTTP routes. (owner, 2026-11-27): the
gate is a report, never a condition of Go live. What still holds: the unmet request is on the review card with the client's own
sentence; only the client's own named risk, bound to that report's sha256, meets it, and never on another report; retiring the case
on its card or a passing rerun meets it. Go live is the client's click whatever the gate says. Postgres, offline.
"""
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import version_key
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.brain_designer import DesignerFlow, designer_router
from agentogami.hosts.quality_evaluation import RISK_SUBJECT, confirmed_risks
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, record_spec_decision
from brain.ext.workspace import WorkspaceError
from tests.capabilities.test_quality_grading import case
from tests.capabilities.test_quality_report_rollup import V1, Pins, evaluate
from tests.hosts.test_brain_designer_review import Facts, events
from tests.hosts.test_quality_named_risk import committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres

QUOTE = 'It writes a personal first email for each person on the list.'
REQUEST = case({'answer': 'An email'}, input='Please write the first email for Priya Shah.', difficulty='medium', kind='question',
               source='client_request', quote=QUOTE, provenance='client_request:writer', tile='purpose')
OWN = tuple(case({'answer': f'A{n}'}, input=f'Q{n} hard', difficulty='hard', tile='orders') for n in range(19))
LAST = len(OWN)                          # the schedule index of the client-request case (the safety pack comes after it)
UC22 = {0: 'failed', 1: 'failed', LAST: 'failed'}     # 17 of 20 own cases pass: every old gate is met


def pins_of(wid):
    return Pins(cases=OWN + (REQUEST,), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))


async def stored_case(engine, wid, state='approved'):
    """The client-request case's version row, as approving its set published it."""
    payload = REQUEST.model_dump(mode='json')
    async with engine.begin() as conn:
        await conn.execute(versions.insert().values(client_id='c1', tenant_id='t1', workspace_id=wid,
            version_key=version_key(wid, 'case', digest(REQUEST)), version_id=digest(REQUEST), revision=0, kind='case',
            payload=payload, sha256=digest(payload), approval_id='approval-1', op_id='op-1', state=state))


async def retire(engine, wid):
    """What the client's retire card (transition_quality_case, after their approval) leaves on the case version."""
    async with engine.begin() as conn:
        await conn.execute(update(versions).where(versions.c.workspace_id == wid, versions.c.version_id == digest(REQUEST))
                           .values(state='retired', revision=1))


def app_of(engine, products, alice):
    class Auth:
        def __init__(self):
            from tests.hosts.test_quality_named_risk import Authority
            self.inner = Authority(alice)

        def authenticate(self, request, allow_query_token=False):
            from agentogami.hosts.auth import Unauthorized
            if request.headers.get('authorization') != 'Bearer alice':
                raise Unauthorized('no token')
            return alice

        async def current(self, client, tenant, subject):
            return await self.inner.current(client, tenant, subject)
    evaluation = host(engine, products, alice)
    evaluation.authority = Auth()
    app = FastAPI()
    app.include_router(designer_router(DesignerFlow(evaluation, units=evaluation.units, facts=Facts()), evaluation.authority))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')


ALICE = {'Authorization': 'Bearer alice'}


async def _review(client, wid):
    read = await client.get(f'/api/workspaces/{wid}/designer/review', headers=ALICE)
    assert read.status_code == 200, read.text
    return read.json()


async def _deliver(client, wid, request_id):
    return await client.post(f'/api/workspaces/{wid}/designer/deliver', headers=ALICE,
                             json={'spec_hash': V1.spec_hash, 'request_id': request_id})


def test_an_unmet_request_is_on_the_report_with_the_clients_sentence_and_go_live_stays_the_clients_click(state_db, owned,
                                                                                                         monkeypatch):
    """The live run's case: the old gates are met and the client-request case failed. The card shows that request with the client's
    sentence ('s report); Go live is offered all the same, and only the client's click records it."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')   # The build approval

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1, UC22)
        await stored_case(engine, wid)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            gates = card['gates']
            assert all(gates['gates'][name] for name in ('complete', 'safety', 'easy', 'overall', 'regressions', 'untested'))
            assert gates['gates']['client_requests'] is False and gates['eligible'] is False
            # A case with no marked request criterion and no judged criterion names none
            assert gates['client_requests'] == [{'id': digest(REQUEST), 'quote': QUOTE, 'question': REQUEST.input, 'outcome': 'failed',
                                                 'criterion': None, 'request_own': False}]
            assert card['can_accept_risk'] == ['client_requests'] and card['deliver']['available'] is True
            assert QUOTE in ' '.join(gates['failing']), 'the failing line names the request in the client\'s words'
            assert events(store, wid, DELIVER_SUBJECT) == [], 'nothing goes live by itself'
            assert (await _deliver(client, wid, 'go-live-1')).status_code == 200
        assert [event['type'] for event in events(store, wid, DELIVER_SUBJECT)] == ['user_confirmed']
    state_db.run(scenario)


def test_only_the_clients_named_risk_on_this_report_meets_it_and_never_another_report(state_db, owned, monkeypatch):
    """The brain cannot waive it: a `user_confirmed` record is refused from any writer but the route's (invariant 1), and the
    route's body takes no model flag. The client's acceptance applies to report A only: on the next report B the gate is unmet again.
    A record on the report, never what Go live waits for."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        pins = pins_of(wid)
        _, first, _ = await evaluate(engine, pins, V1, UC22)
        await stored_case(engine, wid)
        with pytest.raises(WorkspaceError):     # a tool or helper writing the ledger generically
            store.record_event(wid, 'user_confirmed', {'subject': RISK_SUBJECT, 'gates': ['client_requests']})
        async with app_of(engine, products, alice) as client:
            risk = {'spec_hash': V1.spec_hash, 'evaluation_id': first.evaluation_id, 'request_id': 'risk-1',
                    'name': 'Go live without: ' + QUOTE, 'gates': ['client_requests']}
            forged = await client.post(f'/api/workspaces/{wid}/designer/review/risk', headers=ALICE,
                                       json={**risk, 'user_confirmed': True})
            assert forged.status_code == 422
            assert (await _review(client, wid))['gates']['eligible'] is False
            accepted = await client.post(f'/api/workspaces/{wid}/designer/review/risk', headers=ALICE, json=risk)
            assert accepted.status_code == 200, accepted.text
            card = accepted.json()
            assert card['gates']['eligible'] is True and card['gates']['accepted_exceptions'] == ['client_requests']
            assert card['deliver']['available'] is True
        # review 1 (M4): the acceptance records which requests it covered (the case and the client's sentence), for the audit trail
        [risk_record] = confirmed_risks(store, wid, alice, report_sha256=card['gates']['report_sha256'], baseline_sha256=None)
        assert risk_record.requests == ((digest(REQUEST), QUOTE),)
        # report B: the same failure in a new report (its own sha256); the host reads the client's acceptances from the ledger
        _, second, b = await evaluate(engine, pins, V1, UC22)
        assert b.sha256 != card['gates']['report_sha256']
        view = await host(engine, products, alice).report_card(alice, wid, second.evaluation_id)
        assert view['gates']['raw']['client_requests'] is False
        assert view['gates']['eligible'] is False and view['gates']['accepted_exceptions'] == []
        assert events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


def test_retiring_the_case_on_the_clients_card_opens_the_gate(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1, UC22)
        await stored_case(engine, wid)
        async with app_of(engine, products, alice) as client:
            assert (await _review(client, wid))['gates']['eligible'] is False
            await retire(engine, wid)
            card = await _review(client, wid)
            assert card['gates']['gates']['client_requests'] is True and card['gates']['client_requests'] == []
            assert card['gates']['eligible'] is True and card['deliver']['available'] is True
            assert (await _deliver(client, wid, 'go-live-1')).status_code == 200
    state_db.run(scenario)


def test_a_passing_rerun_opens_the_gate(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        pins = pins_of(wid)
        await evaluate(engine, pins, V1, UC22)
        await stored_case(engine, wid)
        async with app_of(engine, products, alice) as client:
            assert (await _review(client, wid))['gates']['eligible'] is False
        _, rerun, _ = await evaluate(engine, pins, V1, {0: 'failed'})   # this rig orders no "newest": read the rerun by its id
        view = await host(engine, products, alice).report_card(alice, wid, rerun.evaluation_id)
        assert view['gates']['raw']['client_requests'] is True and view['gates']['eligible'] is True
    state_db.run(scenario)


def test_review1_a_retired_copy_of_the_case_in_another_workspace_does_not_open_this_one(state_db, owned, monkeypatch):
    """Review 1 (M1): the case-state read is scoped to this workspace; the sibling workspace is this test's own, so the check holds
    whatever ran before it."""
    from uuid import uuid4
    from agentogami.capabilities.quality.tables import workspaces
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')
    other = 'ws-other-' + uuid4().hex

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1, UC22)
        async with engine.begin() as conn:
            await conn.execute(workspaces.insert().values(client_id='c1', tenant_id='t1', workspace_id=other,
                                                          owner_subject_id='u1', revision=0, state='active'))
        await stored_case(engine, other, state='retired')     # the same case digest, retired in a sibling workspace
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates']['gates']['client_requests'] is False and card['gates']['eligible'] is False
    state_db.run(scenario)


def test_review1_a_report_case_with_no_version_row_here_still_counts(state_db, owned, monkeypatch):
    """Review 1 (M3): a carried report's client-request case has no version row in this workspace: it counts, with no quote (on the report; Go live does not wait for it)."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1, UC22)
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates']['gates']['client_requests'] is False
            assert card['gates']['client_requests'][0]['quote'] is None
    state_db.run(scenario)


def test_review1_a_case_the_client_set_aside_opens_the_gate_like_a_retired_one(state_db, owned, monkeypatch):
    """Review 1 (M1): quarantined, the client's other card state, counts as retired (the card now shows what it changes, I1)."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1, UC22)
        await stored_case(engine, wid, state='quarantined')
        async with app_of(engine, products, alice) as client:
            card = await _review(client, wid)
            assert card['gates']['gates']['client_requests'] is True and card['gates']['eligible'] is True
    state_db.run(scenario)
