"""Lane G through the real kernel: the guards around the brain's tools inside a real Work run.

A scripted model calls the packaged brain's tools in ONE run (one turn). The workspace is real, the dispatch is real, the
results are what the model is shown. No live model.
"""
import json

import httpx
import pytest
import yaml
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

pytestmark = pytest.mark.postgres
WORDS = 'Help café staff answer questions about our menu'
DECISION = {'line': 'Answer from the menu', 'why': 'staff asked', 'kind': 'designer-added'}
BAD_OP = {'op': 'add_capability', 'capability': 'telepathy', 'config': {}, 'evidence': {'kind': 'client_words', 'text': WORDS}}


def _draft(n):
    return json.dumps({'v': 1, 'toggles': {}, 'system_prompt': f'Answer simply {n}', 'dials': {'max_cost_usd': 0.5}})


def _with_notes(root):
    deploy_path = root / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].extend(['workspace.propose', 'workspace.notes'])
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')


def test_one_turn_through_the_real_dispatch_shows_every_guard(brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.testing.brain_notes import serve_earlier_note_tools
    serve_earlier_note_tools(monkeypatch)   # RF-22: the typed-record path of the earlier note tools
    from tests.hosts.test_brain_connection_services import on_the_host
    _with_notes(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'p11-workspaces')
    wid = products.create(_who(settings.client_id))
    script = [ToolCall('record_needs', {'statements': WORDS}),                          # 1  recorded S1
              ToolCall('update_briefing', {'text': 'Cafe menu bot.'}),                  # 2  applied
              ToolCall('update_briefing', {'text': 'Cafe menu bot, v2.'}),              # 3  already_done (G3)
              ToolCall('record_needs', {'statements': WORDS}),                          # 4  changes nothing (G5)
              ToolCall('design_decision', DECISION),                                    # 5  D1
              ToolCall('design_decision', DECISION),                                    # 6  already on the log (G5)
              ToolCall('propose_agent_ops', {'ops': [BAD_OP]}),                         # 7  refused
              ToolCall('propose_agent_ops', {'ops': [BAD_OP]}),                         # 8  the same refusal again (G4)
              *[ToolCall('check_spec', {'draft': _draft(n)}) for n in range(1, 21)],   # 9..28: the 12th call carries the warning,
              Text('Where I got to: a draft, no build.')]                               # the 25th is refused (G2)
    model = CensusTransport('anthropic', script)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. Please design it.', 'request_key': 'p11-guards'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('p11', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())
    results = [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
               for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    assert len(results) == 28, results
    assert results[0].startswith('recorded S1') and results[1] == 'briefing replaced'
    assert json.loads(results[2])['applied'] is False and json.loads(results[2])['already_done']   # G3
    assert results[3].startswith('Already up to date')                                      # G5
    assert results[4].startswith('decision D1') and results[5].startswith('Already recorded as D1')
    first, second = json.loads(results[6]), json.loads(results[7])
    assert first['ok'] is False and 'repeated' not in first                                 # G4: once is a mistake
    assert second['ok'] is False and 'stop' not in second                                   # a fact, never an order to stop
    assert second['repeated'].startswith('the same refusal was repeated: propose_agent_ops: ')
    warned = [i for i, text in enumerate(results) if '12 tool calls used this turn' in text]
    assert warned == [11], 'the 12th call of the turn carries the warning, once'            # G2
    assert all('tool-call limit' not in text for text in results[:24])
    assert all(text.startswith('tool-call limit for this turn reached (24)') for text in results[24:26])
    store = products.owned(_who(settings.client_id), wid)
    log = store.read_file(wid, 'decision-log.md')
    assert log.count('### D') == 1 and store.read_file(wid, 'progress-briefing.md') == 'Cafe menu bot.\n'
    assert len([e for e in store._events(wid) if e['type'] == 'brain_note_written']) == 3, 'needs, briefing, one decision'
