"""A key pasted into a chat is caught at admission and never kept or sent in clear.

In the design chat (the person's own Studio route) each key moves into the person's vault as a pending key (`kind` `pasted`)
and the stored message, the model request and everything after them carry only a reference: `[key stored: <kind>, ref
pasted_<id>]`. The key is bound to a connection only by the person's own click (`POST /api/credentials/<pasted>/use`), or
deleted by it; no tool and no resolver ever releases a pending key, so the model can neither read nor bind it. On every other
admission (a visitor of a live agent, any route) the kernel drops the key with a note.

Each attack is checked on the record it would leak into: the model's requests (the gateway's request bodies), every row of
every table of the test schema (messages, events, run requests), the workspace files, the logs, and the brain transcript."""
import json
import logging
import re

import httpx
import pytest
from sqlalchemy import text

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secret_values  # noqa: F401
from test_api import no_network  # noqa: F401
from test_database_design_journey import _tool_results
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import NotFound, SecretRef, SecretUnavailable
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.events.pasted_keys import DROPPED
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
WOO_CK = "ck_" + "4f1a9c2e7b3d5f80a6c4e2b1d9f7a5c3e1b0d8f6"
WOO_CS = "cs_" + "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d"
ANTHROPIC = "sk-ant-api03-" + "Zq7Lm2Xv9Pw4Rt6Ny8Bk3Hd5Jf1Gs0Ac-QeWuIo_pAsDfGhJkL"
PASTE = f"سلام، کلید فروشگاه ما: {WOO_CK} و رمز: {WOO_CS} لطفا وصل کن"
STORED = re.compile(r"\[key stored: ([^\]]+?), ref (pasted_[0-9a-f]{16})\]")
SCOPES = ['tools.read', 'tools.execute', 'tasks.read', 'tasks.write', 'workspace.notes', 'workspace.propose',
          'workspace.build', 'credentials.write']


def _configure(brain_client):
    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        for token in raw['identity']['tokens'][:2]:   # alice (u1) and bob (u2), both of tenant t1 with credential authority
            token.update(client_staff=True, scopes=SCOPES)
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)


async def _leaks(schema, values):
    """Every (table, column text) of the test schema and its capability schemas that holds one of `values`."""
    engine = schema.engine()
    found = []
    try:
        async with engine.connect() as connection:
            tables = (await connection.execute(text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_type = 'BASE TABLE' AND (table_schema = :name OR table_schema LIKE :prefix)"),
                {"name": schema.name, "prefix": schema.name + "\\_%"})).all()
            for table_schema, table_name in tables:
                rows = (await connection.execute(text(
                    f'SELECT t::text FROM "{table_schema}"."{table_name}" t'))).scalars().all()
                found += [(table_name, value) for row in rows for value in values if value in row]
    finally:
        await engine.dispose()
    return found


def _last_user_text(body):
    """The person's words: the first text block of the last user message of an Anthropic request body (the platform's records
    follow them as further blocks)."""
    message = [item for item in json.loads(body)['messages'] if item['role'] == 'user'][-1]
    content = message['content']
    return content if isinstance(content, str) else [block['text'] for block in content if block.get('type') == 'text'][0]


def _files_with(root, values):
    return [str(path) for path in root.rglob('*') if path.is_file()
            and any(value.encode() in path.read_bytes() for value in values)]


def test_a_key_pasted_into_the_design_chat_is_vaulted_and_only_the_persons_click_binds_it(
        brain_api_db, brain_client, tmp_path_factory, caplog):
    caplog.set_level(logging.DEBUG)
    tmp = tmp_path_factory.mktemp('pk')
    _configure(brain_client)
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    capture = {}

    async def probe_pasted(_):
        # the brain refers to the pending key by its reference and asks for its test: nothing is released
        return ToolCall('test_connection', {'ref': capture['refs'][0]})

    model = CensusTransport('anthropic', [Text('Thanks, I see the keys are stored.'), probe_pasted, Text('Done.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority, products=products)
                alice = (await authority.current(settings.client_id, 't1', 'u1')).principal
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://pk.test') as api:
                    async def turn(words, key):
                        response = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                                                  json={'input': words, 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('pasted-key', 1)
                        await kernel.runtime.execute(lease)
                        return response

                    wid = (await api.post('/api/workspaces', headers=_headers(), json={})).json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                        json={'selected_mode': 'work'})).status_code == 200
                    await turn(PASTE, 'paste')
                    sent = model.requests[-1].body.decode()
                    assert WOO_CK not in sent and WOO_CS not in sent, 'a pasted key reached the model'
                    said = _last_user_text(sent)
                    shown = STORED.findall(said)
                    assert [label for label, _ in shown] == ['WooCommerce consumer key', 'WooCommerce consumer secret']
                    capture['refs'] = refs = [ref for _, ref in shown]
                    assert said.startswith('سلام، کلید فروشگاه ما: [key stored: ') and said.endswith(' لطفا وصل کن')

                    # the person's pending keys, never in the ordinary list
                    pending = (await api.get('/api/credentials/pasted', headers=_headers())).json()['pasted']
                    assert sorted(item['ref'] for item in pending) == sorted(refs)
                    listed = (await api.get('/api/credentials', headers=_headers())).json()['credentials']
                    assert not [item for item in listed if item['ref'] in refs]

                    # the model refers to the key and asks for its test: refused, nothing released
                    await turn('test the shop key', 'probe')
                    [tested] = _tool_results(model, 'test_connection')
                    assert json.loads(tested)['ok'] is False
                    from agentogami.hosts import http_recipes
                    with pytest.raises(SecretUnavailable):
                        await http_recipes.secret_of(app.state.credentials, alice)(SecretRef(secret=refs[0]))
                    with pytest.raises((NotFound, SecretUnavailable)):
                        await app.state.credentials._resolver(alice, refs[0]).resolve(SecretRef(secret=refs[0]))

                    # forged confirmations: another person, a reserved target, a reserved source, an ordinary key as source
                    for path, body in ((f'/api/credentials/{refs[0]}/use', {'ref': 'shop_ck', 'expected_revision': None}),):
                        forged = await api.post(path, headers=_headers('bob'), json=body)
                        assert forged.status_code == 404, forged.text
                    assert (await api.delete(f'/api/credentials/{refs[0]}', headers=_headers('bob'))).status_code == 404
                    into_pasted = await api.post(f'/api/credentials/{refs[0]}/use', headers=_headers(),
                                                 json={'ref': refs[1], 'expected_revision': 0})
                    assert into_pasted.status_code == 422, into_pasted.text
                    overwrite = await api.put(f'/api/credentials/{refs[0]}', headers=_headers(),
                        json={'value': 'x' * 20, 'kind': 'http', 'expected_revision': 0})
                    assert overwrite.status_code == 422, overwrite.text
                    assert (await api.put('/api/credentials/plain_key', headers=_headers(),
                        json={'value': 'plain-key-value-1234567890', 'kind': 'http', 'expected_revision': None})).status_code == 204
                    copied = await api.post('/api/credentials/plain_key/use', headers=_headers(),
                                            json={'ref': 'elsewhere', 'expected_revision': None})
                    assert copied.status_code == 404, 'an ordinary key is never copied to another ref'
                    pending = (await api.get('/api/credentials/pasted', headers=_headers())).json()['pasted']
                    assert sorted(item['ref'] for item in pending) == sorted(refs), 'a refused request changed nothing'

                    # the person's click binds the consumer key to the connection's ref; the pending key is gone
                    used = await api.post(f'/api/credentials/{refs[0]}/use', headers=_headers(),
                                          json={'ref': 'shop_ck', 'expected_revision': None})
                    assert used.status_code == 204, used.text
                    value = await http_recipes.secret_of(app.state.credentials, alice)(SecretRef(secret='shop_ck'))
                    assert value.reveal() == WOO_CK
                    # and deletes the secret it does not want
                    assert (await api.delete(f'/api/credentials/{refs[1]}', headers=_headers())).status_code == 204
                    assert (await api.get('/api/credentials/pasted', headers=_headers())).json()['pasted'] == []

                    transcript = await api.get(f'/api/workspaces/{wid}/brain/transcript', headers=_headers())
                    assert transcript.status_code == 200
                    assert WOO_CK not in transcript.text and WOO_CS not in transcript.text
                    assert 'pasted_' in transcript.text, 'the transcript shows the reference'
                    for request in model.requests:
                        assert WOO_CK not in request.body.decode() and WOO_CS not in request.body.decode()
    run_async(scenario())
    assert run_async(_leaks(brain_api_db, [WOO_CK, WOO_CS])) == []
    assert _files_with(tmp, [WOO_CK, WOO_CS]) == []
    assert not [record for record in caplog.records if WOO_CK in record.getMessage() or WOO_CS in record.getMessage()]


def test_a_key_sent_to_a_run_that_cannot_vault_it_is_dropped_with_a_note(brain_api_db, brain_client, tmp_path_factory):
    """A visitor's message (any admission outside the person's own Studio routes): the key is not the client's credential, so it is
    not vaulted for them; the kernel drops it at admission and the model reads a note in its place."""
    tmp = tmp_path_factory.mktemp('pkv')
    _configure(brain_client)
    settings = settings_for(brain_api_db, tmp, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp / 'workspaces')
    secrets = key_secrets(**{**_secret_values(), variable_for(KEY_REF): KEY})
    model = CensusTransport('anthropic', [Text('Please never send keys here.')])
    words = f"my key is {ANTHROPIC} can you use it?"

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                bob = (await authority.current(settings.client_id, 't1', 'u2')).principal
                run_id = await kernel.runtime.start(bob, 'visitor-chat', words, 'visitor-1')
                assert await kernel.runtime.start(bob, 'visitor-chat', words, 'visitor-1') == run_id, 'a replay is the same run'
                [lease] = await kernel.runtime.claim('pasted-key', 1)
                await kernel.runtime.execute(lease)
                sent = model.requests[-1].body.decode()
                assert ANTHROPIC not in sent and 'sk-ant' not in sent
                assert _last_user_text(sent) == f"my key is {DROPPED} can you use it?"
    run_async(scenario())
    assert run_async(_leaks(brain_api_db, [ANTHROPIC])) == []
