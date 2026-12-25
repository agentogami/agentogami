"""On the real host: the first test set of an agent for customers holds exactly one everyday question off the client's business, a team
agent's none, and a client who takes it out does not get it back. The designer is scripted, no writer runs. Postgres, offline."""
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card, build_call, built, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.quality.off_purpose import CASE_ID, QUESTION
from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import draft_key
from agentogami.capabilities.quality.tables import drafts
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.off_purpose_question
@pytest.mark.parametrize('audience', ['customer', 'internal'])
def test_a_customer_agents_set_holds_one_question_off_its_purpose_a_teams_none(brain_api_db, brain_client, tmp_path, monkeypatch, audience):
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    from agentogami.hosts import build_approval
    real, shared = build_approval.committed_build_keys, {}

    def for_audience(*args, **kwargs):   # the committed build's own spec, for the audience of this test
        found = real(*args, **kwargs)
        return None if found is None else (found[0], {**found[1], 'spec': {**found[1]['spec'], 'audience': audience}}, found[2])
    monkeypatch.setattr(build_approval, 'committed_build_keys', for_audience)

    async def stored(name):
        async with shared['kernel'].host.engine.connect() as conn:
            return (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', name)))).mappings().one()

    async def approve(_):
        return ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'one', 'expected_revision': 0,
                                                'sha256': (await stored('one'))['sha256']})
    base = {'workspace_id': wid, 'expected_revision': None}
    script = [build_call(products, wid), Text('Built'),
              ToolCall('stage_quality_set', {**base, 'draft_id': 'one', 'payload': {'cases': [CASE], 'settings': {}}}), Text('Staged')]
    if audience == 'customer':
        script += [approve, Text('Published'),
                   ToolCall('transition_quality_case', {'workspace_id': wid, 'version_id': CASE_ID, 'state': 'retired'}), Text('Asked'),
                   ToolCall('stage_quality_set', {**base, 'draft_id': 'two', 'payload': {'cases': [], 'settings': {}}}), Text('Restaged')]
    model = CensusTransport('anthropic', script)

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'off-build')
            await _turn(api, kernel, wid, 'off-stage')
            receipt = json.loads(_results(model)[-1]['content'][0]['text'])
            cases = (await stored('one'))['payload']['cases']
            if audience == 'internal':
                assert len(cases) == 1 and 'off_purpose_case' not in receipt, receipt
                return
            assert [digest(case) for case in cases].count(CASE_ID) == 1 and len(cases) == 2, cases
            assert QUESTION in receipt['off_purpose_case']['note'] and 'by the sha256 returned here' in receipt['off_purpose_case']['note']
            assert receipt['sha256'] == (await stored('one'))['sha256']
            await _turn(api, kernel, wid, 'off-approve')
            card = await approve_card(api, kernel, await _turn(api, kernel, wid, 'off-retire'), 'off-retire-card')
            assert QUESTION in card['description']
            await _turn(api, kernel, wid, 'off-restage')
            assert CASE_ID not in [digest(case) for case in (await stored('two'))['payload']['cases']], 'taken out, it does not come back'
    run_async(scenario())
