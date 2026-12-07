"""At prompt
p13 the brain's notes are written, never refused for their form. Through the real kernel, guards and workspace, with a scripted
model (the same calls as tests/hosts/test_record_needs_refusal_journey.py, which holds p12's refusals in a p12 process):

- a need over 240 characters is stored cut, and the result names what was left out, so it can be sent as a need of its own;
- a second update_project of the plan in one turn replaces the first (no "already applied this turn");
- a tried line over 300 characters is stored cut, and one whose evidence the host cannot find is stored without evidence, never
  with the brain's words as if they were verified.
These are the brain's own notes, not machine truth: the build, test, live and spend records and the gates are untouched.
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

pytestmark = pytest.mark.postgres
PURPOSE = "Help the Hollin & Reeve marketing team follow up after webinars; Dee approves every batch."
TRIED = ("tried: " + "reading the lead list by segment and counting each by its stated exclusion rule " * 4
         + "; result: the counts matched the client's own; dropped: nothing")


def _run(brain_api_db, brain_client, tmp_path, script):
    from brain import tool_text
    assert tool_text.PROMPT == "p13"
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'cut-workspaces')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', script)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Here are our campaign rules. Please design the assistant.', 'request_key': 'cut-1'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('designer', 1)
                    await kernel.runtime.execute(lease)
    from tests.hosts.test_brain_connection_services import on_the_host
    on_the_host(brain_client, scenario())
    results = [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
               for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    return results, products.owned(_who(settings.client_id), wid), wid


def test_at_p13_an_over_long_need_is_stored_cut_and_the_result_names_what_was_left_out(brain_api_db, brain_client, tmp_path):
    behavior = lambda text: {'statements': text, 'kind': 'behavior'}   # noqa: E731
    results, store, wid = _run(brain_api_db, brain_client, tmp_path, [
        ToolCall('record_needs', {'statements': PURPOSE}),
        ToolCall('record_needs', behavior('\n'.join([LONG_248, SHORT, LONG_300]))),
        Text('Recorded.')])
    assert len(results) == 2, results
    first, three = results
    assert first.startswith('recorded S1')
    assert three.startswith('recorded S2, S3, S4'), three
    assert 'Statement 1 of 3 was 248 characters, over the 240 of one; it is stored cut' in three, three
    assert 'Statement 3 of 3 was 300 characters' in three and 'Statement 2 of 3' not in three, three
    assert 'Nothing was written' not in three
    needs = store.read_file(wid, 'needs/user-needs.md')
    lines = [line for line in needs.splitlines() if line.startswith('- [S')]
    assert len(lines) == 4 and SHORT in needs and 'Work out who is eligible with the 7 ordered exclusion rules' in needs
    for line in lines:
        body = line.split('] ', 1)[1].split(' {kind:', 1)[0]
        assert len(body) <= 240, (len(body), line)
    assert lines[1].split(' {kind:', 1)[0].endswith('…') and lines[3].split(' {kind:', 1)[0].endswith('…')


def test_at_p13_a_second_plan_in_one_turn_replaces_the_first_and_tried_lines_are_never_refused_for_form(brain_api_db, brain_client,
                                                                                                        tmp_path):
    assert len(TRIED) > 340
    results, store, wid = _run(brain_api_db, brain_client, tmp_path, [
        ToolCall('record_needs', {'statements': PURPOSE}),
        ToolCall('update_project', {'section': 'now', 'text': 'now: read the rules\nnext: draft'}),
        ToolCall('update_project', {'section': 'now', 'text': 'done: read the rules\nnow: draft'}),
        ToolCall('update_project', {'section': 'tried', 'text': TRIED}),
        ToolCall('update_project', {'section': 'tried', 'text': 'tried: a count; result: 12; dropped: wrong list',
                                    'evidence': 'evaluation-that-does-not-exist'}),
        Text('Noted.')])
    assert len(results) == 5, results
    _, plan1, plan2, cut, unverified = results
    assert plan1.startswith('now and next replaced') and plan2.startswith('now and next replaced'), (plan1, plan2)
    assert 'already applied' not in plan2
    assert 'the tried line was' in cut and 'stored cut' in cut and 'Nothing was written' not in cut, cut
    assert 'is not in this agent\'s records, so the line is stored without evidence' in unverified, unverified
    notes = json.loads(store.read_file(wid, 'project/notes.json'))
    assert notes['now'] == 'done: read the rules\nnow: draft', 'the last plan of the turn is the one kept'
    assert len(notes['tried']) == 2 and all(sum(len(item[k]) for k in ('tried', 'result', 'dropped')) <= 300 for item in notes['tried'])
    assert not notes['tried'][1].get('evidence'), 'evidence the host could not find is never stored'
