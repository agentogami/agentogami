"""05.26: private success receipt has the existing probe generation lifecycle."""
import asyncio

import httpx
import pytest
from sqlalchemy import select

from test_api import ALICE, api_db, no_network, on_the_host
from test_http_credential_probe import http_api, save_http
from test_sealed_credentials import credential_root
from agentogami.contracts import NotFound
from agentogami.hosts.credential_schema import sealed

pytestmark = pytest.mark.postgres


def test_t0526_success_receipt_clears_at_probe_begin_and_rotation(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        pause = [False]
        async def wire(request):
            if pause[0]:
                entered.set()
                await release.wait()
            return httpx.Response(200, json={'account_id': 'configured-account'})
        async with http_api(api_db, tmp_path, root, wire) as (client, service, host, model, probe):
            actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
            async def receipt():
                async with host.engine.connect() as connection:
                    return (await connection.execute(select(sealed.c.success_proof, sealed.c.last_test).where(
                        sealed.c.client_id == actor.client_id, sealed.c.tenant_id == actor.tenant_id,
                        sealed.c.ref == 'http-key'))).one()
            await save_http(client)
            assert (await client.post('/api/credentials/http-key/test', headers=ALICE)).json()['ok']
            digest, outcome = await receipt()
            assert len(digest) == 64 and outcome == 'ok'
            pause[0] = True
            pending = asyncio.create_task(client.post('/api/credentials/http-key/test', headers=ALICE))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert await receipt() == (None, 'testing'), 'probe begin must durably retire the prior receipt'
            finally:
                release.set()
                result = await pending
            assert result.json()['ok']
            assert (await receipt())[0] == digest
            assert (await service.current_tests(actor, ['http-key']))[0]['current_success']
            # Identity is current at the projection too, not just at the old probe.
            authority = service._authority
            class Revoked:
                async def current(self, *args):
                    return None
            service._authority = Revoked()
            with pytest.raises(NotFound, match='no credential authority'):
                await service.current_tests(actor, ['http-key'])
            service._authority = authority
            await save_http(client, revision=0)
            assert await receipt() == (None, None), 'rotation must clear proof along with cached success'
            assert not (await service.current_tests(actor, ['http-key']))[0]['current_success']
            assert model.requests == []
    on_the_host(root, scenario())
