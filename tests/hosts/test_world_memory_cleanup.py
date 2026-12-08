"""A test world's memory (`cap_memory` rows under `world:<the world's session>`) is gone when the world is dropped, by every
path that drops a world: a finished run's close, a cancelled run's close, and a restarted host's recovery (`bind_host` ->
`recover`), all of which reach `TestWorldHost._drop_pending`. The live notes of the same person stay byte for byte.

Style of tests/hosts/test_quality_test_world.py::test_world_dropped_after_run (the real delivered host, durable state, the world's
own lifecycle). The world's notes are planted through the table's one writer (`PgMemoryStore.memory_commit`), as a case's
`memory_write` stores them; tests/hosts/test_selftest_memory.py proves a case writes exactly there.

A person's erasure (`PgMemoryStore.forget_person`, every agent of the tenant when `agent` is None) also deletes their world rows;
the world's drop then erases nothing more and fails nothing ('forgotten'). Nothing is resurrected: a case that writes after the
erasure writes only into its own world namespace, which its drop erases.
"""
import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_quality_test_world import _accounted_terminal, owned_world_resources  # noqa: F401  (fixture)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for

from agentogami.capabilities.memory import tables as memory_tables
from agentogami.capabilities.memory.pg_store import PgMemoryStore, world_namespace
from agentogami.contracts import GuardViolation, Principal, PrincipalKind, SpecRef
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.api import create_app
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose.load import spec_hash
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres
SESSION = 'world-memory'


async def _rows(host, client_id):
    async with host.engine.connect() as conn:
        out = []
        for table in (memory_tables.files, memory_tables.receipts, memory_tables.session_indexes):
            out += sorted(json.dumps({'table': table.name, **dict(row)}, sort_keys=True, default=str)
                          for row in (await conn.execute(select(table).where(table.c.client_id == client_id))).mappings())
        return out


@pytest.mark.parametrize('finish', ['complete', 'cancel', 'restart', 'forgotten'])
def test_a_dropped_world_leaves_no_memory_row_and_the_live_notes_unchanged(api_db, tmp_path, monkeypatch, owned_world_resources,
                                                                         finish):
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.hosts.test_world import TestWorldHost
    root = credential_root(tmp_path)
    edit_yaml(root / 'agent.yaml', lambda raw: raw.update(tools={'modules': []}))

    def staff(raw):
        raw['identity']['tokens'][0]['client_staff'] = True
    edit_yaml(root / 'deploy/dev.yaml', staff)
    settings = settings_for(api_db, tmp_path, root)
    client_files = load_client(root, 'dev')
    ref = SpecRef(client_id=settings.client_id, name=client_files.spec.name,
        version=client_files.spec.version, spec_hash=spec_hash(client_files.spec))
    scope = QualityScope(client_id=settings.client_id, tenant_id='t1', workspace_id=uuid4().hex, subject_id='u1')
    person = Principal(client_id=settings.client_id, tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    model = CensusTransport('anthropic', [Text('Finished the case')])

    async def check():
        return None

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async def authorize(conn, selected):
                current = await world.authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
                if selected != scope or current is None or not current.client_staff:
                    raise GuardViolation('test world owner authority unavailable')
            store = QualityHostStore(host.engine, authorize=authorize)
            world = TestWorldHost(store, scope=scope, target_ref=ref)
            memory = PgMemoryStore(host.units)
            # the live notes of the same person: the served agent's ('') and a try-out's (its workspace)
            for agent in ('', scope.workspace_id):
                await memory.memory_commit(person, 'user', 'MEMORY.md', '- live note\n', expected_version=None,
                                           key='live-' + agent, run_id='run_live', check=check, agent=agent)
            live = await _rows(host, scope.client_id)
            async with open_kernel(host, client_files, http_client=http, _test_world=world) as kernel:
                authority = await authenticator_for(kernel)
                app = create_app(kernel, authority)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    response = await api.post(f'/api/sessions/{SESSION}/runs', headers=ALICE,
                        json={'input': 'Run the synthetic case', 'request_key': 'world-memory'})
                    assert response.status_code == 202, response.text
                    [lease] = await kernel.runtime._claim_for_worker('world-memory', 1)
                    record = await world.prepare_demo(lease)
                    # what the case's memory_write stores in its world (and a sibling world's session, which stays)
                    await memory.memory_commit(person, 'user', 'MEMORY.md', '- world note\n', expected_version=None,
                                               key='world-1', run_id=lease.run_id, check=check, agent=world_namespace(SESSION))
                    await memory.memory_commit(person, 'user', 'MEMORY.md', '- sibling note\n', expected_version=None,
                                               key='world-2', run_id='run_sibling', check=check,
                                               agent=world_namespace('another-session'))
                    sibling = [row for row in await _rows(host, scope.client_id) if 'another-session' in row]
                    assert len(sibling) == 2   # its file and its receipt
                    if finish == 'forgotten':
                        counts = await memory.forget_person(scope.client_id, scope.tenant_id, 'u1')
                        assert counts['files'] == 4, counts   # live, try-out, this world, the sibling world
                        live, sibling = [], []
                    if finish in {'complete', 'forgotten'}:
                        await kernel.runtime.execute(lease)
                        assert await world.close(record)
                    else:
                        reached = await _accounted_terminal(kernel, lease, monkeypatch)
                        worker = asyncio.create_task(kernel.runtime.execute(lease))
                        await asyncio.wait_for(reached.wait(), 3)
                        assert not await world.close(record), 'a running worker keeps its world'
                        assert any(world_namespace(SESSION) in row for row in await _rows(host, scope.client_id)), 'and its notes'
                        actor = (await authority.current(scope.client_id, scope.tenant_id, 'u1')).principal
                        await kernel.runtime.cancel(lease.run_id, actor)
                        with pytest.raises(asyncio.CancelledError):
                            await worker
                        if finish == 'restart':
                            restarted = TestWorldHost(store, scope=scope, target_ref=ref)
                            await restarted.bind_host(host, client_files, authority=kernel.composer._authority,
                                fence=world.fence, clock=kernel.clock)
                        else:
                            assert await world.close(record)
                    assert await store.unfinished_worlds(scope) == ()
            left = await _rows(host, scope.client_id)
            assert not any(world_namespace(SESSION) in row for row in left), left
            assert sorted(live + sibling) == sorted(left)   # the live rows byte for byte; another world's rows are its own drop's
    on_the_host(root, scenario())
