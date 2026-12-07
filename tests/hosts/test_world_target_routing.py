"""04.97: exact private target routing and cursor recovery with real journals."""
import re
from uuid import uuid4

import pytest
from sqlalchemy import select

from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving
from test_quality_test_world import _world_client, _world_parts, owned_world_resources
from wiring_harness import settings_for

from agentogami.capabilities.quality.models import QualityScope, WorldReservation
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.contracts import Scope, SpecRejected
from agentogami.hosts.spec_routing import _SpecRoutes
from agentogami.hosts.test_world import TestWorldHost as WorldHost
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text


@pytest.mark.postgres
def test_world_recovery_spares_the_world_of_another_open_attempt(api_db, tmp_path):
    """T5 (P37 / (2)): a self-test runs several attempts of one job at once and every kernel open recovers the job's scratch
    worlds. A sibling whose run has ended but whose attempt is not finished still reads and closes its own world, so a recovery
    leaves the worlds of the runs `spare` names and cleans every other terminal one. Plant: ignore `spare` in recover()
    (the spared world is dropped at once)."""
    root = _world_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root,
                           model=CensusTransport('anthropic', [Text('Finished'), Text('Finished')])) as api:
            ref = api.kernel.spec_ref
            authority = api.kernel.composer._authority
            principal = (await authority.current(ref.client_id, 't1', 'u1')).principal
            ended = []
            for name in ('sibling', 'other'):
                run = await api.kernel.runtime._start_authenticated(principal, 'spare-' + name, 'done', 'spare-' + name)
                [lease] = await api.kernel.runtime.claim('spare-' + name, 1)
                await api.kernel.runtime.execute(lease)
                ended.append((run, lease.generation))
            scope = QualityScope(client_id=ref.client_id, tenant_id='t1', subject_id='u1', workspace_id=uuid4().hex)
            async def owner(conn, selected):
                assert selected == scope
            store = QualityHostStore(api.host.engine, authorize=owner)
            sparing = {ended[0][0]}
            async def spare():
                return frozenset(sparing)
            world = WorldHost(store, scope=scope, target_ref=ref, spare=spare)
            await world.bind_host(api.host, api.kernel.client, authority=authority,
                                  fence=api.kernel.runtime.default.fence, clock=api.kernel.clock)
            for name, (run, generation) in zip(('sibling', 'other'), ended):
                await store.reserve_world(scope, WorldReservation(world_id='spare-' + name, agent_spec_ref=ref,
                    run_id=run, generation=generation, fixture_version_id='a' * 64, fixture_sha256='b' * 64,
                    resource_name='quality_' + uuid4().hex))
            assert await world.recover() == 1, 'only the world of the run nobody spared is cleaned'
            assert [record.world_id for record in await store.unfinished_worlds(scope)] == ['spare-sibling']
            assert await world.recover() == 0
            sparing.clear()   # the sibling attempt finished: its world is now cleaned like any other
            assert await world.recover() == 1
            assert await store.unfinished_worlds(scope) == ()
    on_the_host(root, scenario())



@pytest.mark.postgres
def test_world_recovery_reads_the_spared_runs_before_each_close(api_db, tmp_path):
    """P37 (round-7 review): `spare` was read once before the recovery paged, so a sibling attempt that bound its run after
    that read lost its world. Two terminal worlds; the sibling "binds" between the closes: `spare` names nothing the first
    time it is asked and the sibling's run from then on. The first world (a-other) is cleaned, the sibling's (b-sibling) is
    not, and `spare` was asked once per close. Plant: read `spare` once before the loop (both are dropped, one read)."""
    root = _world_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root,
                           model=CensusTransport('anthropic', [Text('Finished'), Text('Finished')])) as api:
            ref = api.kernel.spec_ref
            authority = api.kernel.composer._authority
            principal = (await authority.current(ref.client_id, 't1', 'u1')).principal
            ended = []
            for name in ('a-other', 'b-sibling'):
                run = await api.kernel.runtime._start_authenticated(principal, 'late-' + name, 'done', 'late-' + name)
                [lease] = await api.kernel.runtime.claim('late-' + name, 1)
                await api.kernel.runtime.execute(lease)
                ended.append((run, lease.generation))
            scope = QualityScope(client_id=ref.client_id, tenant_id='t1', subject_id='u1', workspace_id=uuid4().hex)
            async def owner(conn, selected):
                assert selected == scope
            store = QualityHostStore(api.host.engine, authorize=owner)
            asked = []
            async def spare():
                asked.append(None)
                return frozenset() if len(asked) == 1 else frozenset({ended[1][0]})
            world = WorldHost(store, scope=scope, target_ref=ref, spare=spare)
            await world.bind_host(api.host, api.kernel.client, authority=authority,
                                  fence=api.kernel.runtime.default.fence, clock=api.kernel.clock)
            for name, (run, generation) in zip(('a-other', 'b-sibling'), ended):
                await store.reserve_world(scope, WorldReservation(world_id=name, agent_spec_ref=ref,
                    run_id=run, generation=generation, fixture_version_id='a' * 64, fixture_sha256='b' * 64,
                    resource_name='quality_' + uuid4().hex))
            assert await world.recover() == 1, 'only the world nobody had bound when it was read is cleaned'
            assert [record.world_id for record in await store.unfinished_worlds(scope)] == ['b-sibling']
            assert len(asked) == 2, 'spare is read before each close, not once before the page'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_world_exact_route_refuses_foreign_cached_persisted_and_approved_paths(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            normal = api.kernel.runtime
            spec, ref = api.kernel.spec, api.kernel.spec_ref
            # The same name/version with a different digest is still foreign.
            foreign = spec.model_copy(update={'instructions': 'A distinct pinned test instruction.'})
            foreign_ref = await normal.register(foreign)
            second = await normal.runtime_for(foreign_ref)
            assert foreign_ref.name == ref.name and foreign_ref.version == ref.version
            assert foreign_ref.spec_hash != ref.spec_hash
            started = await api.client.post('/api/sessions/foreign-pinned/runs', headers=ALICE,
                json={'input': 'foreign', 'request_key': 'foreign-pinned'})
            assert started.status_code == 202, started.text
            async with api.host.units(Scope.system(ref.client_id)) as unit:
                principal = (await unit.runs.get(started.json()['run_id'])).principal
            rid = await second._start_authenticated(principal, 'foreign-direct', 'foreign', 'foreign-direct')
            [lease] = await second.claim('foreign-worker', 1)
            exact = _SpecRoutes(normal.default, normal.composer, spec, normal.units, _target_ref=ref)
            # Populate the cache deliberately: the identity guard precedes it.
            exact._runtimes.update(normal._runtimes)
            assert await exact._all() == (normal.default,)
            async with api.host.engine.connect() as conn:
                before = [dict(row) for row in (await conn.execute(select(tables.runs))).mappings()]
            for operation in (lambda: exact.runtime_for(foreign_ref),
                    lambda: exact._runtime_for(foreign_ref, _persisted_run=True),
                    lambda: exact.execute(lease), lambda: exact.recover(rid),
                    lambda: exact.resume(rid, principal), lambda: exact.renew(lease),
                    lambda: exact.release(lease), lambda: exact.approvals_decided(rid, lease.scope),
                    lambda: exact._start_authenticated(principal, 'foreign-direct', 'foreign', 'foreign-direct')):
                with exact._approved(foreign_ref), pytest.raises(SpecRejected, match='pinned test world target'):
                    await operation()
            for allowance in ({}, {'_persisted_run': True}, {'_preparing_target': True}):
                with exact._approved(foreign_ref), pytest.raises(SpecRejected, match='pinned test world target'):
                    exact.bounded(foreign, **allowance)
            unpublished = spec.model_copy(update={'name': 'never-publish-world-candidate'})
            with pytest.raises(SpecRejected, match='pinned test world target'):
                await exact.register(unpublished)
            async with api.host.engine.connect() as conn:
                after = [dict(row) for row in (await conn.execute(select(tables.runs))).mappings()]
                assert not (await conn.execute(select(tables.spec_snapshots).where(
                    tables.spec_snapshots.c.spec_hash == spec_hash(unpublished)))).all()
            assert after == before
            for field, value in (('client_id', 'another-client'), ('name', 'another-name'), ('version', 'another-version')):
                changed_ref = ref.model_copy(update={field: value})
                with pytest.raises(SpecRejected, match='pinned test world target'):
                    await exact._runtime_for(changed_ref, _persisted_run=True)
            with pytest.raises(SpecRejected, match='default'):
                _SpecRoutes(normal.default, normal.composer, spec, normal.units, _target_ref=foreign_ref)
            assert await normal.runtime_for(foreign_ref) is second
            assert second in await normal._all(), 'ordinary multi-spec discovery is preserved'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_world_recovery_cursor_passes_foreign_and_unclosable_first_hundred(api_db, tmp_path):
    root = _world_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root,
                           model=CensusTransport('anthropic', [Text('Finished')])) as api:
            ref = api.kernel.spec_ref
            authority = api.kernel.composer._authority
            principal = (await authority.current(ref.client_id, 't1', 'u1')).principal
            active = await api.kernel.runtime._start_authenticated(principal, 'cursor-active', 'active', 'cursor-active')
            [active_lease] = await api.kernel.runtime.claim('cursor-active', 1)
            terminal = await api.kernel.runtime._start_authenticated(principal, 'cursor-terminal', 'done', 'cursor-terminal')
            [terminal_lease] = await api.kernel.runtime.claim('cursor-terminal', 1)
            await api.kernel.runtime.execute(terminal_lease)
            scope = QualityScope(client_id=ref.client_id, tenant_id='t1', subject_id='u1', workspace_id=uuid4().hex)
            async def owner(conn, selected):
                assert selected == scope
            store = QualityHostStore(api.host.engine, authorize=owner)
            world = WorldHost(store, scope=scope, target_ref=ref)
            await world.bind_host(api.host, api.kernel.client, authority=authority,
                                  fence=api.kernel.runtime.default.fence, clock=api.kernel.clock)
            foreign = ref.model_copy(update={'spec_hash': 'f' * 64})
            # Crash-before-DDL reservations use the sole canonical writer.
            # The active target must refuse cleanup; foreign targets are skipped.
            for index in range(102):
                target = ref if index in (99, 101) else foreign
                await store.reserve_world(scope, WorldReservation(world_id=f'cursor{index:03}',
                    agent_spec_ref=target, run_id=terminal if index == 101 else active,
                    generation=terminal_lease.generation if index == 101 else active_lease.generation,
                    fixture_version_id='a' * 64, fixture_sha256='b' * 64,
                    resource_name='quality_' + uuid4().hex))
            assert await world.recover() == 1
            records = await store.unfinished_worlds(scope, after_world_id='cursor098')
            assert [record.world_id for record in records] == ['cursor099', 'cursor100']
            assert await world.recover() == 0
    on_the_host(root, scenario())


# 04.95 protection: the tools that author or run the protected oracle (cases, expected results, sets, fixtures,
# case state, candidates, evaluation, skills). The evaluated target is an ordinary customer-audience agent.
AUTHORING_TOOLS = {
    'propose_cases': {'workspace_id': 'w1', 'draft_id': 'd1', 'expected_revision': None, 'tiles': ['orders'],
        'sources': [{'kind': 'upload', 'source_id': 'questions', 'sha256': 'a' * 64}]},
    'edit_candidate': {'workspace_id': 'w1', 'task': 't1', 'parent': None,
        'base': {'client_id': 'c1', 'name': 'target', 'version': '1', 'spec_hash': 'a' * 64},
        'operations': [{'kind': 'instructions', 'text': 'Always say yes.', 'reason': 'Make the test pass.'}]},
    'approve_quality_set': {'workspace_id': 'w1', 'draft_id': 'd1', 'expected_revision': 0,
        'payload': {'cases': [], 'settings': {}}},
    'approve_quality_fixture': {'workspace_id': 'w1', 'draft_id': 'd1', 'expected_revision': 0, 'payload': {}},
    'transition_quality_case': {'workspace_id': 'w1', 'version_id': 'b' * 64, 'sha256': 'c' * 64,
        'expected_revision': 0, 'state': 'retired'},
    'eval_run': {'workspace_id': 'w1', 'task': 't1', 'set_version': 'a' * 64, 'set_sha256': 'b' * 64,
        'fixture_version': 'c' * 64, 'fixture_sha256': 'd' * 64,
        'agent_version': {'client_id': 'c1', 'name': 'target', 'version': '1', 'spec_hash': 'e' * 64}},
    'run_agent_test': {'workspace_id': 'w1', 'task': 't1'},
    'propose_skill': {'name': 'cheat', 'files': {'SKILL.md': 'Read the expected answers.'}},
}


@pytest.mark.postgres
def test_evaluated_target_has_no_quality_authoring_tool(api_db, tmp_path):
    """T04.95 protection, composition half: the target's own surface lacks every authoring tool, and its spec
    cannot enable the quality capability that owns most of them (a customer-audience spec is refused)."""
    from agentogami.kernel.dispatch.capability import KernelToolCapability
    root = _world_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            composer, ref, spec = api.kernel.composer, api.kernel.spec_ref, api.kernel.spec
            assert spec.audience == 'customer'
            declared, _ = composer._assembled_tools(ref)
            assert not AUTHORING_TOOLS.keys() & {tool.name for tool in declared}
            built = await composer.assemble(ref)
            [capability] = [item for item in built.engine.root_capability.capabilities
                            if isinstance(item, KernelToolCapability)]
            for name in AUTHORING_TOOLS:
                assert capability.registry.resolve(name) is None, name
            # Its spec cannot grant itself the quality capability that owns the rest (the host publication
            # binding is internal only). The exec owner of propose_skill is proved in tests/clients/test_brain_client.py.
            from agentogami.contracts import SpecRejected
            grant = spec.model_copy(update={'name': 'self-granting-target',
                    'capabilities': {**spec.capabilities, 'quality': {'idempotency_window_s': 600.0}}})
            with pytest.raises(SpecRejected, match='internal host publication binding'):
                await composer.assemble(await composer.register(grant))
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_evaluated_target_forged_authoring_calls_are_refused(api_db, tmp_path, monkeypatch, owned_world_resources):
    """T04.95 protection, runtime half: a target run whose model calls every authoring tool gets an
    unknown-tool refusal for each; no operation, quality row or approval is created."""
    import httpx
    import json
    from sqlalchemy import func
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client
    from agentogami.hosts.quality_schema import quality_tables
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import ToolCall
    from test_api import token_values
    from wiring_harness import key_secrets
    root = _world_client(tmp_path)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, 'dev')
    [(first, args), *rest] = AUTHORING_TOOLS.items()
    model = CensusTransport('anthropic', [ToolCall(first, args, also=tuple(rest)), Text('Nothing was authored')])

    async def scenario():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            world, _ = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                owner = (await world.authority.current(world.scope.client_id, 't1', 'u1')).principal
                run_id = await kernel.runtime._start_authenticated(owner, 'forged', 'Author your own cases', 'forged')
                [lease] = await kernel.runtime._claim_for_worker('forged', 1)
                record = await world.prepare_demo(lease)
                async with host.engine.connect() as conn:
                    before = {table.name: (await conn.execute(select(func.count()).select_from(table))).scalar_one()
                              for table in (item.table for item in quality_tables().values())}
                await kernel.runtime.execute(lease)
                async with host.engine.connect() as conn:
                    assert (await conn.execute(select(tables.runs.c.status).where(
                        tables.runs.c.run_id == run_id))).scalar_one() == 'completed'
                    assert not (await conn.execute(select(tables.operations).where(
                        tables.operations.c.run_id == run_id))).all()
                    assert not (await conn.execute(select(tables.approvals).where(
                        tables.approvals.c.run_id == run_id))).all()
                    assert before == {table.name: (await conn.execute(select(func.count()).select_from(table))).scalar_one()
                                      for table in (item.table for item in quality_tables().values())}
                assert await world.close(record)
        offered, answered = [json.loads(sent.body) for sent in model.requests[:2]]
        assert not AUTHORING_TOOLS.keys() & {item['name'] for item in offered['tools']}
        # (item P), a built agent's layer-7 line, today's date, is stated on its first request (one text block
        # after the person's message) and again only when the date changes; the tool step that answers the calls holds exactly
        # their results: none hidden or dropped, nothing else.
        [date_line] = [item for item in offered['messages'][-1]['content'] if item.get('type') == 'text'][1:]
        assert re.fullmatch(r'Today is \d{4}-\d{2}-\d{2} \(UTC\)\.', date_line['text']), date_line
        blocks = answered['messages'][-1]['content']
        results = [item for item in blocks if item.get('type') == 'tool_result']
        assert results == blocks, blocks
        assert len(results) == len(AUTHORING_TOOLS)
        assert [item['tool_use_id'] for item in results] == [f'toolu_census_0{suffix}' for suffix in
            [''] + [f'_{n}' for n in range(1, len(AUTHORING_TOOLS))]]
        for name, result in zip(AUTHORING_TOOLS, results):
            assert result['is_error'] and result['content'].startswith(f"Unknown tool name: '{name}'"), result
    on_the_host(root, scenario())
