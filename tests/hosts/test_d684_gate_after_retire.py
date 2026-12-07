"""After the client approved retiring one of two unmet requests, the brain said the Go live
gate "will only update after a retest", though the host had already dropped that request from the gate. The retire tool's
result now carries `DesignerFlow.gate_now`: the gate as the review card computes it at that moment, naming the requests that
still block it in the card's own words. Here on a real stored report, the case versions' rows and the review route. Postgres.
"""
import pytest

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import version_key
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.brain_designer import DesignerFlow
from agentogami.hosts.spec_approval import record_spec_decision
from tests.capabilities.test_quality_grading import case
from tests.capabilities.test_quality_report_rollup import V1, Pins, evaluate
from tests.hosts.test_brain_designer_review import Facts
from tests.hosts.test_d650_client_request_gate_host import ALICE, OWN, QUOTE, REQUEST, app_of
from tests.hosts.test_quality_named_risk import committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401
from sqlalchemy import update

pytestmark = pytest.mark.postgres

QUOTE_B = 'Three emails: Day 0, Day 4, Day 10, and it stops when they reply.'
REQUEST_B = case({'answer': 'Day 0, 4 and 10'}, input='What follow-up sequence does each lead get?', difficulty='medium',
                 kind='question', source='client_request', quote=QUOTE_B, provenance='client_request:writer', tile='purpose')
LAST = len(OWN)
BOTH_FAIL = {0: 'failed', 1: 'failed', LAST: 'failed', LAST + 1: 'failed'}   # 17 of 19 own cases pass: every old gate is met
LEAD = ('Test gates now, from the stored self-test of the committed build (a test question the client retired or set aside '
        'stops counting at once; no retest is needed for that)')


async def _store(engine, wid, request):
    payload = request.model_dump(mode='json')
    async with engine.begin() as conn:
        await conn.execute(versions.insert().values(client_id='c1', tenant_id='t1', workspace_id=wid,
            version_key=version_key(wid, 'case', digest(request)), version_id=digest(request), revision=0, kind='case',
            payload=payload, sha256=digest(payload), approval_id='approval-1', op_id='op-1', state='approved'))


async def _retire(engine, wid, request):
    async with engine.begin() as conn:
        await conn.execute(update(versions).where(versions.c.workspace_id == wid, versions.c.version_id == digest(request))
                           .values(state='retired', revision=1))


def test_the_gate_line_names_exactly_the_requests_still_missed_as_the_review_card_does(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    record_spec_decision(store, wid, alice, V1, decision='confirm', request_id='build-card')

    async def scenario(engine):
        pins = Pins(cases=OWN + (REQUEST, REQUEST_B), scope=dict(client_id='c1', tenant_id='t1', workspace_id=wid, subject_id='u1'))
        await evaluate(engine, pins, V1, BOTH_FAIL)
        await _store(engine, wid, REQUEST)
        await _store(engine, wid, REQUEST_B)
        evaluation = host(engine, products, alice)
        flow = DesignerFlow(evaluation, units=evaluation.units, facts=Facts())
        before = await flow.gate_now(alice, wid)
        assert before.startswith(LEAD + ': not met. Still missed: ') and QUOTE in before and QUOTE_B in before, before
        assert before.endswith(". A report: Go live stays the client's choice."), before   

        await _retire(engine, wid, REQUEST)    # the client's approved retire card leaves this on the case version
        now = await flow.gate_now(alice, wid)
        assert now == (LEAD + ": not met. Still missed: a request in your own words is not shown to work: we read your "
                       f"request '{QUOTE_B}' as the test question '{REQUEST_B.input}', and the agent's answer did not pass it. "
                       "A report: Go live stays the client's choice.")
        async with app_of(engine, products, alice) as client:   # the same words the client's review card shows
            card = (await client.get(f'/api/workspaces/{wid}/designer/review', headers=ALICE)).json()
        assert now == (LEAD + ': not met. Still missed: ' + '; '.join(card['gates']['failing'])
                       + ". A report: Go live stays the client's choice.")
        assert [item['quote'] for item in card['gates']['client_requests']] == [QUOTE_B]

        await _retire(engine, wid, REQUEST_B)
        assert await flow.gate_now(alice, wid) == LEAD + ': met.'
    state_db.run(scenario)

