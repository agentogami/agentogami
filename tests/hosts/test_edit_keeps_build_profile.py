"""A built agent can be changed by talking to the Brain, whatever its tools need.

The first design of an agent whose tools wait for approval is judged as the build makes it (`act`), because nobody chose a profile
yet. Approving its card records the choice, and a later change was then judged under the draft's own starting value (`assist`),
which admits no approval: the Brain was refused for good, and sent the client to a setting nobody has. The same dead end met an agent
approved while it only answered (recorded as `assist`) that later gets a tool that asks.

The agent here uses a client's MCP server whose `change` tool the server does not mark read-only, so each call asks a person."""
import json
from pathlib import Path

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _configure, _results, _serve, _turn
from test_quality_native import approve_card
from agentogami import client_mcp
from agentogami.contracts import SpecRef
from agentogami.hosts import client_mcp as host_mcp
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from brain import designer_ops as ops
from brain.connector_drafts import CONNECTOR_PATH

pytestmark = pytest.mark.postgres
REPO = Path(__file__).resolve().parents[2]
WORDS = 'Look up records in our CRM server'
PURPOSE = 'Answer questions about CRM records for customers.'
SAID = {'kind': 'client_words', 'text': WORDS}


def _tools(*names):
    return {'op': 'add_mcp_server', 'name': 'crm', 'tools': list(names), 'evidence': SAID}


SHORTER = {'op': 'edit_purpose', 'old': PURPOSE, 'new': PURPOSE + ' Use short sentences.', 'evidence': SAID,
           'why': 'The client asked for short sentences.'}


class Brain:
    """One client talking to the Brain about one agent: each `change` is a batch of the Brain's and then its build call."""

    def __init__(self, brain_api_db, brain_client, tmp_path):
        self.settings, self.client, self.products = _configure(brain_api_db, tmp_path, brain_client)
        owner = _who(self.settings.client_id)
        self.wid = self.products.create(owner)
        pins = {'lookup': 'sha256:' + '1' * 64, 'change': 'sha256:' + '2' * 64}
        listed = client_mcp.declaration_of(name='crm', url='https://crm.example.com/mcp', auth_kind='none', owner={
            'client_id': owner.client_id, 'tenant_id': owner.tenant_id, 'subject_id': owner.subject_id})
        entries = client_mcp.classify('crm', pins, {'lookup': True})
        module = host_mcp._write(self.client.root, {**listed, 'tools': entries})
        # the record `propose_connector` keeps of a server it connected and listed; no server is contacted here
        path = self.store._proposal_path(self.wid, CONNECTOR_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'drafts': {'mcp:crm': {'mcp': {'module': module, 'modules': [module], 'entries': entries}}}}),
                        encoding='utf-8')
        self.model = CensusTransport('anthropic', [])
        self.turns = 0

    @property
    def store(self):
        return self.products.store()

    def draft(self):
        return ops.loads(self.store.read_file(self.wid, ops.DRAFT_PATH))

    async def change(self, *batch, first=False):
        """(what the batch answered, the open build cards)."""
        async def build(_):
            return ToolCall('brain.build_agent', {'workspace_id': self.wid, 'spec_hash': 'sha256:' + self.draft().spec_hash})
        self.model._replies.extend([*([ToolCall('record_needs', {'statements': WORDS})] if first else []),
                                   ToolCall('propose_agent_ops', {'ops': list(batch)}), build, Text('Done.')])
        self.turns += 1
        self.run = await _turn(self.api, self.kernel, self.wid, f'turn-{self.turns}')
        self.model._replies.clear()
        answers = [json.loads(block['content'][0]['text']) for block in _results(self.model)
                   if block['content'][0]['text'].startswith('{"ok"')]
        cards = [json.loads(item['description'])['card'] for item in (await self.api.get('/api/approvals', headers=_headers())).json()]
        assert answers, _results(self.model)[-2:]
        return answers[-1], cards

    async def approve(self):
        self.model._replies.append(Text('Built.'))
        await approve_card(self.api, self.kernel, self.run, f'card-{self.turns}')
        return (await self.kernel.composer._snapshot(SpecRef.model_validate(self.store.status(self.wid)['spec_ref']))).profile.value

    def play(self, scenario):
        async def go():
            async with _serve(self.settings, self.client, self.products, self.model) as (self.api, self.kernel):
                assert (await self.api.put(f'/api/workspaces/{self.wid}/sessions/brain:{self.wid}/mode', headers=_headers(),
                                           json={'selected_mode': 'work'})).status_code == 200
                await scenario()
        run_async(go())


def test_a_built_agent_whose_tools_ask_for_approval_takes_a_change_and_opens_its_next_card(brain_api_db, brain_client, tmp_path):
    brain = Brain(brain_api_db, brain_client, tmp_path)

    async def scenario():
        purpose = {'op': 'set_purpose', 'text': PURPOSE, 'evidence': SAID}
        answer, cards = await brain.change(purpose, _tools('lookup', 'change'), first=True)
        assert answer['ok'] is True, json.dumps(answer)
        [card] = cards
        assert card['profile']['value'] == 'act' and card['profile']['needed_by_design'] is True
        assert await brain.approve() == 'act'
        assert brain.store.build_profile(brain.wid)['profile'] == 'act'
        answer, cards = await brain.change(SHORTER)
        assert answer['ok'] is True, json.dumps(answer)
        [card] = cards
        assert card['profile']['value'] == 'act'
        assert await brain.approve() == 'act' and brain.draft().spec['instructions'].endswith('Use short sentences.')
    brain.play(scenario)


def test_an_agent_approved_without_a_tool_that_asks_can_get_one(brain_api_db, brain_client, tmp_path):
    """An agent that only talks is approved as it is. The first card showed the default `assist` and its approval recorded it. A later tool that asks needs `act`: the next card
    shows it as needed by the design, as a first design's does, and the client's approval of that card is the choice."""
    brain = Brain(brain_api_db, brain_client, tmp_path)

    async def scenario():
        purpose = {'op': 'set_purpose', 'text': PURPOSE, 'evidence': SAID}
        _, [card] = await brain.change(purpose, first=True)
        assert (card['profile']['value'], card['profile']['default']) == ('assist', True)
        assert await brain.approve() == 'assist'
        stored = brain.store.build_profile(brain.wid)
        assert (stored['profile'], stored['revision']) == ('assist', 1)
        answer, cards = await brain.change(_tools('lookup', 'change'))
        assert answer['ok'] is True, json.dumps(answer)
        [card] = cards
        assert card['profile']['value'] == 'act' and card['profile']['needed_by_design'] is True
        assert brain.store.build_profile(brain.wid) == stored, 'only the approval of the card records the choice'
        assert await brain.approve() == 'act'
        stored = brain.store.build_profile(brain.wid)
        assert (stored['profile'], stored['revision'], stored['actor']['subject_id']) == ('act', 2, 'u1')
        answer, [card] = await brain.change(SHORTER)
        assert answer['ok'] is True and card['profile']['value'] == 'act'
    brain.play(scenario)


def test_attack_a_profile_the_client_picked_is_never_changed_and_the_refusal_says_what_the_brain_can_do(
        brain_api_db, brain_client, tmp_path):
    brain = Brain(brain_api_db, brain_client, tmp_path)

    async def scenario():
        purpose = {'op': 'set_purpose', 'text': PURPOSE, 'evidence': SAID}
        await brain.change(purpose, first=True)
        await brain.approve()
        # the client's own click on the choice, after the card recorded the default
        picked = await brain.api.put(f'/api/workspaces/{brain.wid}/composition/profile', headers=_headers(),
                                     json={'profile': 'assist', 'expected_revision': 1})
        assert picked.status_code == 200, picked.text
        before = brain.draft()
        answer, cards = await brain.change(_tools('lookup', 'change'))
        assert answer['ok'] is False and brain.draft().spec == before.spec and cards == [], answer
        assert brain.store.build_profile(brain.wid)['profile'] == 'assist'
        [refusal] = answer['refusals']
        assert (refusal['rule'], refusal['where']) == ('mcp-approval', 'mcp.crm.allow.change.approval')
        said = refusal['message'] + ' ' + refusal['hint']
        assert 'Leave out the connection' in said and 'open the build card' in said, 'a step the Brain can take by itself'
        assert 'use a profile' not in said and 'setting' not in said and 'Composition' not in said, said
        # the words the Brain hands on are the ones on the card
        shown = json.loads((REPO / 'ui/src/i18n/messages/en.json').read_text(encoding='utf-8'))
        assert f'"{shown["buildcard.profile"]}"' in said and f'"{shown["buildcard.profile.act"]}"' in said, said
    brain.play(scenario)
