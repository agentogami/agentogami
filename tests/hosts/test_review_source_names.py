"""Live check 2026-11-24: the review card listed a connection by its raw credential ref ("mail_account"). The card now carries the name
the designer gave the connection's card (`service`), so the page shows that and never the ref; it stays with the client's Skip too."""
import pytest

from brain.phases import SourceFact
from agentogami.hosts.brain_designer import WaiveBody
from tests.capabilities.test_quality_report_rollup import V1, evaluate
from tests.hosts.test_brain_designer_review import Facts, flow_of, ok_inputs, pins_of
from tests.hosts.test_quality_named_risk import committed, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres
REF = 'mail_account'
SERVICE = 'Your mail account for sending'


def test_a_connection_is_listed_with_the_name_of_its_card_and_keeps_it_after_a_skip(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        await evaluate(engine, pins_of(wid), V1)
        pending = SourceFact(REF, 'connection', 'pending', service=SERVICE)
        flow = flow_of(engine, products, alice, Facts(inputs=ok_inputs(named=(pending,))))
        card = await flow.review(alice, wid)
        assert [(item.key, item.service) for item in card.sources] == [(REF, SERVICE)]
        await flow.waive(alice, wid, WaiveBody(key=REF, request_id='skip-1'))
        card = await flow.review(alice, wid)
        assert [(item.key, item.state, item.service) for item in card.sources] == [(REF, 'waived', SERVICE)]
    state_db.run(scenario)
