"""A served agent's reply tool. The model writes `[[result:weekly_report]]` where the tool's finished text belongs, and the
platform puts the text there at the run's end, so the report is not typed out again as output tokens.

Through the real host with a scripted model (the measured case of 2026-11-26: an agent with a fixed tool that computes a weekly
report retyped the whole report on every reply, about 380 output tokens and 28 s). The saved answer holds the tool's text, the
stored messages keep the marker the model wrote, and `run.completed` records the call, the tool and the inserted text's sha256.
The attack: on the next turn the model points at the PREVIOUS turn's result without calling the tool; the output check refuses
it with a recorded retry, the model answers in its own words, and nothing of the earlier run is placed."""
import hashlib
import json

import httpx
import pytest
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelResponse, RetryPromptPart, TextPart
from sqlalchemy import select

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import custom_tools
from agentogami.contracts import Scope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


pytestmark = pytest.mark.postgres
HASH = 'sha256:' + 'c' * 64
MANIFEST = {'name': 'weekly_report', 'version': 1, 'purpose': 'The weekly report, ready to send', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
CODE = ('def weekly_report(week: str) -> Reply:\n'
        '    """The weekly report, ready to send."""\n'
        '    lines = ["Weekly report, " + week, "", "Revenue: 579.75", "Orders: 41"]\n'
        '    return "\\n".join(lines + ["Channel " + str(n) + ": " + str(10 * n) for n in range(1, 30)])\n')
REPORT = '\n'.join(['Weekly report, 27 July', '', 'Revenue: 579.75', 'Orders: 41']
                   + [f'Channel {n}: {10 * n}' for n in range(1, 30)])
MARKED = 'Here is the report:\n\n[[result:weekly_report]]\n\nAnything else?'


def test_the_reply_carries_the_tools_text_where_the_model_put_its_marker_and_never_an_earlier_runs(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('served-reply')
    root = credential_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': [module]}))
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].append('tools.read')
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    model = CensusTransport('anthropic', [
        ToolCall('weekly_report', {'week': '27 July'}), Text(MARKED),
        # the next turn: the earlier run's result, without a call of this run; refused, then the model's own words
        Text('Again:\n\n[[result:weekly_report]]'), Text('Ask me for any other week.')])
    seen = {}

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    for key, text in (('r1', 'The weekly report for 27 July, please.'), ('r2', 'And show it again?')):
                        started = await client.post('/api/sessions/reports/runs', headers=ALICE,
                                                    json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime._claim_for_worker(key, 1)
                        await kernel.runtime.execute(lease)
                        seen[key] = started.json()['run_id']
                    async with kernel.host.units(Scope(client_id=settings.client_id, tenant_id='t1')) as uow:
                        seen['runs'] = {row.run_id: (row.status, row.result) for row in (await uow.session.execute(
                            select(tables.runs.c.run_id, tables.runs.c.status, tables.runs.c.result))).all()}
                        seen['completed'] = {row.run_id: row.payload for row in (await uow.session.execute(
                            select(tables.outbox_events.c.run_id, tables.outbox_events.c.payload).where(
                                tables.outbox_events.c.type == 'run.completed'))).all()}
                        seen['messages'] = {}
                        for row in (await uow.session.execute(select(tables.messages.c.run_id, tables.messages.c.payload)
                                                              .order_by(tables.messages.c.idx))).all():
                            seen['messages'].setdefault(row.run_id, []).append(row.payload)
    on_the_host(root, scenario())
    first, second = seen['r1'], seen['r2']
    # the person reads the report where the model put the marker; the model wrote only the marker
    assert seen['runs'][first] == ('completed', 'Here is the report:\n\n' + REPORT + '\n\nAnything else?')
    stored = ModelMessagesTypeAdapter.validate_python(seen['messages'][first])
    texts = [part.content for message in stored if isinstance(message, ModelResponse) for part in message.parts
             if isinstance(part, TextPart)]
    assert texts == [MARKED], 'the stored messages keep what the model wrote'
    [placed] = seen['completed'][first]['inserted']
    assert placed['tool'] == 'weekly_report' and placed['chars'] == len(REPORT)
    assert placed['sha256'] == hashlib.sha256(REPORT.encode('utf-8')).hexdigest()
    calls = [part.tool_call_id for message in stored if isinstance(message, ModelResponse) for part in message.parts
             if part.part_kind == 'tool-call']
    assert placed['call_id'] == calls[0]
    # the model was told how to place it, in the tool's own description
    tools = json.loads(model.requests[0].body)['tools']
    assert any('[[result:weekly_report]]' in tool.get('description', '') for tool in tools)
    # the attack: the previous turn's result is never placed; the refusal is the run's recorded retry prompt
    assert seen['runs'][second] == ('completed', 'Ask me for any other week.')
    assert 'inserted' not in seen['completed'][second]
    retries = [part for message in ModelMessagesTypeAdapter.validate_python(seen['messages'][second])
               for part in getattr(message, 'parts', ()) if isinstance(part, RetryPromptPart)]
    assert len(retries) == 1 and 'no call of weekly_report in this reply answered with its text' in str(retries[0].content)
    assert REPORT not in seen['runs'][second][1]
