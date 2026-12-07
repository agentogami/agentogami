"""T05.56 browser test: the helper's page (`/c/{token}`), in Chromium, against the real host.

The host is `create_app` on real Postgres with the real credential store, served by uvicorn on a free loopback port; the
links are made through the client's authenticated API, like the product does. The Playwright side is
`ui/e2e/credential-helper.spec.ts`; it knows no secret, only the link addresses. No live call, no network.
"""
import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

LANE = Path(__file__).resolve().parents[1]
for helper in (LANE / 'tests', LANE / 'tests/hosts'):
    sys.path.insert(0, str(helper))

import pytest
import uvicorn
from sqlalchemy import select, update
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from test_credential_invites import invite_root, make, token_of
from test_sealed_credentials import credential_api

from agentogami.hosts.credential_schema import invites, sealed

pytest_plugins = ('agentogami.testing.pytest_plugin',)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_t0556_helper_page_in_a_browser(api_db, tmp_path, monkeypatch):
    monkeypatch.setenv('AGENTOGAMI_EGRESS_IP', '203.0.113.7')
    root = invite_root(tmp_path)
    database = {'host': 'db.example.com', 'port': 3306, 'database': 'shop', 'schema': 'shop', 'driver': 'mysql'}

    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            made = {
                'shop_light': await make(client, ref='shop-key-light', service='WooCommerce store', label='for Sam'),
                'shop_dark': await make(client, ref='shop-key-dark', service='WooCommerce store', label='for Sam'),
                'database': await make(client, ref='shop-db', kind='mysql', service='Shop database', destination=database),
                'persian': await make(client, ref='persian-key', service='فروشگاه من', language='fa'),
                'revoked': await make(client, ref='revoked-key'),
                'expired': await make(client, ref='expired-key'),
                'hostile': await make(client, ref='hostile-key', service='<script>window.helperXss=1</script> & Co'),
            }
            assert all(response.status_code == 201 for response in made.values()), [r.text for r in made.values()]
            await client.delete(f"/api/credentials/invites/{made['revoked'].json()['invite_id']}", headers=ALICE)
            async with host.engine.begin() as connection:
                row = (await connection.execute(select(invites).where(invites.c.invite_id == made['expired'].json()['invite_id']))).mappings().one()
                await connection.execute(update(invites).where(invites.c.invite_id == row['invite_id']).values(
                    created_at=row['created_at'] - timedelta(hours=25), expires_at=row['created_at'] - timedelta(hours=1)))
            paths = {name: response.json()['path'] for name, response in made.items()}
            paths['unknown'] = '/c/cit1.' + 'A' * 40 + '.' + 'B' * 43
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communicate_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started, 'the host did not start'
                    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
                    env = {**os.environ, 'HELPER_BASE': base, 'HELPER_LINKS': json.dumps(paths)}
                    process = subprocess.Popen([shutil.which('node'), 'node_modules/@playwright/test/cli.js', 'test',
                        '--config', 'credential-helper.playwright.config.ts'], cwd=LANE / 'ui', env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=300)
                    print(output.decode('utf-8', errors='replace'))
                    assert process.returncode == 0, output.decode('utf-8', errors='replace')
                    async with host.engine.connect() as connection:
                        saved = {r['ref']: dict(r) for r in (await connection.execute(select(sealed).where(
                            sealed.c.client_id == host.settings.client_id))).mappings().all()}
                    return saved, {name: response.json()['invite_id'] for name, response in made.items()}
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    server.should_exit = True
                    await server_task

    saved, ids = on_the_host(root, scenario())
    assert set(saved) == {'shop-key-light', 'shop-key-dark', 'shop-db'}, 'only the links the browser saved wrote a credential'
    for ref, name in (('shop-key-light', 'shop_light'), ('shop-key-dark', 'shop_dark'), ('shop-db', 'database')):
        assert saved[ref]['entered_by'] == 'helper:' + ids[name] and saved[ref]['owner_subject_id'] == 'u1', 'the client\'s credential, entered by the link'
        assert b'synthetic-helper-password-0556' not in saved[ref]['ciphertext']
