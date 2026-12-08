"""The build card shows the whole change a rebuild makes, not its first 400 characters.

`build_changes` cut each before and after text at 400 characters, so one sentence added at the end of long instructions
read as "nothing changes" (both cut texts were the same), and Studio did not draw the changes at all. Now each changed part carries
its full before and after (each text is already bounded where it is made: instructions at 16,000 characters), the card shows a
summary line per part with the added and removed lines behind one control, and the approval still binds the manifest the change was
computed from: a draft changed after the card makes that approval refuse. No live model, no network.
"""
import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.buildspec_destination import build_changes
from brain import designer_ops as ops

# About 3,000 characters of instructions, and the one sentence a rebuild adds at their end.
LONG = ' '.join(f'Rule {n}: answer questions about order number {n} with its status, its date and its delivery address.'
                for n in range(1, 33))
ADDED = 'When the team asks for one email for a named lead, write that email alone.'


def _manifest(instructions):
    return {'spec': {'instructions': instructions, 'models': {'main': {'model': 'm'}}, 'budget': {}},
            'build_profile': {'profile': 'assist', 'revision': 0}, 'build_audience': {'audience': 'internal', 'revision': 0}}


def test_one_sentence_added_to_3000_characters_of_instructions_is_in_the_change_whole():
    assert len(LONG) >= 3000
    [change] = [item for item in build_changes(_manifest(LONG), _manifest(LONG + ' ' + ADDED)) if item['field'] == 'instructions']
    assert change['from'] == LONG and change['to'] == LONG + ' ' + ADDED
    assert change['to'] != change['from'], 'the card never shows a change as nothing'


def _results(model):
    return [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
            for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']


@pytest.mark.postgres
def test_a_rebuild_card_carries_the_added_sentence_and_a_draft_changed_after_the_card_builds_nothing(
        brain_api_db, brain_client, tmp_path):
    from sqlalchemy import select
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.state import tables
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from tests.hosts.test_blueprint_typed_draft import _with_build_scope
    from tests.hosts.test_brain_connection_services import on_the_host
    from tests.hosts.test_brain_designer_tools_native import say, with_designer_tool
    with_designer_tool(brain_client)
    _with_build_scope(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'whole-change-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    seen = {}
    last = LONG.rsplit('Rule 32:', 1)[1]
    change = {'ops': [{'op': 'edit_purpose', 'old': last, 'new': last + ' ' + ADDED, 'evidence': say(ADDED),
                       'why': 'The team also asks for single drafts.'}]}

    async def build(_):
        draft = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def after_second(_):
        seen['second_result'] = _results(seen['model'])[-1]
        return Text('The build did not run.')

    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': LONG}),
        ToolCall('propose_agent_ops', {'ops': [{'op': 'set_purpose', 'text': LONG, 'evidence': say(LONG[:400])}]}), Text('Drafted.'),
        build, Text('Built.'),
        ToolCall('propose_agent_ops', change), Text('Changed.'),
        build, after_second])
    seen['model'] = model

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    async def turn(key, text):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                 json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)

                    async def approve(key):
                        [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                        decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                                                 json={'decision': 'approve', 'revision': approval['revision']})
                        assert decided.status_code == 200, decided.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                        return approval
                    await turn('design', f'{LONG} Please design it.')
                    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                          json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                    await turn('build-1', 'Build it')
                    await approve('build-1')
                    seen['first'] = products.owned(actor, wid).status(wid).get('spec_current')
                    await turn('change', ADDED)
                    await turn('build-2', 'Build it again')
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                    seen['card'] = json.loads(approval['description'])['card']
                    async with kernel.host.engine.connect() as connection:
                        row = (await connection.execute(select(tables.operations.c.preconditions).where(
                            tables.operations.c.tool == 'brain.build_agent',
                            tables.operations.c.status == 'awaiting_approval'))).one()
                    seen['bound'] = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    # The attack: the instructions change again while the card waits, written as an accepted batch leaves the
                    # draft. The card the client approves shows the change before this one.
                    from agentogami.contracts import AgentSpec
                    from agentogami.kernel.compose.load import spec_hash
                    store = products.owned(actor, wid)
                    draft = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
                    spec = {**draft.spec, 'instructions': draft.spec['instructions'] + ' Never write to a lead twice in a day.'}
                    store.write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={
                        'spec': spec, 'spec_hash': spec_hash(AgentSpec.model_validate(spec))})), authority='brain')
                    await approve('build-2')
                    seen['after'] = products.owned(actor, wid).status(wid).get('spec_current')
    on_the_host(brain_client, scenario())

    # The rebuild's card carries the whole change: the added sentence is in its after text, and the before is the whole old text.
    [instructions] = [item for item in seen['card']['changes'] if item['field'] == 'instructions']
    assert instructions['to'].endswith(ADDED) and instructions['from'].endswith('delivery address.'), instructions
    assert len(instructions['from']) >= 3000
    # What the approval binds holds the same text (the manifest in the operation's preconditions).
    assert seen['bound']['build_manifest']['spec']['instructions'] == instructions['to']
    # A draft changed after the card: the old approval builds nothing.
    assert seen['first'] is not None and seen['after'] == seen['first'], (seen['first'], seen['after'])
    assert 'changed' in seen['second_result'], seen['second_result']
