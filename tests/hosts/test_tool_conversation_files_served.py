"""A served agent's designed tool reads a file of the conversation by reference.

The effect the lean trial measured (uc09 outside sets): the model wrote the whole attached export out again as the tool call's
input on every reply. Here, on the delivered host with a scripted model, the person attaches a weekly export and asks a question;
the model's tool call is `{"export": "weekly.csv"}` and the tool, in its own process, sums the real file. The same call names a
block pasted in the person's message (the frame a try and a self-test case carry files in). The attacks: another person's upload,
another tenant's upload in a session of the same id, its name, and a path are each refused with the files THIS conversation has;
the recorded result holds the file's sha256 and size, which match what the tool computed from what it received, and no event of
the run holds the file's rows."""
import hashlib
import json

import httpx
import pytest
from sqlalchemy import select

from test_api import ALICE, BOB, CAROL, api_db, no_network, on_the_host, token_values  # noqa: F401  (fixtures)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami import custom_tools
from agentogami.contracts import Scope
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """The tool's own semantics, on the local, unconfined runner opted in by name (agentogami/testing/custom_tools_local.py)."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


pytestmark = pytest.mark.postgres
HASH = 'sha256:' + 'c' * 64
MANIFEST = {'name': 'weekly_total', 'version': 1, 'purpose': 'The revenue total of one weekly export', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
CODE = ('import csv\nimport hashlib\n\n\n'
        'def weekly_total(export: File, week: str = "") -> dict:\n'
        '    """The revenue total of one weekly export."""\n'
        '    rows = [row for row in csv.DictReader(export.splitlines()) if not week or row["week"] == week]\n'
        '    return {"rows": len(rows), "revenue": round(sum(float(row["revenue"]) for row in rows), 2),\n'
        '            "received": hashlib.sha256(export.encode("utf-8")).hexdigest()}\n')
EXPORT = ('week,channel,revenue\n2026-07-20,Online,120.50\n2026-07-27,Online,99.50\n2026-07-27,Harbour shop,300.00\n'
          '2026-07-27,Market St shop,180.25\n')
PASTED = 'week,channel,revenue\n2026-08-03,Online,10.00\n2026-08-03,Online,5.00'
QUESTION = ('What did we take in the week of 27 July?\n\n[File: august.csv]\n' + PASTED + '\n[End of file august.csv]')


def _results(request):
    """The tool results of one recorded model request, in order, as the JSON line each holds."""
    out = []
    for message in request['messages']:
        for block in message.get('content', []):
            if isinstance(block, dict) and block.get('type') == 'tool_result':
                text = block['content'][0]['text']
                out.append(json.loads(next(line for line in text.splitlines() if line.startswith('{'))))
    return out


def test_a_served_agent_reads_the_attached_export_by_its_name_and_never_another_conversations_file(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('served-file')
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
    calls = []
    model = CensusTransport('anthropic', [
        ToolCall('weekly_total', {'export': 'bob-only.csv'}),          # another person's upload, by its name
        ToolCall('weekly_total', {'export': '<bob ref>'}),             # ... and by its artifact reference
        ToolCall('weekly_total', {'export': 'tenant-two.csv'}),        # another tenant's upload in a session of the same id
        ToolCall('weekly_total', {'export': '../work/inputs/weekly.csv'}),
        ToolCall('weekly_total', {'export': 'weekly.csv', 'week': '2026-07-27'}),
        ToolCall('weekly_total', {'export': 'august.csv'}),
        Text('We took 579.75 in the week of 27 July.')])
    secrets = key_secrets(**token_values())

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            # the platform's host (products: Studio's upload route), where the lean trial's agents answered their outside sets
            async with open_kernel(host, load_client(root, 'dev'), http_client=http,
                                   products=ProductServices(tmp_path / 'workspaces')) as kernel:
                app = create_app(kernel, await authenticator_for(kernel))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                    async def upload(headers, session, name, data):
                        response = await client.post(f'/api/sessions/{session}/attachments', headers=headers,
                                                     files=[('files', (name, data, 'text/csv'))])
                        assert response.status_code == 201, response.text
                        return response.json()[0]['artifact_ref']
                    bob_ref = await upload(BOB, 'bobs', 'bob-only.csv', b'week,channel,revenue\n2026-07-27,Online,1.00\n')
                    await upload(CAROL, 'reports', 'tenant-two.csv', b'week,channel,revenue\n2026-07-27,Online,2.00\n')
                    mine = await upload(ALICE, 'reports', 'weekly.csv', EXPORT.encode('utf-8'))
                    model._replies[1] = ToolCall('weekly_total', {'export': bob_ref})   # the ref is known only now
                    started = await client.post('/api/sessions/reports/runs', headers=ALICE,
                        json={'input': QUESTION, 'request_key': 'week-27', 'attachment_refs': [mine]})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('week-27', 1)
                    await kernel.runtime.execute(lease)
                    calls.append((mine, json.loads(model.requests[-1].body)))
                    async with kernel.host.units(Scope(client_id=settings.client_id, tenant_id='t1')) as uow:
                        events = (await uow.session.execute(select(tables.outbox_events.c.type,
                            tables.outbox_events.c.payload).where(
                            tables.outbox_events.c.client_id == settings.client_id))).all()
                    calls.append(events)
    on_the_host(root, scenario())
    (mine, request), events = calls
    # what the model wrote as each call's input: the name, never the file
    uses = [block['input'] for message in request['messages'] if message['role'] == 'assistant'
            for block in message['content'] if isinstance(block, dict) and block.get('type') == 'tool_use']
    assert uses[4] == {'export': 'weekly.csv', 'week': '2026-07-27'}
    results = _results(request)
    for refused in results[:4]:
        assert refused['error'] == 'file_not_in_conversation', refused
        listed = refused['message'].partition('shown: ')[2]
        assert listed == 'weekly.csv, august.csv.', refused     # this conversation's files only
    assert 'never a path' in results[3]['message']
    digest = hashlib.sha256(EXPORT.encode('utf-8')).hexdigest()
    assert results[4]['result'] == {'rows': 3, 'revenue': 579.75, 'received': digest}
    assert results[4]['files'] == [{'input': 'export', 'name': 'weekly.csv', 'source': 'attachment', 'ref': mine,
                                    'sha256': digest, 'bytes': len(EXPORT.encode('utf-8'))}]
    pasted = hashlib.sha256(PASTED.encode('utf-8')).hexdigest()
    assert results[5]['result'] == {'rows': 2, 'revenue': 15.0, 'received': pasted}
    assert results[5]['files'] == [{'input': 'export', 'name': 'august.csv', 'source': 'pasted', 'ref': None,
                                    'sha256': pasted, 'bytes': len(PASTED.encode('utf-8'))}]
    # the call records (dispatch's events) hold the reference and the digest, never the file's rows
    assert not any('Market St shop,180.25' in json.dumps(payload) for _, payload in events)
