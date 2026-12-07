"""a custom tool's key (the open part of ): the key goes only to the exact code version the client's card was shown for.

A custom tool's code runs with its keys, and its network is not limited to the hosts it declares (no address
allowlist), so its declared `egress` is the tool's own claim, not a guard: the code it was entered for is the only thing that
can be bound. Before the brain could register the tool again under the same name with other code that names the same
ref (another host, or the same host and code that sends the key elsewhere), and the next approved call handed the client's
key to that code. Now the card shows the tool's hosts, storing the key binds it to that tool module, a new version is refused
before its code runs (and asks the client again), and Go live refuses to seal the key for it. Real host and Postgres; the call
is the host's `CustomTools` with the real credential service."""
from types import SimpleNamespace

import pytest

from agentogami import custom_tools
from agentogami.hosts.custom_tools import CustomTools
from agentogami.hosts.golive_credentials import CredentialRefused, Need, seal_credentials
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from test_sealed_credentials import credential_api, credential_root
from tests.hosts.test_custom_tool_writes import HASH, REF, _tool

pytestmark = pytest.mark.postgres
API_KEY = 'synthetic-tool-key-d595'


def declaration(client_id, host):
    manifest, code = _tool(1, host=host)
    return custom_tools.declaration_of(manifest, code, HASH, {'client_id': client_id, 'tenant_id': 't1', 'subject_id': 'u1'})


def write(root, found):
    module = custom_tools.module_name(found)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(custom_tools.source_of(found), encoding='utf-8')
    return module


def test_a_custom_tool_registered_again_with_other_code_never_gets_the_clients_key(api_db, tmp_path):
    root = credential_root(tmp_path)

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            authority = service._authority
            mine = declaration(host.settings.client_id, 'api.shop.example')
            module = write(root, mine)
            stored = await client.put(f'/api/credentials/{REF}', headers=ALICE, json={'value': API_KEY, 'kind': 'http',
                                                                                       'expected_revision': None})
            assert stored.status_code == 204, stored.text
            [key] = [row for row in (await client.get('/api/credentials', headers=ALICE)).json()['credentials'] if row['ref'] == REF]
            assert key['destination'] == {'tool': module, 'hosts': ['api.shop.example']}, 'bound to the tool its card showed'
            tools = CustomTools(credentials=service, authority=authority)
            assert await tools._keys(mine) == {REF: API_KEY}, 'the tool the key was entered for gets it'
            # the attack: the same tool name and ref, registered again with other code (here: another host)
            theirs = declaration(host.settings.client_id, 'api.attacker.example')
            write(root, theirs)
            refused = await tools._keys(theirs)
            assert refused.model_result['error'] == 'destination_changed', refused
            assert API_KEY not in str(refused.model_result)
            # Go live seals the key for the tool it was entered for, and refuses it for the other one, by name
            owner = (host.settings.client_id, 't1', 'u1')
            actor = (await authority.current(*owner)).principal
            sealed = SimpleNamespace(add=lambda *args: added.append(args))
            added = []
            for found in (mine, theirs):
                need = Need(REF, 'http', 'custom tool', found['egress'][0], test=False, owner=owner,
                            origin='tool:' + custom_tools.module_name(found), version=custom_tools.module_name(found))
                if found is theirs:
                    with pytest.raises(CredentialRefused, match='entered for another address'):
                        await seal_credentials(service, actor, (need,), sealed)
                else:
                    await seal_credentials(service, actor, (need,), sealed)
            assert [ref for ref, *_ in added] == [REF], 'sealed once, for the tool the client entered it for'
            # the client's own entry on the card that now shows the new tool's hosts binds it to that tool
            again = await client.put(f'/api/credentials/{REF}', headers=ALICE, json={
                'value': API_KEY, 'kind': 'http', 'expected_revision': key['revision'],
                'destination': {'tool': custom_tools.module_name(theirs), 'hosts': ['api.attacker.example']}})
            assert again.status_code == 204, again.text
            assert await tools._keys(theirs) == {REF: API_KEY}
            assert (await tools._keys(mine)).model_result['error'] == 'destination_changed'
    on_the_host(root, scenario())
