"""N2 on the real brain: a Stop that is durable before the worker's run learns of it (the window the lane-B rerun hit in 9 of 120
runs, 0-300 ms after the start) ends the run `cancelled`, with no model request sent. The brain's layer-7 context refuses a
flagged run ("brain document writes require the current Work run"), which used to fail the run (`VolatileStateFailed`)."""
import pytest
from sqlalchemy import update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_native import configured
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize('mode', ['work', 'chat'])
def test_a_stop_that_is_durable_before_the_first_request_ends_the_brain_run_cancelled(
        brain_api_db, brain_client, tmp_path, mode):
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [Text('never asked for')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                json={'selected_mode': mode})).status_code == 200
            started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                json={'input': 'Stop me', 'request_key': 'stop-race', 'mode': mode})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime.claim('worker', 1)
            async with kernel.host.engine.begin() as conn:   # the person's Stop is committed; the worker's run has not seen it
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == lease.run_id).values(cancel_requested=True))
            await kernel.runtime.execute(lease)              # raises nothing: the run ended as the Stop asked
            result = await kernel.runtime.result(lease.run_id, _who(settings.client_id))
            assert result.status.value == 'cancelled', result
            assert not model.requests, 'no model request was sent'
    run_async(scenario())
