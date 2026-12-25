"""A build card the client denied: the Brain is told that the client denied it, and a later request opens a new card.

Seen on a deployment: right after the client's own Deny the Brain told them that the platform had refused to open the card and gave no
reason, and when they asked for the card again later it repeated that and opened none.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_improve_after_build import _build_call
from test_quality_starter import _fixture
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


async def _decide(api, kernel, run, decision):
    [pending] = [card for card in (await api.get('/api/approvals', headers=_headers())).json() if card['status'] == 'pending']
    assert pending['run_id'] == run
    decided = await api.post(f"/api/approvals/{pending['approval_id']}", headers=_headers(),
                             json={'decision': decision, 'revision': pending['revision']})
    assert decided.status_code == 200, decided.text
    [lease] = await kernel.runtime.claim('denied-card', 1)
    await kernel.runtime.execute(lease)
    return pending


@pytest.mark.postgres
def test_the_brain_reads_that_the_client_denied_the_card_and_a_later_request_opens_a_new_one(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, _, _ = _fixture(brain_api_db, tmp_path, brain_client)
    build = _build_call(products, wid)
    # In the turn of the Deny the Brain asks for the same build once more by itself: no second card is put in front of the client.
    source = CensusTransport('anthropic', [build, build, Text('You denied the build. What should I change?'), build, Text('Built.')])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                  json={'selected_mode': 'work'})).status_code == 200
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                  json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            denied = await _decide(api, kernel, await _turn(api, kernel, wid, 'build'), 'deny')
            told, repeated = (json.dumps(json.loads(request.body)['messages'][-1]) for request in source.requests[1:3])
            assert 'The person you are talking with read the approval card of this call and pressed Deny.' in told, told
            assert 'not a refusal by the platform' in told
            assert 'already pressed Deny on the approval card of this same call' in repeated, repeated
            assert not products.store().status(wid).get('spec_ref'), 'nothing was built'
            again = await _decide(api, kernel, await _turn(api, kernel, wid, 'show-me-the-card'), 'approve')
            assert again['approval_id'] != denied['approval_id'] and again['digest'] == denied['digest'], 'the same build, a new card'
            assert products.store().status(wid)['spec_ref'], 'and its approval builds'
    run_async(scenario())
