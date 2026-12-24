"""A saved connection key is not asked for again: `/next` (the status strip's "It needs the key" and Home's waiting key card) names
a connection only while its key is missing or its test ended badly. A saved key that was not tested yet still resolves nothing:
the source stays pending until a test passes."""
from dataclasses import replace

import pytest

from agentogami.hosts.agent_next import key_of
from tests.hosts.test_brain_designer_review import Facts, flow_of, ok_inputs
from tests.hosts.test_quality_named_risk import owned  # noqa: F401
from tests.hosts.test_shop_connector_offer import OWNER, _facts_for
from tests.kernel.state.conftest import state_db  # noqa: F401
from agentogami.testing.db import run_async

SERVICE = 'Anthropic WooCommerce shop (REST API key)'
ELSEWHERE = {'origin': 'https://elsewhere.example:443'}


@pytest.mark.postgres
@pytest.mark.parametrize('held,asked_for', [
    (None, SERVICE),                                          # nothing saved
    ({'last_test': None}, None),                              # saved, not tested yet
    ({'last_test': 'testing'}, None),                         # saved, its test is running
    ({'last_test': 'probe_unsupported'}, None),               # saved, no test exists for it (only Skip ends the wait)
    ({'last_test': 'key_not_checked'}, None),                 # saved, its first real read checks it
    ({'last_test': 'http_probe_failed'}, SERVICE),            # saved, its test ended badly: the key is asked for again
    ({'last_test': None, 'destination': ELSEWHERE}, SERVICE),   # saved for another address than the card names
], ids=['missing', 'saved', 'testing', 'untestable', 'not_checked', 'test_failed', 'other_address'])
def test_the_key_is_asked_for_only_while_it_is_missing_or_its_test_failed(state_db, owned, tmp_path, monkeypatch, held, asked_for):
    products, _, wid, alice = owned
    rows = {'_asked': ['demo_shop_key'], **({} if held is None else {'demo_shop_key': held})}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows, shop=False)
    named = tuple(run_async(facts._connections(OWNER, wid)))

    async def scenario(engine):
        card = await flow_of(engine, products, alice, facts=Facts(inputs=replace(ok_inputs(), named=named))).review(alice, wid)
        [source] = card.sources
        assert source.state == 'pending', 'saving a key is not a passed test'
        assert key_of(card) == asked_for
    state_db.run(scenario)
