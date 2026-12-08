"""The conditions the brain put in the instructions that the client did not state are on the
build card as "I assumed: ...", and the approval binds them.

In the weak uc22 run the brain's instructions made every email wait for Dee's approval of a batch; the client had also asked for a
single draft for a named lead, and nobody saw the added condition before the build. The cheapest form: the brain lists what it
assumed (`record_setting` `assumed`, one condition per line; an empty value clears the list), the host puts the list in the build
manifest the approval binds, and the card shows it. A list changed after the card was shown makes that approval stale: nothing is
built. No live model, no network.
"""
import json
from types import SimpleNamespace

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.buildspec_destination import build_card
from brain import designer_ops as ops

# The uc22 brief's shape: Dee approves each batch, and the team also asks for one email for a named lead.
NEEDS = ('Draft follow-up emails for our leads. Dee approves each batch of leads before any email goes out. '
         'When someone asks for one email for a named lead, write that email.')
INSTRUCTIONS = ('You write follow-up emails for the sales team. Wait for Dee\'s approval of the batch before you write emails. '
                'Once a batch is approved, write one email per lead with the subject line first and the footer last.')
ASSUMED = ('Every email waits for Dee\'s approval of a batch, also a single draft for a named lead.\n'
           'At most 20 leads in one batch.')


def _entry(value, setting='assumed'):
    return ops.EvidenceEntry(setting=setting, value=value, kind='page', evidence='the instructions', tile='purpose')


def test_the_latest_assumed_entry_is_the_list_one_line_each_and_an_empty_value_clears_it():
    state = lambda *entries: SimpleNamespace(evidence=entries)   # noqa: E731
    assert ops.design_assumptions(state(_entry(ASSUMED))) == (
        'Every email waits for Dee\'s approval of a batch, also a single draft for a named lead.', 'At most 20 leads in one batch.')
    assert ops.design_assumptions(state(_entry(ASSUMED), _entry('  \n'))) == (), 'the latest entry wins, and empty clears'
    assert ops.design_assumptions(state(_entry(' - Only staff ask.\n\n'))) == ('Only staff ask.',)
    assert ops.design_assumptions(state()) == () and ops.design_assumptions(None) == ()
    settings, _ = ops.coverage_inputs(state(_entry(ASSUMED)))
    assert 'assumed' not in settings, 'the list is not an agent setting a case could test'


CARD = {'build_profile': {'profile': 'assist', 'revision': 0, 'actor': None},
        'build_audience': {'audience': 'internal', 'revision': 0, 'actor': None},
        'spec': {'profile': 'assist', 'audience': 'internal'}, 'purpose': None, 'self_test_cap': None}


def test_the_card_shows_the_assumed_list_and_a_card_without_one_is_as_before():
    card = build_card({**CARD, 'assumed': ['At most 20 leads in one batch.']})
    assert card['assumed'] == ['At most 20 leads in one batch.']
    assert 'assumed' not in build_card(CARD)




def _results(model):
    return [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
            for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']


@pytest.mark.postgres
def test_uc22_the_card_says_what_the_brain_assumed_and_a_list_changed_after_the_card_builds_nothing(
        brain_api_db, brain_client, tmp_path):
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport, Text, ToolCall
    from tests.hosts.test_blueprint_typed_draft import _with_build_scope
    from tests.hosts.test_brain_connection_services import on_the_host
    from tests.hosts.test_brain_designer_tools_native import say, with_designer_tool
    with_designer_tool(brain_client)
    _with_build_scope(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'assumed-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    seen = {}

    first = {'ops': [{'op': 'set_purpose', 'text': INSTRUCTIONS, 'evidence': say(NEEDS)}]}
    listed = {'ops': [{'op': 'record_setting', 'setting': 'assumed', 'value': ASSUMED, 'tile': 'purpose',
                       'evidence': {'kind': 'page', 'text': 'Wait for Dee\'s approval of the batch before you write emails.'}}]}

    async def listed_after_reading(_):
        seen['instructions_result'] = json.loads(_results(seen['model'])[-1])
        return ToolCall('propose_agent_ops', listed)

    async def build(_):
        draft = ops.loads(products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH))
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    async def after_build(_):
        seen['build_result'] = _results(seen['model'])[-1]
        return Text('The build did not run.')

    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': NEEDS}),
        ToolCall('propose_agent_ops', first), listed_after_reading, Text('Drafted.'),
        build, after_build])   # the build waits for the card; the brain's next request comes after the decision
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
                    await turn('design', f'{NEEDS} Please design it.')
                    assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                                          json={'profile': 'act', 'expected_revision': 0})).status_code == 200
                    await turn('build', 'Build it')
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()
                    seen['card'] = json.loads(approval['description'])['card']
                    # The attack: the list changes while the card waits (the brain drops the condition the client would strike),
                    # written exactly as an accepted batch leaves the draft. The card the client approves is the old one.
                    store = products.owned(actor, wid)
                    draft = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
                    dropped = ops.merge_evidence(draft.evidence, (_entry('At most 20 leads in one batch.'),))
                    store.write_file(wid, ops.DRAFT_PATH, ops.dumps(draft.model_copy(update={'evidence': dropped})),
                                     authority='brain')
                    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                                             json={'decision': 'approve', 'revision': approval['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('build', 1)
                    await kernel.runtime.execute(lease)
                    seen['status'] = products.owned(actor, wid).status(wid)
    on_the_host(brain_client, scenario())

    # The brain is asked, when it writes the instructions, to list what the client did not state (or remove it, or ask once).
    assert 'record_setting assumed' in seen['instructions_result']['assumed'], seen['instructions_result']
    # The card shows the list, one line each, before the client approves.
    assert seen['card']['assumed'] == list(ASSUMED.split('\n')), seen['card']
    # A list changed after the card: the approval of the old card no longer applies, and nothing is built.
    assert seen['status'].get('spec_current') is None, seen['status']
    assert seen['build_result'] == 'approved build manifest changed', seen['build_result']
