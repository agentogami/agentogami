"""05.10 governed product restore: native host, durable receipts, real PG locks.

Hermes staged replacement atomic ownership precautions: registration
is inert; lost acknowledgements consult the binding receipt; ownership and
authority are rechecked after awaits; admission and final binding serialize.
"""
import asyncio
import hashlib
import json
import threading

import pytest
from test_api import (ALICE, BOB, CAROL, TABLE, api_client, api_db, no_network,
                      on_the_host, serving, token_entry, with_tokens)
from wiring_harness import settings_for
from test_credential_introspection import sql_database

from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity, Scope
from brain.build import build_agent
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.product import ProductServices
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.testing.build_trials import try_draft_parts
from agentogami.kernel.dispatch.tool_context import ClientToolContext


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


def restore_client(path, *, act=False, approval=False):
    root = api_client(path)
    with_tokens(root, token_entry('alice', 't1', 'u1', 'text.read', 'workspace.build',
        roles=['reviewer'] if approval else []), *TABLE[1:])
    if act:
        import yaml
        path = root / 'agent.yaml'
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
        raw['profile'] = 'act'
        if approval:
            raw.setdefault('policy', {})['roles'] = {'reviewer': ['text.read', 'workspace.build']}
            raw['policy']['approvals'] = {'text.word_count': {'reviewers': {'role': 'reviewer', 'not_requester': False}}}
        path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    return root


async def versions(api, root, *, act=False, tool=False, kept=None):
    response = await api.client.post('/api/sessions/restore-owner/runs', headers=ALICE,
        json={'input': 'owner', 'request_key': 'restore-owner'})
    assert response.status_code == 202, response.text
    async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
        run = await uow.runs.get(response.json()['run_id'])
    await api.kernel.runtime.cancel(run.run_id, run.principal)
    products = ProductServices(root / 'workspaces')
    wid = products.create(run.principal)
    store = products.owned(run.principal, wid)
    if act:
        from agentogami.hosts.product import principal_binding
        store.set_build_profile(wid, expected_revision=0, profile='act', principal=principal_binding(run.principal))
    if tool:
        store.write_tool_registry(wid, {'text.word_count': {'version': 1, 'revoked': False}})
    if kept is not None:
        from agentogami.hosts.kept_queries import stage_kept_query
        stage_kept_query(products, run.principal, wid, root, *kept, version=1)
    destination = _KernelBuildDestination(products, api.kernel._spec_routes,
        run.principal, wid, client=api.kernel.client)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
        run_id=run.run_id, root_run_id=run.run_id, parent_run_id=None,
        segment_id='restore-fixture', generation=run.generation, policy_revision=run.policy_revision)

    async def build(prompt, key):
        proposal = {'v': 1, 'toggles': {}, 'system_prompt': prompt}
        if tool:
            proposal['registered_tools'] = [{'name': 'text.word_count', 'version': 1}]
        if kept is not None:
            proposal['registered_tools'] = [{'name': kept[1].name, 'version': 1}]
        content = json.dumps(proposal)
        if tool:
            from agentogami.buildspec_compile import CompileMeta
            main = api.kernel.client.spec.models['main']
            destination._compile_meta = CompileMeta(name=wid, version=hashlib.sha256(content.encode()).hexdigest(),
                model=main.model, max_output_tokens=main.max_output_tokens,
                tool_modules={('text.word_count', 1): 'tools'})
        store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
        await try_draft_parts(destination)   # A kept query is tried before it is built
        prepared = await prepare_write(identity, build_agent.spec, tool_call_id=key,
            args={'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(content.encode()).hexdigest()},
            context=ClientToolContext(destination))
        result = await destination.execute_async(AuthorizedAction(prepared=prepared,
            approval_id=key, reservation_id=None, generation=run.generation, idempotency_key=key))
        assert result.kind is OutcomeKind.SUCCESS, result
        return result.receipt

    first = await build('FIRST RESTORE VERSION', 'fixture-version-one')
    second = await build('SECOND RESTORE VERSION', 'fixture-version-two')
    return products, store, wid, run.principal, first, second, build


@pytest.mark.postgres
def test_t0510_restore_assist_keeps_proposal_confirmation_and_scoped_receipt(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('r')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, actor, first, second, _ = await versions(api, root)
            proposed = store.read_file(wid, 'design/proposed-spec.json')
            confirmation = store.confirmed_ref(wid, 'spec')
            response = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'restore-one'})
            assert response.status_code == 200, response.text
            result = response.json()
            status = store.status(wid)
            assert status['spec_current'] == result['current'] == result['rolled_back_to'] == 1
            assert result['superseded_agent_id'] == second['agent_id']
            assert result['agent_id'] not in {first['agent_id'], second['agent_id']}
            assert status['dirty']['eval'] is True
            assert store.read_file(wid, 'design/proposed-spec.json') == proposed
            assert store.confirmed_ref(wid, 'spec') == confirmation
            assert result['restored'] == ['spec'] and 'outside_effects' in result['not_restored']
            assert result['profile'] == 'assist'
            from agentogami.contracts import SpecRef
            spec = await api.kernel.composer._snapshot(SpecRef.model_validate(status['spec_ref']))
            assert spec.profile.value == 'assist'
            replay = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'restore-one'})
            assert replay.status_code == 200 and replay.json() == result
            mismatch = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 2, 'request_id': 'restore-one'})
            assert mismatch.status_code == 409
            for foreign in (BOB, CAROL):
                refused = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=foreign,
                    json={'to': 1, 'request_id': 'restore-one'})
                assert refused.status_code == 404

    on_the_host(root, scenario())


def test_t0510_restore_metadata_retains_full_mcp_approval_and_resource_pins():
    from agentogami.buildspec_compile import CompileMeta
    from agentogami.contracts import McpAllowEntry
    from agentogami.hosts.buildspec_candidate import _metadata_manifest
    from agentogami.hosts.rollback_service import _metadata
    entry = McpAllowEntry.model_validate({'schema': 'sha256:' + 'a' * 64,
        'scopes': ['text.read'], 'effect': 'read', 'approval': 'never', 'expose': False,
        'timeout_s': 3.0, 'max_result_tokens': 150})
    meta = CompileMeta(name='sample', version='v1', model='anthropic:claude-haiku-4-5',
        max_output_tokens=100, mcp_tools={'sample': {'read': entry}})
    assert _metadata_manifest(_metadata(_metadata_manifest(meta))) == _metadata_manifest(meta)


@pytest.mark.postgres
def test_t0510_restore_manifest_records_actual_current_compiler_metadata(api_db, tmp_path_factory):
    from dataclasses import replace
    from types import SimpleNamespace
    from agentogami.hosts.rollback_service import ProductRollback
    root = restore_client(tmp_path_factory.mktemp('r'))
    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            products, store, wid, actor, _, _, _ = await versions(api, root)
            # An unused deployment capability still belongs to the complete
            # compiler input snapshot; the historical design does not enable it.
            current = api.kernel.client.spec.model_copy(update={'capabilities': {'memory': {}}})
            kernel = SimpleNamespace(client=replace(api.kernel.client, spec=current),
                                     _spec_routes=api.kernel._spec_routes)
            capture = await asyncio.to_thread(ProductRollback(kernel, products, None)._capture,
                actor, wid, 1, 'actual-compiler-input')
            assert capture['manifest']['metadata']['capability_configs'] == {'memory': {}}
            assert capture['manifest']['spec']['capabilities'] == {}
            assert capture['original']['metadata']['capability_configs'] == {}
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('new_run', [False, True])
def test_t0510_restore_same_key_winner_between_lookup_and_capture_replays(api_db, tmp_path_factory, monkeypatch, new_run):
    from agentogami.hosts.rollback_service import ProductRollback
    from agentogami.hosts.auth import authenticator_for
    root = restore_client(tmp_path_factory.mktemp('r'))
    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            products, store, wid, actor, _, _, _ = await versions(api, root)
            service = ProductRollback(api.kernel, products, await authenticator_for(api.kernel))
            observed, release = asyncio.Event(), asyncio.Event()
            original = asyncio.to_thread
            async def paused(call, *args, **kwargs):
                result = await original(call, *args, **kwargs)
                if (asyncio.current_task().get_name() == 'stale-restore-reader'
                        and getattr(call, '__name__', '') in {'_lookup', '_initial'} and not observed.is_set()):
                    observed.set()
                    await release.wait()
                return result
            monkeypatch.setattr(asyncio, 'to_thread', paused)
            stale = asyncio.create_task(service.restore(actor, wid, 1, 'lookup-winner'), name='stale-restore-reader')
            await asyncio.wait_for(observed.wait(), 10)
            try:
                winner = await service.restore(actor, wid, 1, 'lookup-winner')
                if new_run:
                    started = await api.client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                        json={'input': 'run after committed restore', 'request_key': 'winner-new-run'})
                    assert started.status_code == 202, started.text
            finally:
                release.set()
            assert await stale == winner
            assert store.status(wid)['client_agent_id'] == winner['agent_id']
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('damage', ['none', 'revoked', 'changed', 'credential'])
def test_t0510_restore_uses_original_module_metadata_and_current_tool_credentials(api_db, tmp_path_factory, damage):
    from test_product_routes import vault_app
    root = restore_client(tmp_path_factory.mktemp('r'))
    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            async with vault_app(api, root, root.parent) as (client, vault):
                _, store, wid, actor, _, _, _ = await versions(api, root, tool=True)
                registry = store._tool_registry(wid)
                if damage == 'revoked':
                    registry['text.word_count']['revoked'] = True
                elif damage == 'changed':
                    registry['text.word_count']['version'] = 2
                elif damage == 'credential':
                    ref = vault.store_secret(wid, 'sample', 'local-test-only-value', kind='api_key')
                    registry['text.word_count']['secret_refs'] = [ref]
                    vault.revoke_secret(wid, 'sample')
                store.write_tool_registry(wid, registry)
                before = store.status(wid)
                result = await client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                    json={'to': 1, 'request_id': 'tool-restore'})
                assert result.status_code == (200 if damage == 'none' else 400), result.text
                if damage != 'none':
                    assert store.status(wid) == before
                    assert store.recall_result(wid, 'tool-restore') is None
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('approval', [False, True])
def test_t0510_restore_act_version_forces_assist_without_pruning_policy(api_db, tmp_path_factory, approval):
    """A version is redeployed under ASSIST and the policy is never pruned to make it fit. Where the deployment's policy
    asks approvals, ASSIST cannot compose at all (nor can a build there: it is prepared as ACT), so the version comes back under
    the profile it was built and approved under, with every approval rule in force (N1, lane-B rerun)."""
    root = restore_client(tmp_path_factory.mktemp('r'), act=True, approval=approval)
    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            _, store, wid, actor, _, _, _ = await versions(api, root, act=True, tool=approval)
            selected = store.build_profile(wid)
            result = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'act-to-assist'})
            assert result.status_code == 200, result.text
            from agentogami.contracts import SpecRef
            spec = await api.kernel.composer._snapshot(SpecRef.model_validate(result.json()['spec_ref']))
            assert spec.profile.value == ('act' if approval else 'assist') == result.json()['profile']
            assert spec.policy == api.kernel.client.spec.policy
            assert bool(spec.policy.approvals) is approval
            assert store.build_profile(wid) == selected
    on_the_host(root, scenario())


ACTIONS = ('write-under-assist', 'approval-under-assist')


@pytest.mark.postgres
@pytest.mark.parametrize('assist, own, act, words', [
    ((*ACTIONS, 'tool-not-approved'), (), True, "Today's rules for agents refuse this version"),
    (('tool-not-approved',), (), True, "Today's rules for agents refuse this version"),
    (ACTIONS, ('tools-import',), True, 'A tool of this version can no longer run here'),
    (ACTIONS, ACTIONS[:1], True, "Today's rules for agents refuse this version"),
    (ACTIONS, (), False, "Today's rules for agents refuse this version"),
    (('model-unresolved',), (), True, 'A model this version was built with is no longer set up here'),
], ids=['other-rule-beside', 'other-rule-alone', 'refused-under-its-own-profile-too', 'an-action-refused-under-its-own-profile',
        'recorded-as-assist', 'model-gone'])
def test_t0510_restore_the_policy_refuses_for_any_other_reason_is_refused_by_name(api_db, tmp_path_factory, monkeypatch, assist, own, act, words):
    """The fallback to the version's own profile is only for the rules a build itself is prepared as `act` for, only for a version
    that was not built as `assist`, and only when nothing refuses it there. Any other refusal of the restored design by today's
    composition rules refuses the restore, in plain words, under its named reason, and changes nothing."""
    root = restore_client(tmp_path_factory.mktemp('r'), act=act, approval=act)
    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            _, store, wid, actor, _, _, _ = await versions(api, root, act=act, tool=act)
            composer = api.kernel._spec_routes.composer
            real = composer.validate

            def refusing(spec):
                from agentogami.validation_reports import Refusal
                rules = assist if spec.profile.value == 'assist' else own
                return real(spec).model_copy(update={'refusals': tuple(Refusal(rule=rule, where='tools', message='no') for rule in rules)})
            monkeypatch.setattr(composer, 'validate', refusing)
            before = store.status(wid)
            refused = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'other-refusal'})
            assert refused.status_code == 400, refused.text
            assert refused.headers['x-refusal-reason'] == 'policy_rejects'
            assert refused.json()['detail'].startswith(words) and refused.json()['detail'].endswith('Ask the Brain to build it again.')
            assert store.status(wid) == before and store.recall_result(wid, 'other-refusal') is None
    on_the_host(root, scenario())


async def lock_wait_or_completion(api, actor, wid, task):
    """Observe the exact PG lock waiter, rather than rely on elapsed sleep."""
    from sqlalchemy import text
    from agentogami.kernel.state.advisory import advisory_key
    key = advisory_key('workspace-binding:' + json.dumps(
        [actor.client_id, actor.tenant_id, wid], separators=(',', ':'))) % (1 << 64)
    async def observe():
        async with api.host.engine.connect() as connection:
            while not task.done():
                waiting = await connection.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_locks '
                    "WHERE locktype='advisory' AND NOT granted AND classid=:high AND objid=:low)"),
                    {'high': key >> 32, 'low': key & 0xffffffff})
                if waiting:
                    return True
        return False
    return await asyncio.wait_for(observe(), 10)


@pytest.mark.postgres
@pytest.mark.parametrize('contender', ['admission', 'build'])
def test_t0510_restore_admission_and_build_serialize(api_db, tmp_path_factory, monkeypatch, contender):
    from agentogami.hosts.rollback_service import ProductRollback
    root = restore_client(tmp_path_factory.mktemp('r'))
    settings = settings_for(api_db, root.parent, root)

    async def scenario():
        async with serving(settings, root) as api, serving(settings, root) as other:
            _, store, wid, actor, first, second, build = await versions(api, root)
            entered, release = threading.Event(), threading.Event()
            commit = ProductRollback._commit
            def paused(*args):
                entered.set()
                assert release.wait(10), 'commit barrier must be released'
                return commit(*args)
            monkeypatch.setattr(ProductRollback, '_commit', paused)
            restored = asyncio.create_task(api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'serialize-restore'}))
            assert await asyncio.to_thread(entered.wait, 10)
            racing = asyncio.create_task(other.client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                json={'input': 'new restored run', 'request_key': 'serialize-run'})) if contender == 'admission' else (
                asyncio.create_task(build('CONCURRENT BUILD', 'serialize-build')))
            try:
                blocked = await lock_wait_or_completion(other, actor, wid, racing)
                assert blocked, 'the contender must wait on the exact cross-process binding lock'
            finally:
                release.set()
                result = await restored
                outcomes = await asyncio.gather(racing, return_exceptions=True)
            assert result.status_code == 200, result.text
            if contender == 'admission':
                started = outcomes[0]
                assert started.status_code == 202, started.text
                async with api.host.units(Scope.system(actor.client_id)) as uow:
                    run = await uow.runs.get(started.json()['run_id'])
                assert run.spec_hash == store.status(wid)['spec_ref']['spec_hash']
                assert run.spec_hash != second['spec_ref']['spec_hash']
            else:
                assert isinstance(outcomes[0], AssertionError)  # stale approved build cannot overwrite restore
                assert store.status(wid)['spec_current'] == 1

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('continuation', ['fresh', 'session'])
def test_t0510_restore_retirement_preserves_reads_and_exact_replay(api_db, tmp_path_factory, continuation):
    from test_api import Clock
    from test_workspace_run_attribution import stop_with_unreadable_history
    root = restore_client(tmp_path_factory.mktemp('r'))
    clock = Clock()

    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root, clock=clock) as api:
            _, store, wid, actor, _, second, _ = await versions(api, root)
            url = f'/api/workspaces/{wid}/agent/runs'
            body = {'input': 'old version', 'request_key': 'retired-source'}
            source = (await api.client.post(url, headers=ALICE, json=body)).json()['run_id']
            await stop_with_unreadable_history(api, api.client, source, clock)
            fresh_url = f'/api/runs/{source}/continue-fresh'
            fresh_body = {'input': 'fresh old version', 'request_key': 'retired-fresh'}
            fresh_response = await api.client.post(fresh_url, headers=ALICE, json=fresh_body)
            assert fresh_response.status_code == 202, fresh_response.text
            fresh = fresh_response.json()['run_id']
            await api.kernel.runtime.cancel(fresh, actor)
            async with api.host.units(Scope.system(actor.client_id)) as uow:
                session = (await uow.runs.get(fresh)).session_id
            result = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'retire-predecessor'})
            assert result.status_code == 200, result.text
            assert (await api.client.get(f'{url}/{source}', headers=ALICE)).status_code == 200
            assert (await api.client.post(url, headers=ALICE, json=body)).json()['run_id'] == source
            assert (await api.client.post(fresh_url, headers=ALICE, json=fresh_body)).json()['run_id'] == fresh
            attempt = await api.client.post(fresh_url if continuation == 'fresh' else f'/api/sessions/{session}/runs',
                headers=ALICE, json={'input': 'NEW retired admission', 'request_key': 'retired-new'})
            assert attempt.status_code == 409, attempt.text
            for wrong in (BOB, CAROL):
                assert (await api.client.get(f'{url}/{source}', headers=wrong)).status_code == 404

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_restore_waits_for_admission_then_refuses_its_unfinished_run(api_db, tmp_path_factory, monkeypatch):
    root = restore_client(tmp_path_factory.mktemp('r'))
    settings = settings_for(api_db, root.parent, root)

    async def scenario():
        async with serving(settings, root) as api, serving(settings, root) as other:
            _, store, wid, actor, _, _, _ = await versions(api, root)
            before = store.status(wid)
            entered, release = asyncio.Event(), asyncio.Event()
            start = api.kernel._spec_routes._start_bound
            async def paused(*args, **kwargs):
                result = await start(*args, **kwargs)
                entered.set()
                await release.wait()
                return result
            monkeypatch.setattr(api.kernel._spec_routes, '_start_bound', paused)
            admission = asyncio.create_task(api.client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                json={'input': 'admission wins', 'request_key': 'busy-before-restore'}))
            await asyncio.wait_for(entered.wait(), 10)
            restore = asyncio.create_task(other.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'busy-restore'}))
            try:
                assert await lock_wait_or_completion(other, actor, wid, restore)
            finally:
                release.set()
                started, refused = await asyncio.gather(admission, restore)
            assert started.status_code == 202, started.text
            assert refused.status_code == 409, refused.text
            assert store.status(wid) == before
            assert store.recall_result(wid, 'busy-restore') is None
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_restore_cancelled_lock_wait_has_no_intent_and_releases_transaction(api_db, tmp_path_factory):
    from agentogami.hosts.workspace_binding import binding_guard
    root = restore_client(tmp_path_factory.mktemp('r'))
    settings = settings_for(api_db, root.parent, root)

    async def scenario():
        async with serving(settings, root) as api, serving(settings, root) as other:
            _, store, wid, actor, _, _, _ = await versions(api, root)
            body = {'to': 1, 'request_id': 'cancel-wait'}
            before = store.status(wid)
            async with binding_guard(api.host.units, actor, wid):
                waiting = asyncio.create_task(other.client.post(f'/api/workspaces/{wid}/spec/rollback',
                    headers=ALICE, json=body))
                assert await lock_wait_or_completion(api, actor, wid, waiting)
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                assert store.status(wid) == before
                assert store.recall_result(wid, body['request_id']) is None
            completed = await asyncio.wait_for(other.client.post(f'/api/workspaces/{wid}/spec/rollback',
                headers=ALICE, json=body), 10)
            assert completed.status_code == 200, completed.text
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('fault', ['registered', 'before-bind', 'after-bind', 'result'])
def test_t0510_restore_restart_repairs_original_receipt(api_db, tmp_path_factory, monkeypatch, fault):
    root = restore_client(tmp_path_factory.mktemp('r'))
    settings = settings_for(api_db, root.parent, root)

    async def scenario():
        async with serving(settings, root) as api:
            _, store, wid, actor, _, second, _ = await versions(api, root)
            original_register = api.kernel._spec_routes.register
            original_commit = type(store).commit_agent_binding
            original_result = type(store).remember_result
            armed = True

            async def register(spec, *args, **kwargs):
                nonlocal armed
                result = await original_register(spec, *args, **kwargs)
                if fault == 'registered' and armed:
                    armed = False
                    raise OSError('lost registration acknowledgement')
                return result

            def commit(self, *args, **kwargs):
                nonlocal armed
                if fault == 'before-bind' and armed:
                    armed = False
                    raise OSError('lost process before binding')
                result = original_commit(self, *args, **kwargs)
                if fault == 'after-bind' and armed:
                    armed = False
                    raise OSError('lost binding acknowledgement')
                return result

            def remember(self, ws, key, result):
                nonlocal armed
                if fault == 'result' and armed and result.get('rolled_back_to') and not result.get('_pending'):
                    armed = False
                    raise OSError('lost result projection')
                return original_result(self, ws, key, result)

            monkeypatch.setattr(api.kernel._spec_routes, 'register', register)
            monkeypatch.setattr(type(store), 'commit_agent_binding', commit)
            monkeypatch.setattr(type(store), 'remember_result', remember)
            response = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'recover-restore'})
            assert response.status_code == 503, response.text
            committed = store.status(wid)
            if fault in {'registered', 'before-bind'}:
                assert committed['client_agent_id'] == second['agent_id']
            else:
                assert committed['spec_current'] == 1
        async with serving(settings, root) as api:
            response = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'recover-restore'})
            assert response.status_code == 200, response.text
            if fault not in {'registered', 'before-bind'}:
                assert response.json()['agent_id'] == committed['client_agent_id']
            assert not store.recall_result(wid, 'recover-restore').get('_pending')

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_restore_same_key_both_hosts_return_original_receipt(api_db, tmp_path_factory, monkeypatch):
    root = restore_client(tmp_path_factory.mktemp('r'))
    settings = settings_for(api_db, root.parent, root)

    async def scenario():
        async with serving(settings, root) as api, serving(settings, root) as other:
            _, store, wid, actor, _, _, _ = await versions(api, root)
            reached = 0
            both = asyncio.Event()
            for routes in (api.kernel._spec_routes, other.kernel._spec_routes):
                original = routes.register
                async def register(spec, original=original):
                    nonlocal reached
                    ref = await original(spec)
                    reached += 1
                    if reached == 2:
                        both.set()
                    await asyncio.wait_for(both.wait(), 10)
                    return ref
                monkeypatch.setattr(routes, 'register', register)
            results = await asyncio.gather(*(host.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'same-key-restore'}) for host in (api, other)))
            assert [result.status_code for result in results] == [200, 200], [result.text for result in results]
            assert results[0].json() == results[1].json()
            assert len([key for key in store.status(wid)['build_keys'] if key.startswith('restore:')]) == 1

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_restore_repeated_identity_and_old_receipt_do_not_overwrite_newer(api_db, tmp_path_factory):
    root = restore_client(tmp_path_factory.mktemp('r'))

    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            _, store, wid, actor, _, _, _ = await versions(api, root)
            results = []
            for target, key in [(1, 'repeat-first'), (2, 'repeat-second'), (1, 'repeat-third')]:
                result = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                    json={'to': target, 'request_id': key})
                assert result.status_code == 200, result.text
                results.append(result.json())
            assert len({result['agent_id'] for result in results}) == 3
            assert len({result['spec_ref']['spec_hash'] for result in results}) == 3
            before = store.status(wid)
            old = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'repeat-first'})
            assert old.status_code == 200 and old.json() == results[0]
            assert store.status(wid) == before

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_restore_bare_pending_never_becomes_success(api_db, tmp_path_factory, monkeypatch):
    root = restore_client(tmp_path_factory.mktemp('r'))

    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            _, store, wid, actor, _, _, _ = await versions(api, root)
            before = store.status(wid)
            def lost(*args):
                raise OSError('lost enrichment after confirmation')
            monkeypatch.setattr(type(store), 'remember_result', lost)
            first = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'bare-pending'})
            assert first.status_code == 503, first.text
            second = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'bare-pending'})
            assert second.status_code == 409, second.text
            # Confirmation itself legitimately updates the workspace timestamp;
            # every binding, receipt and evaluation field must remain unchanged.
            assert {k: v for k, v in store.status(wid).items() if k != 'updated_at'} == {
                k: v for k, v in before.items() if k != 'updated_at'}
            assert store.recall_result(wid, 'bare-pending').get('_pending') is True

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0510_restore_cancel_does_not_release_guard_before_thread_commit(api_db, tmp_path_factory, monkeypatch):
    from agentogami.hosts.rollback_service import ProductRollback
    root = restore_client(tmp_path_factory.mktemp('r'))
    settings = settings_for(api_db, root.parent, root)

    async def checkpoint():
        event = asyncio.Event()
        asyncio.get_running_loop().call_soon(event.set)
        await event.wait()

    async def scenario():
        async with serving(settings, root) as api, serving(settings, root) as other:
            _, store, wid, actor, _, second, _ = await versions(api, root)
            entered, release = threading.Event(), threading.Event()
            commit = ProductRollback._commit
            def paused(*args):
                entered.set()
                assert release.wait(10)
                return commit(*args)
            monkeypatch.setattr(ProductRollback, '_commit', paused)
            restoring = asyncio.create_task(api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'cancel-restore'}))
            assert await asyncio.to_thread(entered.wait, 10)
            restoring.cancel()
            await checkpoint()
            restoring.cancel()
            racing = asyncio.create_task(other.client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                json={'input': 'after cancelled HTTP', 'request_key': 'cancel-racing-run'}))
            try:
                assert await lock_wait_or_completion(other, actor, wid, racing), 'cancellation released a live filesystem commit'
            finally:
                release.set()
                await asyncio.gather(restoring, return_exceptions=True)
                response = await racing
            assert response.status_code == 202, response.text
            async with api.host.units(Scope.system(actor.client_id)) as uow:
                run = await uow.runs.get(response.json()['run_id'])
            assert run.spec_hash == store.status(wid)['spec_ref']['spec_hash']
            assert run.spec_hash != second['spec_ref']['spec_hash']

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('fault, expected', [('current', 400), ('missing', 400), ('provenance', 400),
    ('card', 400), ('archive', 409), ('malformed', 422), ('colleague', 404), ('stranger', 404)])
def test_t0510_restore_refuses_before_confirmation(api_db, tmp_path_factory, monkeypatch, fault, expected):
    root = restore_client(tmp_path_factory.mktemp('r'))

    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            _, store, wid, actor, _, _, _ = await versions(api, root)
            before = store.status(wid)
            body = {'to': 1, 'request_id': 'refused-restore'}
            if fault == 'current':
                body['to'] = 2
            elif fault == 'missing':
                body['to'] = 999
            elif fault == 'malformed':
                body['to'] = True
            elif fault == 'provenance':
                original = type(store).spec_provenance
                monkeypatch.setattr(type(store), 'spec_provenance', lambda self, ws, n:
                    {**original(self, ws, n), 'proposal_hash': 'sha256:' + '0' * 64})
            elif fault == 'card':
                original = type(store).spec_version
                monkeypatch.setattr(type(store), 'spec_version', lambda self, ws, n:
                    {**original(self, ws, n), 'enabled_cards': ['changed-card']})
            elif fault == 'archive':
                monkeypatch.setattr(type(store), 'recover_agent_archives', lambda *args:
                    {'pending': 1, 'faults': [], 'finalized': [], 'aborted': 0})
            response = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', json=body,
                headers={'colleague': BOB, 'stranger': CAROL}.get(fault, ALICE))
            assert response.status_code == expected, response.text
            assert store.status(wid) == before
            assert store.recall_result(wid, 'refused-restore') is None

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('fault', ['owner', 'authority', 'binding'])
def test_t0510_restore_rechecks_after_registration(api_db, tmp_path_factory, monkeypatch, fault):
    root = restore_client(tmp_path_factory.mktemp('r'))

    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            _, store, wid, actor, _, second, _ = await versions(api, root)
            original = api.kernel._spec_routes.register
            reached = False
            async def register(spec, *args, **kwargs):
                nonlocal reached
                result = await original(spec, *args, **kwargs)
                reached = True
                if fault == 'authority':
                    from agentogami.hosts.auth import Authenticator
                    async def revoked(*args):
                        return None
                    monkeypatch.setattr(Authenticator, 'current', revoked)
                else:
                    with store.writer(wid):
                        status = store.status(wid)
                        if fault == 'owner':
                            status['principal']['subject_id'] = 'new-owner'
                        else:
                            status['client_agent_id'] = 'newer-binding'
                        store._write_status(wid, status)
                return result
            monkeypatch.setattr(api.kernel._spec_routes, 'register', register)
            response = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'stale-restore'})
            assert reached, 'the real registration boundary must be crossed'
            assert response.status_code in {403, 404, 409}, response.text
            assert store.status(wid)['spec_current'] == 2
            assert store.status(wid)['client_agent_id'] in {second['agent_id'], 'newer-binding'}

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('phase', ['preparation', 'commit'])
def test_f0510_restore_revoked_at_quiescence_barrier_never_mutates(api_db, tmp_path_factory, monkeypatch, phase):
    from agentogami.hosts import rollback_service
    from agentogami.hosts.auth import Authenticator
    root = restore_client(tmp_path_factory.mktemp('r'))

    async def scenario():
        async with serving(settings_for(api_db, root.parent, root), root) as api:
            _, store, wid, _, _, second, _ = await versions(api, root)
            reached, release = asyncio.Event(), asyncio.Event()
            original = rollback_service.require_quiescent
            calls = 0

            async def barrier(*args):
                nonlocal calls
                await original(*args)
                calls += 1
                if calls == (1 if phase == 'preparation' else 2):
                    reached.set()
                    await release.wait()

            monkeypatch.setattr(rollback_service, 'require_quiescent', barrier)
            pending = asyncio.create_task(api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'revoke-at-quiescence'}))
            await asyncio.wait_for(reached.wait(), 10)
            async def revoked(*args):
                return None
            monkeypatch.setattr(Authenticator, 'current', revoked)
            release.set()
            response = await pending
            assert response.status_code == 403, response.text
            assert store.status(wid)['spec_current'] == 2
            assert store.status(wid)['client_agent_id'] == second['agent_id']
            prior = store.recall_result(wid, 'revoke-at-quiescence')
            if phase == 'preparation':
                assert prior is None
            else:
                assert prior['_pending'] is True
            assert not any(key.startswith('restore:') for key in store.status(wid)['build_keys'])

    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('damage', ['none', 'rotation', 'unverified', 'authority', 'after-register', 'custody-race'])
def test_f0510_restore_native_kept_query_retains_current_custody_and_read(api_db, sql_database, tmp_path_factory, monkeypatch, damage):
    from dataclasses import asdict
    from test_api import Api
    from test_sealed_credentials import credential_api, credential_root
    from agentogami.adapters.sql import NamedQuery, PostgresDriver, SqlBinding
    from agentogami.contracts import EffectClass, SecretRef
    from agentogami.hosts.auth import Authenticator
    from agentogami.testing.census.models import Text, ToolCall
    from psycopg import sql as pgsql
    root = credential_root(tmp_path_factory.mktemp('kr'))
    from wiring_harness import edit_yaml
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].extend(['workspace.build', 'tools.read'])
        for token in raw['identity']['tokens'] if token['user'] == 'u1'])
    # Only the driver transport is redirected to the disposable read-only DB.
    import agentogami.adapters.sql as sql_adapter
    from agentogami.hosts import kept_query_reads
    class LocalDriver(PostgresDriver):
        def __init__(self):
            super().__init__(dev=True)
    monkeypatch.setattr(sql_adapter, 'PostgresDriver', LocalDriver)
    monkeypatch.setattr(kept_query_reads, 'PostgresDriver', LocalDriver)
    sql_database.admin.execute(pgsql.SQL("UPDATE {}.orders SET tenant_id='t1' WHERE tenant_id='tenant-a'").format(
        pgsql.Identifier(sql_database.binding.destination.schema)))

    async def scenario():
        async with credential_api(api_db, root.parent, root) as (client, app, host, model):
            service = app.state.credentials
            kernel = service._kernel
            actor = (await service._authority.current(host.settings.client_id, 't1', 'u1')).principal
            payload = {'value': sql_database.credential.reveal(), 'kind': 'postgresql',
                'expected_revision': None, 'destination': asdict(sql_database.binding.destination)}
            assert (await client.put('/api/credentials/orders', headers=ALICE, json=payload)).status_code == 204
            verified = await client.post('/api/credentials/orders/test', headers=ALICE)
            assert verified.status_code == 200 and verified.json()['ok'], verified.text
            cards = (await client.get('/api/credentials', headers=ALICE)).json()['credentials']
            assert cards[0]['verified_read_only_at'] is not None
            binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret='orders'),
                '0', sql_database.binding.destination)
            query = NamedQuery('orders', f'SELECT tenant_id,total FROM {binding.destination.schema}.orders WHERE label=%(label)s',
                {'label': str}, True, 'tenant_id', 1, 5000)
            _, store, wid, _, _, second, _ = await versions(Api(client, kernel, host), root, kept=(binding, query))
            assert store._tool_registry(wid) == {}, 'native staging must not manufacture legacy approval rows'
            async def rotate():
                response = await client.put('/api/credentials/orders', headers=ALICE,
                    json={**payload, 'expected_revision': 0})
                assert response.status_code == 204, response.text
            if damage == 'rotation':
                await rotate()
            elif damage == 'unverified':
                sql_database.grant('UPDATE')
                refused = await client.post('/api/credentials/orders/test', headers=ALICE)
                assert refused.status_code == 200 and not refused.json()['ok']
            elif damage == 'authority':
                original = Authenticator.current
                async def narrowed(self, *args):
                    from dataclasses import replace
                    current = await original(self, *args)
                    return None if current is None else replace(current, principal=current.principal.model_copy(
                        update={'scopes': current.principal.scopes - {'credentials.write'}}))
                monkeypatch.setattr(Authenticator, 'current', narrowed)
            elif damage == 'after-register':
                register = kernel._spec_routes.register
                async def changed(spec, *args, **kwargs):
                    ref = await register(spec, *args, **kwargs)
                    await rotate()
                    return ref
                monkeypatch.setattr(kernel._spec_routes, 'register', changed)
            request = client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'native-kept-restore'})
            if damage == 'custody-race':
                from agentogami.hosts.rollback_service import ProductRollback
                from sqlalchemy import text
                from contextlib import asynccontextmanager
                reached, release = asyncio.Event(), asyncio.Event()
                human, custody = ProductRollback.human, ProductRollback._kept_credentials
                validations = 0
                @asynccontextmanager
                async def validated(*args):
                    nonlocal validations
                    async with custody(*args):
                        validations += 1
                        yield
                async def final_authority(*args):
                    await human(*args)
                    if validations == 2:  # Actual final human check after the second custody validation.
                        reached.set()
                        await release.wait()
                monkeypatch.setattr(ProductRollback, '_kept_credentials', validated)
                monkeypatch.setattr(ProductRollback, 'human', final_authority)
                restoring = asyncio.create_task(request)
                await asyncio.wait_for(reached.wait(), 10)
                rotating = asyncio.create_task(rotate())
                observer = api_db.engine()
                try:
                    async def blocked():
                        async with observer.connect() as connection:
                            while not rotating.done():
                                await connection.execute(text('SELECT pg_stat_clear_snapshot()'))
                                if await connection.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_locks l '
                                    'JOIN pg_stat_activity a ON a.pid=l.pid WHERE NOT l.granted '
                                    'AND a.query LIKE :table)'), {'table': '%' + api_db.name + '_cap_credentials%'}):
                                    return True
                        return False
                    assert await asyncio.wait_for(blocked(), 10), 'credential rotation must wait through binding commit'
                finally:
                    release.set()
                    response = await restoring
                    await rotating
                    await observer.dispose()
            else:
                response = await request
            succeeds = damage in {'none', 'custody-race'}
            assert response.status_code == (200 if succeeds else 400), response.text
            if not succeeds:
                assert store.status(wid)['client_agent_id'] == second['agent_id']
                assert not any(key.startswith('restore:') for key in store.status(wid)['build_keys'])
                return
            if damage == 'custody-race':
                return  # Rotation after commit is permitted; old pinned READ custody then refuses it.
            from agentogami.contracts import SpecRef
            ref = SpecRef.model_validate(response.json()['spec_ref'])
            await kernel._spec_routes.runtime_for(ref)
            tools, _ = kernel.composer._assembled_tools(ref)
            assert next(tool for tool in tools if tool.name == 'orders').effect is EffectClass.READ
            model._replies.extend([ToolCall('orders', {'label': 'one'}), Text('Read restored orders')])
            started = await client.post(f'/api/workspaces/{wid}/agent/runs', headers=ALICE,
                json={'input': 'Read restored order', 'request_key': 'restored-kept-read'})
            assert started.status_code == 202, started.text
            [lease] = await kernel.runtime._claim_for_worker('restore-read', 1)
            await kernel.runtime.execute(lease)
            request = json.loads(model.requests[-1].body)
            returned = [block for message in request['messages'] for block in message.get('content', [])
                if isinstance(block, dict) and block.get('type') == 'tool_result']
            content = returned[-1]['content'][0]['text']
            result = json.loads(next(line for line in content.splitlines() if line.startswith('{')))
            assert result['ok'] and result['rows'] == [{'tenant_id': 't1', 'total': 10}], result
            async with host.units(lease.scope) as uow:
                run = await uow.runs.get(lease.run_id)
            assert run.spec_hash == ref.spec_hash

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_native_rebuild_writes_the_spec_diff_the_changes_view_reads(api_db, tmp_path_factory):
    """Regression from the brain-lane move (05.73 review): the native build commit wrote the version and the binding but
    not design/spec-diffs/v1-v2.json, so GET /spec-diffs stayed empty and the Changes view had nothing to show."""
    tmp_path = tmp_path_factory.mktemp('d')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            _, store, wid, _, first, second, _ = await versions(api, root)
            assert (first['version'], second['version']) == (1, 2)
            assert store.list_spec_diffs(wid) == ['v1-v2']
            diff = store.spec_diff(wid, 1, 2)
            assert (diff['from'], diff['to']) == (1, 2)
            assert diff['evidence']['driven_by']
            listed = await api.client.get(f'/api/workspaces/{wid}/spec-diffs', headers=ALICE)
            assert listed.status_code == 200 and listed.json()['diffs'] == ['v1-v2']
            served = await api.client.get(f'/api/workspaces/{wid}/spec-diffs/v1-v2', headers=ALICE)
            assert served.status_code == 200 and served.json()['to'] == 2

    on_the_host(root, scenario())
