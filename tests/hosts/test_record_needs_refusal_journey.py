"""Record_needs through the real kernel, guards and workspace, with a scripted model.

The run's response 26247 held four parallel record_needs calls; three needs were over the 240-character limit and each got the same
bare sentence ("too many statements or one longer than 240 characters: keep each need to one short line"), so the guard's repeat
counter called the second and third "the same refusal was repeated". Each refusal now names its own statement, its length and the
limit; a call of three statements, two too long, is refused naming both; the shortened call lands. No live model.
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from tests.clients.brain.test_needs_refusal_named import LONG_248, LONG_300, SHORT
from tests.hosts.test_brain_designer_tools_native import with_designer_tool

# At prompt p13 a need over its limit is stored cut (tests/hosts/test_notes_cut_journey.py); this journey holds p12's refusal
pytestmark = [pytest.mark.postgres, pytest.mark.prompt_p12]
PURPOSE = "Help the Hollin & Reeve marketing team follow up after webinars; Dee approves every batch."
LONG_242 = ("Sort each reply as interested, objection, unsubscribe or auto-reply; unsubscribe goes on the suppression list at once "
            "and nothing more is sent; interested goes to Sam Ostler in sales; the sequence (Day 0, 4, 10) stops on reply or "
            "unsubscribe.")
LIVE = "Lead data (contacts, attendance, opt-out status) lives in HubSpot; how the assistant reads it is still to be settled."
SHORTER = "\n".join(["Decide who is eligible by the 7 ordered exclusions in the campaign rules.",
                     "Put each eligible lead in exactly one segment: Attended, No-show or Re-engage.", SHORT,
                     "Batches of at most 40 emails, Attended first; send window Tue-Thu 09:00-11:00 recipient time."])


def test_each_over_long_need_is_named_with_its_length_and_the_shortened_call_lands(brain_api_db, brain_client, tmp_path):
    assert len(LONG_242) == 242
    from clients.brain.host_states import match_process_prompt
    match_process_prompt(brain_client)
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'needs-workspaces')
    wid = products.create(_who(settings.client_id))
    behavior = lambda text: {'statements': text, 'kind': 'behavior'}   # noqa: E731
    script = [ToolCall('record_needs', {'statements': PURPOSE}),
              # the run's response 26247: four parallel calls, three over the limit
              ToolCall('record_needs', behavior(LONG_248), also=(('record_needs', behavior(LONG_300)),
                       ('record_needs', behavior(LONG_242)), ('record_needs', {'statements': LIVE, 'kind': 'live_data'}))),
              # three statements in one call, two too long
              ToolCall('record_needs', behavior('\n'.join([LONG_248, SHORT, LONG_300]))),
              ToolCall('record_needs', behavior(SHORTER)),
              Text('Recorded.')]
    model = CensusTransport('anthropic', script)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Here are our campaign rules. Please design the assistant.', 'request_key': 'needs-1'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('designer', 1)
                    await kernel.runtime.execute(lease)
    from tests.hosts.test_brain_connection_services import on_the_host
    on_the_host(brain_client, scenario())
    results = [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
               for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    assert len(results) == 7, results
    first, *siblings, live, three, landed = results
    assert first.startswith('recorded S1')
    for text, n in zip(siblings, (248, 300, 242)):
        assert f'statement 1 of 1 (' in text and f'is {n} characters' in text and 'at most 240 characters' in text, text
        assert 'the same refusal was repeated' not in text, 'siblings of one response are three different refusals'
    assert live.startswith('recorded S2')
    assert 'statement 1 of 3 ("Work out who is eligible with' in three and 'is 248 characters' in three, three
    assert 'statement 3 of 3 ("Draft batches of at most 40' in three and 'is 300 characters' in three, three
    assert 'statement 2 of 3' not in three
    assert landed.startswith('recorded S3, S4, S5, S6'), landed
    needs = products.owned(_who(settings.client_id), wid).read_file(wid, 'needs/user-needs.md')
    assert '[S6]' in needs and 'Work out who is eligible' not in needs, 'only what landed is in the needs'
