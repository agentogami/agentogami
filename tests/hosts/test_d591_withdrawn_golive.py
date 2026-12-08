"""the end of the live uc22 sequence on the designer flow: after the connector was removed and build v2 passed its self-test,
Go live is NOT blocked by the withdrawn key card; a key the committed build's connection still needs blocks, with words that name
the card and both ways out; and the client's Skip of a withdrawn card records nothing (there is nothing to skip).

The sources are the host's (`KernelLearnFacts._connections`, proved in test_d591_withdrawn_journey.py); here they are given."""
import pytest
from starlette.exceptions import HTTPException

from brain.phases import SourceFact
from agentogami.hosts.brain_designer import DeliverBody, WaiveBody
from agentogami.hosts.spec_approval import DELIVER_SUBJECT, WAIVER_SUBJECT
from tests.capabilities.test_quality_report_rollup import V1, evaluate
from tests.hosts.test_brain_designer_review import Facts, body, events, flow_of, ok_inputs, pins_of
from tests.hosts.test_quality_named_risk import committed, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres
REF = 'hubspot_token'
KNOWLEDGE = SourceFact('Website and documents', 'knowledge', 'resolved')


def test_go_live_opens_with_the_removed_connectors_card_withdrawn(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)       # build v2 passed every case
        flow = flow_of(engine, products, alice, Facts(inputs=ok_inputs(named=(KNOWLEDGE, SourceFact(REF, 'connection', 'withdrawn')))))
        card = await flow.review(alice, wid)
        assert [(item.key, item.state) for item in card.sources] == [('Website and documents', 'resolved'), (REF, 'withdrawn')]
        assert card.can_approve and card.blockers == []
        approved = await flow.approve(alice, wid, body(V1))
        assert approved.deliver.available and not any(REF in reason for reason in approved.deliver.reasons)
        done = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='go-1'))
        assert done.deliver.clicked and len(events(store, wid, DELIVER_SUBJECT)) == 1
        # nothing waits for the client on a withdrawn card: a Skip is refused and records nothing
        with pytest.raises(HTTPException) as refused:
            await flow.waive(alice, wid, WaiveBody(key=REF, request_id='skip-1'))
        assert refused.value.status_code == 409 and events(store, wid, WAIVER_SUBJECT) == []
    state_db.run(scenario)


def test_a_key_the_build_still_uses_blocks_go_live_and_names_the_card(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    reason = f'Enter the key on the card for {REF}, or ask the designer to remove that connection'

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice, Facts(inputs=ok_inputs(named=(SourceFact(REF, 'connection', 'pending', removable=True),))))
        card = await flow.review(alice, wid)
        assert card.can_approve is False and card.blockers[0] == reason
        assert card.deliver.available is False and card.deliver.reasons[0] == reason
        with pytest.raises(HTTPException) as refused:
            await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='go-1'))
        assert refused.value.status_code == 409 and reason in refused.value.detail
        assert events(store, wid, DELIVER_SUBJECT) == []
    state_db.run(scenario)


def test_the_go_live_refusal_names_the_one_cause_and_not_the_steps_that_are_done(state_db, owned, monkeypatch):
    """addition A, the live 409 replayed: a pending source with the design, build v2, its self-test and the approval all green."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        flow = flow_of(engine, products, alice)          # no source: everything passes
        await flow.approve(alice, wid, body(V1))
        flow = flow_of(engine, products, alice, Facts(inputs=ok_inputs(named=(KNOWLEDGE, SourceFact(REF, 'connection', 'pending')))))
        card = await flow.review(alice, wid)
        assert card.deliver.reasons == [f'Add or skip the source: {REF}']
        with pytest.raises(HTTPException) as refused:
            await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='go-1'))
        assert refused.value.status_code == 409
        assert refused.value.detail == (f'This version is not ready to deliver: Add or skip the source: {REF}. '
                                        'The steps after it are done and count again once it is settled.')
    state_db.run(scenario)
