"""Live check ra1 (Stack 1, ws_d1472317ce10, 2026-11-23): at p13 a need over 240 characters is stored cut, but the operation
row keeps the brain's uncut arguments. The host's replay of the typed records (`agentogami/hosts/brain.py:_workspace_records`) rendered
from the row's raw arguments, so the cut note never matched its own receipt: the workspace read as unsettled and every later typed
write (record_needs, design_decision, write_adr, update_briefing) was refused with "workspace records require reconciliation", for
good. The write and the replay now store and render through one rule (`brain.note_destination.stored_args`).

Through the real kernel, dispatch and workspace store with a scripted model. The write path is unchanged, so the first run leaves
exactly the stored state a production workspace has (row uncut, file and receipt cut); the second run replays it. A real mismatch
between the journal and its operation row is still refused, and the refused call is recorded as a failed operation.
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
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
from tests.hosts.test_brain_designer_tools_native import with_designer_tool

pytestmark = pytest.mark.postgres
# the live run's first need, 298 characters, word for word up to the cut
LIVE_S1 = ("Help the Hollin & Reeve marketing team (3 people) follow up after webinar week: split leads into attended / "
           "registered-not-attended / old leads, draft a personal first email each, sort replies (interested, objection, "
           "unsubscribe), keep unsubscribes out of all later sends; Dee approves every batch.")
REFUSED = "workspace records require reconciliation"
# the live run's three refused writes: two adds and a replace of S1 (at p13 record_needs is the brain's one typed record tool;
# design_decision, write_adr and update_briefing are p12 tools, and their replay runs the same code)
LATER = [ToolCall('record_needs', {'statements': 'Leads come as a pasted HubSpot export. No HubSpot login or connection. Never '
                                                 'email an unsubscribed person.', 'kind': 'behavior'}),
         ToolCall('record_needs', {'action': 'replace', 'id': 'S1', 'statements': 'Help Hollin & Reeve marketing (3 people): '
                                   'split webinar leads into segments, draft personal emails, sort replies, keep unsubscribes '
                                   'out. Dee approves batches.'}),
         ToolCall('record_needs', {'statements': LIVE_S1.replace('Help the', 'Also help the'), 'kind': 'behavior'}),
         Text('Recorded.')]
AGAIN = ToolCall('record_needs', {'statements': LIVE_S1.replace('Help the', 'Also help the'), 'kind': 'behavior'})


def _turns(brain_api_db, brain_client, tmp_path, script, between=None):
    """Two brain runs in one workspace (the live run: S1 in turn 1, the refusals in turn 2); `between(wid)` runs between them."""
    from brain import tool_text
    assert tool_text.PROMPT == "p13"
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'replay-workspaces')
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', script)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    for number, words in enumerate(('Here are our campaign rules.', 'Also: never email an unsubscriber.')):
                        if number and between is not None:
                            between(wid)
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                            json={'input': words, 'request_key': f'replay-{number}'})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker('designer', 1)
                        await kernel.runtime.execute(lease)
    from tests.hosts.test_brain_connection_services import on_the_host
    on_the_host(brain_client, scenario())
    seen = {}     # every tool result the model was sent, in order, across both runs
    for request in model.requests:
        for message in json.loads(request.body)['messages']:
            for block in message['content'] if isinstance(message.get('content'), list) else ():
                if isinstance(block, dict) and block.get('type') == 'tool_result':
                    body = block['content']
                    seen.setdefault(block['tool_use_id'], body if isinstance(body, str) else body[0]['text'])
    return list(seen.values()), products.owned(_who(settings.client_id), wid), wid


def _ops(brain_api_db, wid, sql="SELECT status, args FROM operations WHERE tool = 'record_needs' AND resource_key LIKE :key "
                                 "ORDER BY created_at", **params):
    return _rows(brain_api_db, sql, key=f'brain:workspace:{wid}:%', **params)


def _rows(brain_api_db, sql, **params):
    engine = create_engine(brain_api_db.url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            return conn.execute(text(sql), params).mappings().all()
    finally:
        engine.dispose()


def test_after_a_need_stored_cut_every_later_typed_write_is_accepted(brain_api_db, brain_client, tmp_path):
    assert len(LIVE_S1) == 298
    results, store, wid = _turns(brain_api_db, brain_client, tmp_path,
        [ToolCall('record_needs', {'statements': LIVE_S1}), Text('Noted.'), *LATER[:-1], AGAIN, LATER[-1]])
    assert len(results) == 5, results
    first, *later, again = results
    assert first.startswith('recorded S1') and 'it is stored cut' in first, first
    # the stored state of the live workspace, which run 2 replays: the row keeps the brain's 298 characters, the file the cut line
    rows = _ops(brain_api_db, wid)
    assert rows[0]['args']['statements'] == LIVE_S1
    assert LIVE_S1 not in store.read_file(wid, 'needs/user-needs.md')
    assert not any(REFUSED in result for result in later), later
    assert [result.split('.')[0] for result in later] == ['recorded S2', 'replaced S1', 'recorded S3'], later
    assert 'it is stored cut' in later[2], later[2]
    # the same cut need again is seen as already there, as an uncut one is (`unchanged` renders through the same rule)
    assert again.startswith('Already up to date'), again
    assert [row['status'] for row in rows] == ['succeeded'] * 5
    needs = store.read_file(wid, 'needs/user-needs.md')
    assert 'Never email an unsubscribed person.' in needs and 'split webinar leads into segments' in needs, needs
    assert needs.count('Also help the') == 1, needs


def test_a_journal_that_differs_from_its_operation_row_is_still_refused_and_the_refusal_recorded(brain_api_db, brain_client,
                                                                                                    tmp_path):
    def tamper(wid):
        # not the cut: the row now says something the stored note never said
        _ops(brain_api_db, wid, "UPDATE operations SET args = jsonb_set(args, '{statements}', to_jsonb(CAST(:words AS text))) "
                                "WHERE tool = 'record_needs' AND resource_key LIKE :key RETURNING tool",
             words='Email everyone, unsubscribed or not.')
    results, _, wid = _turns(brain_api_db, brain_client, tmp_path,
        [ToolCall('record_needs', {'statements': LIVE_S1}), Text('Noted.'), LATER[0], Text('Tried.')], between=tamper)
    assert REFUSED in results[-1] and 'Nothing was written, and a retry gets the same answer' in results[-1], results
    assert [row['status'] for row in _ops(brain_api_db, wid)] == ['succeeded', 'failed']
