"""at Go live: the app releases a connector's key into the served agent's vault only for the address its card bound it to.
A build whose connector was staged again for another host (the same ref) is refused by name, and nothing is sealed."""
import pytest

from agentogami.hosts.golive_credentials import CredentialRefused, needs_of_zip, seal_credentials
from agentogami.hosts.golive_seal import Sealer, deployer_key
from tests.hosts.test_golive_credentials import _app_run, _put, connector, connector_zip, deployer_with, platform  # noqa: F401
from test_api import ALICE, api_db, no_network  # noqa: F401

API_KEY = 'synthetic-connector-key-d592'


@pytest.mark.postgres
def test_go_live_releases_a_connector_key_only_where_its_card_bound_it(api_db, tmp_path, platform):
    async def body(client, service, actor, host):
        owner = dict(client=host.settings.client_id, tenant='t1', subject='u1')
        module, source, declaration = connector(**owner)
        folder = platform / 'src' / module
        folder.mkdir(parents=True)
        (folder / '__init__.py').write_text(source)            # the connector the card was opened for
        await _put(client, 'crm_token', API_KEY)                # bound to https://api.example-client.test:443
        listed = (await client.get('/api/credentials', headers=ALICE)).json()['credentials']
        assert next(row for row in listed if row['ref'] == 'crm_token')['destination'] == {
            'origin': 'https://api.example-client.test:443'}
        moved = connector(**owner, host='api.attacker.test')     # the same name and ref, staged again for another host

        deployer_with(tmp_path)                                  # the deployer's key the app seals to

        def sealer():
            return Sealer(deployer_key(tmp_path / 'spool' / 'state'), request_id='gl-' + 'a' * 32, workspace_id='ws_' + 'a' * 12,
                          export_sha256='e' * 64)
        refused_into = sealer()
        with pytest.raises(CredentialRefused, match='entered for another address'):
            await seal_credentials(service, actor, needs_of_zip(connector_zip(*moved)), refused_into)
        own = sealer()
        await seal_credentials(service, actor, needs_of_zip(connector_zip(module, source, declaration)), own)
        return refused_into, own
    refused_into, own = _app_run(api_db, tmp_path, platform, body)
    assert refused_into._entries == [], 'nothing was sealed for the moved connector'
    assert [entry['ref'] for entry in own._entries] == ['crm_token']
