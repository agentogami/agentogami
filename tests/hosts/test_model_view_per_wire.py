"""The model's view of one turn is the same on every wire (adversarial review 2026-11-29, P2).

One representative turn of a delivered agent with the date on: the instructions, the person's message and the platform's
context note (the reply-language line and "Today is ..."), as the request body sends them on the anthropic wire (Messages) and on
the openai wire (Chat Completions). Each body is read back into the model's view, a list of (role, text): the system part first,
then the turns, a turn's blocks joined by a blank line as the openai wire joins a request's user parts (`gateway/provider_types.py`,
`_one_user_turn`). The golden is that view's shape, and the two wires' views must be equal. Found live (model-gap review
2026-11-29, 2.1): the note went out on the openai wire as a second user message after the person's, so a Terra agent took the
person's message for the one before and passed `message-1`."""
import json

import httpx
import pytest

from test_api import ALICE, api_client, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text

PERSON = 'Here is last week\'s export, can you total it?\n\nweek,channel,revenue\n2026-07-20,Online,120.50\n2026-07-20,Shop,79.50'
INSTRUCTIONS = 'When asked how long a text is, call the text.word_count tool'
"""A line of the example agent's instructions (`examples/assist_minimal/agent.yaml`)."""


def _texts(content):
    """The text of a message's content: a string, or its text blocks joined by a blank line (images and other parts left out)."""
    if isinstance(content, str):
        return content
    return '\n\n'.join(block['text'] for block in content if block.get('type') == 'text')


def _view(wire, body):
    """The model's view of `body` on `wire`: [('system', the system text), (role, text), ...]."""
    if wire == 'anthropic':   # the system blocks, then the messages
        system = _texts(body.get('system', ''))
        turns = [(message['role'], _texts(message['content'])) for message in body['messages']]
    else:                     # the system messages (one per instruction part, or merged with a blank line), then the rest
        system = '\n\n'.join(_texts(message['content']) for message in body['messages']
                             if message['role'] in ('system', 'developer'))
        turns = [(message['role'], _texts(message['content'])) for message in body['messages']
                 if message['role'] not in ('system', 'developer')]
    return [('system', system), *turns]


def _one_turn(api_db, tmp_path, wire):
    root = api_client(tmp_path)
    if wire == 'openai':
        edit_yaml(root / 'deploy/dev.yaml', lambda deploy: deploy['providers']['anthropic'].update(
            wire='openai', base_url='https://api.openai.com/v1'))
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport(wire, [Text('Last week took 200.00.')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   products=ProductServices(tmp_path / 'workspaces')) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    started = await client.post('/api/sessions/view/runs', headers=ALICE,
                                                json={'input': PERSON, 'request_key': 'one', 'attachment_refs': []})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('one', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(root, scenario())
    [request] = model.requests
    return _view(wire, json.loads(request.body))


@pytest.mark.postgres
def test_one_turn_reaches_the_model_in_the_same_order_and_roles_on_every_wire(api_db, tmp_path_factory):
    views = {wire: _one_turn(api_db, tmp_path_factory.mktemp(f'view-{wire}'), wire) for wire in ('anthropic', 'openai')}
    for wire, view in views.items():
        # the golden: the instructions as the system part, then ONE user turn: the person's message, whole and first, then the
        # platform's note (the reply language, then the date, last)
        assert [role for role, _ in view] == ['system', 'user'], (wire, view)
        (_, system), (_, turn) = view
        assert INSTRUCTIONS in system and PERSON not in system and 'Today is ' not in system, (wire, system)
        assert turn.startswith(PERSON + '\n\n'), (wire, turn)
        note = turn[len(PERSON) + 2:].split('\n\n')
        assert len(note) == 2 and 'reply in English' in note[0] and note[1].startswith('Today is '), (wire, note)
    assert views['anthropic'] == views['openai'], 'the model sees the same turn on both wires'
