"""04.54 offline PR proof driver: actual runtime, approvals and dispatch.

Adapts testing/verification_lost_response.py independent COMMIT witness and
Hermes persistence conformance reply-loss pattern; no production permissions.
"""
from dataclasses import replace
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec, ExecLimits, GuardViolation, NotFound, RunStatus, Scope, Secret
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.dispatch.execution import _ExecutionBinding
from agentogami.kernel.state import tables
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.fixture_harness import fixture_setup


def native_pr_case(pg_schema, tmp_path, monkeypatch, case, *, composition=None, fixture=None, redemptions=None, restart=None):
    first_work = case in {'first-work', 'first-work-worker'}
    scanner_cases = {'scanner-after-branch', 'scanner-revoked', 'scanner-cancelled', 'scanner-task-stopped',
        'scanner-verification-changed', 'scanner-provision-rotated', 'scanner-staff-revoked'}
    partial_cases = scanner_cases | {'lost-branch-response'}
    assert importlib.util.find_spec('agentogami.hosts.pr'), 'open_pr needs its native admitted host publication service'
    from agentogami.hosts.pr import PrService, _BoundPr
    from agentogami.hosts.pr_provision import ProvisionSource
    import agentogami.hosts.wiring as wiring
    client = tasks.fixture_client()
    spec = client.spec.model_dump(mode='json')
    spec['audience'] = 'internal'
    spec['capabilities'].update(exec={'timeout_s': 60.0}, ver={'idempotency_window_s': 600.0})
    spec['policy']['approvals']['open_pr'] = {'reviewers': {'role': 'supervisor'}}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['roles'] = ['supervisor']
    deploy['identity']['tokens'][0]['client_staff'] = case != 'nonstaff-owner'
    for token in deploy['identity']['tokens'][1:]:
        if token['user'] == 'reviewer-1':
            token['client_staff'] = True
    deploy['identity']['tokens'][0]['scopes'].append('code.publish')
    if first_work:
        spec['capabilities']['tasks']['max_task_runs_per_deployment'] = 1
        spec['policy']['approvals']['create_task'] = {'reviewers': {'role': 'supervisor'}}
        deploy['identity']['tokens'][0]['scopes'].append('tools.execute')
    client = replace(client, spec=AgentSpec.model_validate(spec), deploy=DeploySpec.model_validate(deploy))
    if composition is not None:
        # The checked spec, policy and callbacks stay exact. Only the declared
        # offline test actors replace deployment identities, as other F3 ports.
        client = replace(composition.client, deploy=composition.client.deploy.model_copy(
            update={'identity': client.deploy.identity}))
    harness = ReferenceKernel(pg_schema, client=client,
        catalog=CATALOG if composition is None else composition.composer._catalog)
    if restart is not None:
        from pathlib import Path
        harness.client_id = restart['client_id']
        harness.principal = harness.principal.model_copy(update={'client_id': harness.client_id})
        harness.operator = harness.operator.model_copy(update={'client_id': harness.client_id})
        harness.clock.now = datetime.fromisoformat(restart['clock'])
        harness._dir = Path(restart['harness_dir'])
        harness._scripts.update(restart['scripts'])
    harness.principal = harness.principal.model_copy(update={'scopes': frozenset({'tasks.read', 'tasks.write', 'code.publish'})})
    if first_work:
        harness.principal = harness.principal.model_copy(update={
            'scopes': harness.principal.scopes | {'tools.execute'}})
    active, requests, remote = {}, [], {}
    preparation_errors, lookup_calls, witnesses, publication_errors, lookup_results = [], [], [], [], []
    actions, phase_witnesses = [], []
    original_publish = _BoundPr.publish
    async def observe_publish(self, action):
        try:
            return await original_publish(self, action)
        except Exception as error:
            publication_errors.append(error)
            raise
    monkeypatch.setattr(_BoundPr, 'publish', observe_publish)
    original_lookup = _BoundPr.lookup
    async def observe_lookup(self, key):
        lookup_calls.append(key)
        result = await original_lookup(self, key)
        lookup_results.append(result)
        if case in scanner_cases and len(lookup_results) == 1:
            active['scope_revoked'] = True
        return result
    monkeypatch.setattr(_BoundPr, 'lookup', observe_lookup)
    original_prepare = _BoundPr.prepare
    async def observe_prepare(self, *args, **kwargs):
        try:
            return await original_prepare(self, *args, **kwargs)
        except Exception as error:
            preparation_errors.append(error)
            raise
    monkeypatch.setattr(_BoundPr, 'prepare', observe_prepare)
    policy = {'id': 7, 'target': 'branch', 'source_type': 'Repository', 'source': 'owner/project',
        'enforcement': 'active', 'conditions': {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}},
        'rules': [{'type': 'update', 'parameters': {'update_allows_fetch_and_merge': False}}], 'bypass_actors': []}
    record = {'version': 1, 'client_id': harness.client_id, 'tenant_id': 't1', 'repository': 'owner/project',
        'repository_id': 17, 'actor_id': 42, 'credential': {'secret': 'pr-fixture-v1'}, 'credential_version': 'v1',
        'credential_sha256': hashlib.sha256(b'unit-only-synthetic-token').hexdigest(), 'selected_repository_ids': [17],
        'grants': {'metadata': 'read', 'contents': 'write', 'pull_requests': 'write'},
        'verified_at': int(harness.clock().timestamp())-1, 'valid_until': int(harness.clock().timestamp())+600,
        'credential_expires_at': int(harness.clock().timestamp())+3600,
        'operator_subject': 'offline-operator', 'evidence_ref': 'offline-fixture',
        'author_name': 'Approved Author', 'author_email': 'author@example.test', 'main_policy': policy, 'bypass_exclusions': []}
    path = tmp_path / 'operator.json'
    path.write_text(json.dumps(record), encoding='utf-8')
    source = ProvisionSource.configured(path, scope=Scope(client_id=harness.client_id, tenant_id='t1'),
        clock=lambda: harness.clock().timestamp())
    def object_sha(kind, data):
        return hashlib.sha1(kind.encode()+b' '+str(len(data)).encode()+b'\0'+data).hexdigest()
    def handle(request):
        requests.append(request)
        route = request.url.path
        def created(body):
            if case in {'hard-kill-worker', 'hard-kill-branch'}:
                import os
                with (tmp_path / 'destination.jsonl').open('a', encoding='utf-8') as journal:
                    journal.write(json.dumps({'path': route, 'state': remote}) + '\n')
                    journal.flush()
                    os.fsync(journal.fileno())
            return httpx.Response(201, json=body)
        if request.method == 'POST':
            data = json.loads(request.content)
            if route.endswith('/git/blobs'):
                import base64
                remote['blob'] = {'sha': object_sha('blob', base64.b64decode(data['content']))}
                remote.setdefault('blobs', {})[remote['blob']['sha']] = remote['blob']
                return created(remote['blob'])
            if route.endswith('/git/trees'):
                if first_work:
                    from agentogami.testing.first_work import tree_sha
                    remote['tree'] = {'sha': tree_sha(data['tree']), 'tree': data['tree'], 'truncated': False}
                    return created(remote['tree'])
                # This native case has one exact verified regular file.
                [entry] = data['tree']
                assert entry['path'] == 'report.txt' and entry['mode'] == '100644'
                sha = object_sha('tree', b'100644 report.txt\0'+bytes.fromhex(entry['sha']))
                remote['tree'] = {'sha': sha, 'tree': data['tree'], 'truncated': False}
                return created(remote['tree'])
            if route.endswith('/git/commits'):
                person = data['author']
                stamp = int(datetime.fromisoformat(person['date'].replace('Z', '+00:00')).timestamp())
                who = f"{person['name']} <{person['email']}> {stamp} +0000"
                raw = f"tree {data['tree']}\nparent {data['parents'][0]}\nauthor {who}\ncommitter {who}\n\n{data['message']}".encode()
                sha = object_sha('commit', raw)
                remote['commit'] = {'sha': sha, 'tree': {'sha': data['tree']}, 'parents': [{'sha': data['parents'][0]}]}
                return created(remote['commit'])
            if route.endswith('/git/refs'):
                assert 'branch' not in remote, 'branch publication must not be replayed'
                remote['branch'] = {'ref': data['ref'], 'object': {'type': 'commit', 'sha': data['sha']}}
                if case == 'lost-ref-response':
                    remote['pending_branch'] = remote.pop('branch')
                    raise httpx.ReadTimeout('offline branch effect committed without its receipt')
                if case in {'existing-exact-pr', 'conflicting-existing-pr', 'ambiguous-existing-pr'}:
                    remote['pr'] = {'number': 1, 'state': 'open', 'merged_at': None,
                        'head': {'ref': data['ref'].removeprefix('refs/heads/'),
                            'sha': 'b'*40 if case == 'conflicting-existing-pr' else remote['commit']['sha'],
                            'repo': {'full_name': 'owner/project'}},
                        'base': {'ref': 'main', 'sha': 'a'*40, 'repo': {'full_name': 'owner/project'}}}
                return created(remote['branch'])
            assert route.endswith('/pulls') and 'pr' not in remote, 'exactly one PR effect'
            remote['pr'] = {'number': 1, 'state': 'open', 'merged_at': None,
                'head': {'ref': data['head'], 'sha': remote['commit']['sha'], 'repo': {'full_name': 'owner/project'}},
                'base': {'ref': 'main', 'sha': 'a'*40, 'repo': {'full_name': 'owner/project'}}}
            if case == 'lost-pr-response':
                raise httpx.ReadTimeout('synthetic lost acknowledgement')
            if case == 'delayed-pr-response':
                remote['pending_pr'] = remote.pop('pr')
                raise httpx.ReadTimeout('offline PR effect is not visible until later')
            return created(remote['pr'])
        assert request.method == 'GET', 'no merge/delete/admin/update route'
        if route == '/user': data = {'id': 42, 'type': 'User'}
        elif route == '/repos/owner/project': data = {'id': 17, 'full_name': 'owner/project', 'default_branch': 'main', 'permissions': {'admin': False}}
        elif '/rules/branches/' in route: data = [{'type': 'update', 'ruleset_id': 7, 'ruleset_source_type': 'Repository', 'ruleset_source': 'owner/project', 'parameters': {'update_allows_fetch_and_merge': False}}]
        elif '/rulesets/' in route: data = policy
        elif route.endswith('/git/commits/'+'a'*40): data = {'sha': 'a'*40, 'tree': {'sha': '4b825dc642cb6eb9a060e54bf8d69288fbee4904'}}
        elif '/git/trees/' in route:
            data = {'sha': '4b825dc642cb6eb9a060e54bf8d69288fbee4904', 'truncated': False, 'tree': []}
            if remote.get('tree') and route.endswith('/' + remote['tree']['sha']):
                data = remote['tree']
            if case == 'foreign-base-tree':
                data = {'sha': object_sha('tree', b'100644 unapproved.txt\0'+bytes.fromhex('b'*40)),
                    'truncated': False, 'tree': [{'path': 'unapproved.txt', 'mode': '100644', 'type': 'blob', 'sha': 'b'*40}]}
        elif '/git/blobs/' in route: data = remote.get('blobs', {}).get(route.rsplit('/', 1)[-1])
        elif '/git/commits/' in route: data = remote.get('commit')
        elif route.endswith('/git/ref/heads/main'):
            data = {'ref': 'refs/heads/main', 'object': {'type': 'commit',
                'sha': 'b'*40 if case == 'base-moved-before-pr' else 'a'*40}}
        elif '/git/ref/' in route:
            data = remote.get('branch')
            if data is not None and case == 'branch-moved-before-pr':
                data = {**data, 'object': {'type': 'commit', 'sha': 'b'*40}}
        elif route.endswith('/pulls'):
            data = [] if 'pr' not in remote else [remote['pr']]
            if case == 'ambiguous-existing-pr' and data: data = data * 2
        elif route.endswith('/pulls/1'): data = remote['pr']
        else: raise AssertionError(route)
        return httpx.Response(200 if data is not None else 404, json=data)
    class NoExecution:
        async def run(self, *args): raise AssertionError('PR never executes sandbox commands')
        async def result(self, *args): raise AssertionError('PR never inspects sandbox')
    def no_execution_request(action):
        raise AssertionError('PR never executes sandbox commands')
    backend = _ExecutionBinding(NoExecution(), 'isolated', ExecLimits(cpus=1.0, memory_bytes=64*1024*1024,
        max_processes=24, wall_time_s=60.0, output_bytes=4096),
        {'run_in_sandbox': no_execution_request, 'run_code': no_execution_request}, client.deploy.environment)
    original_validate, original_composer = wiring.validate, wiring.Composer
    if not first_work:
        monkeypatch.setattr(wiring, 'validate', lambda *a, **kw: original_validate(*a, **{**kw, 'execution': backend}))
    async def secret(ref):
        from agentogami.kernel.dispatch.capability import authorized_action
        if case == 'revoked-during-secret' and authorized_action() is not None:
            active['revoked'] = True
        if case == 'staff-revoked-during-secret' and authorized_action() is not None:
            active['staff_revoked'] = True
        return Secret('unit-only-synthetic-token')
    def compose(**kw):
        original_authority = kw['authority']
        class RevocableAuthority:
            async def current(self, *args):
                actual = None if active.get('revoked') else await original_authority.current(*args)
                if actual is not None and active.get('scope_revoked'):
                    actual = replace(actual, principal=actual.principal.model_copy(update={
                        'scopes': actual.principal.scopes - {'code.publish'}}))
                if actual is not None and active.get('staff_revoked'):
                    actual = replace(actual, client_staff=False)
                return actual
        service = kw['_pr']
        assert type(service) is PrService, 'production host must construct the private PR boundary'
        service.authority = RevocableAuthority()
        original_units = service.units
        @asynccontextmanager
        async def losing_units(scope):
            from agentogami.hosts.pr_phases import phases
            from agentogami.kernel.dispatch.capability import authorized_action
            from agentogami.testing.fakes.connector import ResponseLost
            action = authorized_action()
            if action is not None and action.prepared.tool == 'open_pr' and not any(action is old for old in actions):
                if redemptions is not None:
                    assert any(r[4].prepared == action.prepared and r[4].idempotency_key == action.idempotency_key
                        for r in redemptions), 'PR effect lacks its exact redeemed token binding'
                actions.append(action)
            async with original_units(scope) as uow:
                yield uow
            if (case in partial_cases | {'lost-tool-response', 'cancelled-lost-tool-response', 'hard-kill-worker', 'begun-pr-no-receipt', 'first-work'}
                    and action is not None and not active.get('lost')):
                phase = 'branch' if case in partial_cases | {'hard-kill-worker'} else 'pr'
                state = 'begun' if case == 'begun-pr-no-receipt' else 'finished'
                # Observe on a separate connection after the real host COMMIT.
                async with active['kernel'].host.engine.connect() as conn:
                    row = (await conn.execute(select(phases).where(
                        phases.c.client_id == scope.client_id, phases.c.tenant_id == scope.tenant_id,
                        phases.c.op_id == action.prepared.op_id, phases.c.step == phase,
                        phases.c.state == state))).mappings().first()
                if row is not None:
                    witnesses.append(dict(row))
                    async with active['kernel'].host.engine.connect() as conn:
                        all_phases = (await conn.execute(select(phases).where(
                            phases.c.client_id == scope.client_id, phases.c.tenant_id == scope.tenant_id,
                            phases.c.op_id == action.prepared.op_id))).mappings().all()
                        operation = (await conn.execute(select(tables.operations).where(
                            tables.operations.c.op_id == action.prepared.op_id))).mappings().one()
                    assert operation['status'] == 'admitted'
                    assert operation['idempotency_key'] == action.idempotency_key
                    assert len(all_phases) == (len(remote['blobs']) + 4 if first_work else 4 if phase == 'branch' else 5) and all(r['state'] == (state if r['step'] == phase else 'finished')
                        and r['digest'] == action.prepared.digest for r in all_phases)
                    if phase == 'branch':
                        assert not any(r['step'] == 'pr' for r in all_phases) and 'pr' not in remote
                    phase_witnesses.extend(dict(r) for r in all_phases)
                    active['lost'] = True
                    if case == 'hard-kill-worker':
                        from agentogami.testing.faults.harness import park
                        park(tmp_path / 'branch-committed')
                        raise AssertionError('worker was not killed at the committed branch barrier')
                    if case == 'cancelled-lost-tool-response':
                        kernel = active['kernel']
                        async with original_open(kernel.host, kernel.client, http_client=kernel.http_client,
                                clock=harness.clock, _pr_provision=source) as remote_kernel:
                            await remote_kernel.runtime.cancel(action.prepared.call_key[0], harness.principal)
                    raise ResponseLost('PR reply lost after independently witnessed receipt COMMIT')
        service.units = losing_units
        active['service'] = service
        return original_composer(**{**kw, **({} if first_work else {'execution': backend}), 'authority': service.authority})
    monkeypatch.setattr(wiring, 'Composer', compose)
    import agentogami.testing.reference.harness as harness_module
    original_open = harness_module.open_kernel
    @asynccontextmanager
    async def provisioned_host(host, client, **kw):
        client_http = kw['http_client']
        original_transport = client_http._transport
        class DestinationTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return handle(request) if request.url.host == 'api.github.com' else await original_transport.handle_async_request(request)
        class FixtureSecrets:
            async def resolve(self, ref):
                return await secret(ref) if ref.secret == 'pr-fixture-v1' else await host.secrets.resolve(ref)
        client_http._transport = DestinationTransport()
        try:
            if first_work:
                from agentogami.testing.first_work import sandbox
                kw['_task_sandbox'] = sandbox(tmp_path)
            async with original_open(replace(host, secrets=FixtureSecrets()), client, **kw, _pr_provision=source) as kernel:
                yield kernel
        finally:
            client_http._transport = original_transport
    monkeypatch.setattr(harness_module, 'open_kernel', provisioned_host)
    async def drive_scenario(kernel):
        active['kernel'] = kernel
        if first_work:
            from agentogami.testing.first_work import journey
            return await journey(harness, kernel, tmp_path, pg_schema, restart=restart,
                requests=requests, remote=remote, witnesses=witnesses, actions=actions,
                lookup_calls=lookup_calls)
        if restart is not None:
            assert case == 'hard-kill-worker'
            [lease] = await kernel.runtime.claim('pr-hard-kill-worker', 1)
            assert lease.run_id == restart['run_id']
            await kernel.runtime.execute(lease)
            raise AssertionError('hard-kill worker did not reach its committed branch barrier')
        if case == 'composition':
            from agentogami.testing.conformance.composition import ClientComposition, PlaceholderSecrets
            agent = await kernel.composer.assemble(kernel.spec_ref)
            bindings, capability_of = kernel.composer._assembled_tools(kernel.spec_ref, engine=agent.engine)
            return ClientComposition(kernel.client, bindings, capability_of, kernel.composer,
                kernel.spec_ref, agent, kernel.http_client._transport, PlaceholderSecrets())
        session = 'pr-'+uuid4().hex
        criterion = json.dumps({'gate': 'artifact', 'path': 'report.txt', 'sha256': hashlib.sha256(b'report\n').hexdigest()}, sort_keys=True, separators=(',', ':'))
        created = await tasks.admit(harness, kernel, (('create_task', {**tasks.CREATE, 'repository': 'owner/project',
            'base_revision': 'a'*40, 'done_criteria': [criterion], 'scope': ['read_task', 'ws_read', 'ws_write', 'verify_task', 'open_pr']
                + (['attach_task', 'set_task_state'] if case == 'scanner-task-stopped' else
                   ['attach_task'] if case == 'scanner-verification-changed' else [])}),), session=session, key=uuid4().hex)
        await tasks.execute(harness, kernel, created)
        setup_runs = [created]
        task_id = (await tasks.rows(kernel, harness))['tasks'][0]['task_id']
        for script in ((('ws_write', {'task': task_id, 'path': 'report.txt', 'content': 'report\n'}),), (('verify_task', {'task': task_id}),)):
            run = await tasks.admit(harness, kernel, script, session=session, key=uuid4().hex)
            await tasks.execute(harness, kernel, run)
            setup_runs.append(run)
        if composition is not None:
            from agentogami.testing.conformance.capabilities import schema_rows
            before = await schema_rows(kernel.host.engine)
        run = await tasks.admit(harness, kernel, (('open_pr', {'task': task_id, 'title': 'Verified report', 'body': 'Exact verified files.'}),), session=session, key=uuid4().hex)
        active['scope_revoked'] = case == 'scope-revoked-before-prepare'
        [lease] = await kernel.runtime.claim('pr-fixture', 1)
        await kernel.runtime.execute(lease)
        if case == 'scope-revoked-before-prepare':
            assert not requests, 'revoked publication scope must prevent even provider preparation reads'
            return
        if case == 'foreign-base-tree':
            assert preparation_errors, 'a valid foreign tree must not replace the immutable base commit tree'
            assert isinstance(preparation_errors[0], GuardViolation)
            assert not any(r.method == 'POST' for r in requests)
            return
        if preparation_errors:
            raise preparation_errors[0]
        assert not any(r.method == 'POST' for r in requests), 'preparation cannot publish before actual approval'
        async with kernel.host.units(Scope(client_id=harness.client_id, tenant_id='t1')) as uow:
            approval = (await uow.session.execute(select(tables.approvals).where(tables.approvals.c.run_id == run))).mappings().one()
        from agentogami.kernel.policy.decisions import ApprovalDecisions
        declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        reviewer = await kernel.composer._authority.current(harness.client_id, 't1', 'reviewer-1' if case == 'other-reviewer' else 'u1')
        decisions = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=declarations, clock=harness.clock,
            approvals_decided=kernel.runtime.approvals_decided)
        if case == 'nonstaff-owner':
            assert reviewer.client_staff is False
            with pytest.raises(NotFound, match='no eligible approval'):
                await decisions.decide(approval['approval_id'], reviewer.principal, 'approve', approval['revision'])
            assert not any(r.method == 'POST' for r in requests)
            return
        assert reviewer.client_staff is True
        await decisions.decide(approval['approval_id'], reviewer.principal, 'approve', approval['revision'])
        if case == 'busy':
            # reference run 9's bound: the publication's first unit (`_transaction`, exclusive policy lock) meets
            # a holder before any step is claimed or sent: a retryable no-effect failure, never an UNKNOWN operation.
            import agentogami.hosts.pr as pr_host
            from agentogami.testing.lock_busy import contended
            seen = []
            monkeypatch.setattr(pr_host, 'lock_exclusive', contended(pr_host.lock_exclusive, harness.client_id, seen=seen))
            [lease] = await kernel.runtime.claim('pr-fixture', 1)
            await kernel.runtime.execute(lease)
            async with kernel.host.engine.connect() as conn:
                operation = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().one()
            assert len(seen) == 1 and seen[0] is not None, 'the publication never met the held lock'
            assert operation['status'] == 'failed', operation['status']
            assert 'busy' in operation['receipt']['model_result']
            assert not any(r.method == 'POST' for r in requests)
            ended = await kernel.runtime.result(run, harness.principal)
            assert ended.status is not RunStatus.NEEDS_RECONCILIATION and ended.unresolved_operations == (), ended
            return
        if case == 'hard-kill-branch':
            from agentogami.testing.pr_restart import kill_branch_worker
            killed_operation, destination = await kill_branch_worker(harness, kernel, run, tmp_path, pg_schema)
            remote.update(destination)
            harness.clock.advance(kernel.host.settings.lease_s + 1)
        else:
            [lease] = await kernel.runtime.claim('pr-fixture', 1)
            if case == 'other-reviewer':
                with pytest.raises(GuardViolation, match='current authorized task owner'):
                    await kernel.runtime.execute(lease)
            else:
                await kernel.runtime.execute(lease)
        if case in scanner_cases | {'hard-kill-branch', 'begun-pr-no-receipt', 'delayed-pr-response', 'lost-ref-response'}:
            from agentogami.hosts.scanner import Scanner
            async with kernel.host.engine.connect() as conn:
                partial = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().one()
            if case in scanner_cases:
                assert partial['status'] == 'unknown' and partial['reason'] == 'partial_operation'
                assert partial['receipt']['destination']['completed_phase'] == 'branch'
                assert len(actions) == 1
            elif case == 'hard-kill-branch':
                assert partial == killed_operation
            else:
                from agentogami.contracts import LookupIndeterminate
                assert partial['status'] == 'unknown' and all(isinstance(item, LookupIndeterminate) for item in lookup_results)
                assert len([r for r in requests if r.method == 'POST' and r.url.path.endswith('/pulls')]) == (1 if case == 'delayed-pr-response' else 0)
            assert 'pr' not in remote
            active['scope_revoked'] = False
            if case == 'scanner-revoked':
                active['scope_revoked'] = True
            elif case == 'scanner-staff-revoked':
                active['staff_revoked'] = True
            elif case == 'scanner-cancelled':
                await kernel.runtime.cancel(run, harness.principal)
            elif case == 'scanner-provision-rotated':
                path.write_text(json.dumps({**record, 'credential_version': 'v2'}), encoding='utf-8')
            elif case == 'scanner-verification-changed':
                control_session = session + '-control'
                changed = await tasks.admit(harness, kernel, (('attach_task', {'task': task_id, 'session': control_session}),
                    ('ws_read', {'task': task_id, 'path': 'report.txt'}),
                    ('ws_write', {'task': task_id, 'path': 'report.txt', 'content': 'changed\n',
                        'base_hash': hashlib.sha256(b'report\n').hexdigest()})), session=control_session, key=uuid4().hex)
                await tasks.execute(harness, kernel, changed)
                assert (await tasks.rows(kernel, harness))['workspaces'][0]['files_revision'] == 2
            elif case == 'scanner-task-stopped':
                task = (await tasks.rows(kernel, harness))['tasks'][0]
                control_session = session + '-control'
                stopped = await tasks.admit(harness, kernel, (('attach_task', {'task': task_id, 'session': control_session}),
                    ('set_task_state', {'task': task_id,
                    'expected_revision': task['revision'], 'state': 'stopped', 'reason': 'cancelled'})),
                    session=control_session, key=uuid4().hex)
                await tasks.execute(harness, kernel, stopped)
                assert (await tasks.rows(kernel, harness))['tasks'][0]['state'] == 'stopped'
            elif case == 'delayed-pr-response':
                remote['pr'] = remote.pop('pending_pr')
            elif case == 'lost-ref-response':
                remote['branch'] = remote.pop('pending_branch')
            async with original_open(kernel.host, kernel.client, http_client=kernel.http_client,
                    clock=harness.clock, _pr_provision=source) as fresh_kernel:
                assert fresh_kernel.runtime is not kernel.runtime
                active['kernel'] = fresh_kernel
                if case != 'hard-kill-branch':
                    assert run in await fresh_kernel.runtime.reconciliation_candidates()
                else:
                    assert run in await fresh_kernel.runtime.expired_leases()
                scanned = await Scanner(fresh_kernel.runtime, reconcile=fresh_kernel.recovery.reconcile_admitted).scan_once()
                if case == 'hard-kill-branch':
                    assert (run, RunStatus.INTERRUPTED) in scanned.recovered
            active['kernel'] = kernel
        async with kernel.host.units(Scope(client_id=harness.client_id, tenant_id='t1')) as uow:
            operation = (await uow.session.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().one()
        if case in (scanner_cases - {'scanner-after-branch'}) | {'begun-pr-no-receipt', 'delayed-pr-response', 'lost-ref-response'}:
            assert operation['status'] == 'unknown'
            assert ('pr' in remote) == (case == 'delayed-pr-response')
            assert len([r for r in requests if r.method == 'POST' and r.url.path.endswith('/pulls')]) == (
                1 if case == 'delayed-pr-response' else 0)
            if case in scanner_cases:
                assert operation['receipt']['destination']['completed_phase'] == 'branch'
            else:
                # D178 deliberately admits only partial_operation UNKNOWN.
                # A begun PR with uncertain response stays operator-owned even
                # if its delayed destination effect later becomes visible.
                assert operation['reason'] != 'partial_operation'
                assert len(actions) == 1 and len(lookup_results) == 1
            if case == 'lost-ref-response':
                from agentogami.hosts.pr_phases import phases
                async with kernel.host.engine.connect() as conn:
                    journal = (await conn.execute(select(phases).where(
                        phases.c.client_id == harness.client_id, phases.c.tenant_id == 't1',
                        phases.c.op_id == operation['op_id']))).mappings().all()
                [branch] = [row for row in journal if row['step'] == 'branch']
                assert len(journal) == 4 and branch['state'] == 'begun' and branch['receipt'] is None
                assert all(row['state'] == 'finished' for row in journal if row['step'] != 'branch')
                assert not any(row['step'] == 'pr' for row in journal)
                target = operation['preconditions']['target']
                assert remote['branch'] == {'ref': 'refs/heads/' + target['branch'],
                    'object': {'type': 'commit', 'sha': target['head']}}
                assert remote['commit'] == {'sha': target['head'], 'tree': {'sha': target['tree']},
                    'parents': [{'sha': target['base']}]}
                assert len([r for r in requests if r.method == 'POST' and r.url.path.endswith('/git/refs')]) == 1
            if case == 'scanner-cancelled':
                assert (await kernel.runtime.inspect(run, harness.operator)).run.cancel_requested is True
        elif case in {'branch-moved-before-pr', 'base-moved-before-pr', 'conflicting-existing-pr', 'ambiguous-existing-pr'}:
            assert not any(r.method == 'POST' and r.url.path.endswith('/pulls') for r in requests)
            assert operation['status'] == 'unknown', 'partial publication must remain unknown'
        elif case in {'other-reviewer', 'revoked-during-secret', 'staff-revoked-during-secret'}:
            assert not any(r.method == 'POST' for r in requests)
        else:
            assert operation['status'] == 'succeeded', publication_errors
            assert remote['branch']['ref'] == 'refs/heads/brain/'+task_id+'/'+operation['op_id']
            assert len([r for r in requests if r.method == 'POST' and r.url.path.endswith('/pulls')]) == (0 if case == 'existing-exact-pr' else 1)
            assert operation['preconditions']['snapshot']['files_revision'] == 1
            if case == 'literal-resource':
                assert operation['resource_key'] == 'github:pr:owner/project/brain/'+task_id+'/'+operation['op_id']
                assert operation['preconditions']['requires_client_staff'] is True
            if case == 'hard-kill-branch':
                from agentogami.contracts import LookupResumable
                from agentogami.testing.pr_restart import destination_rows
                assert len(actions) == len(lookup_results) == 1 and isinstance(lookup_results[0], LookupResumable)
                assert actions[0].generation > operation['generation'] == killed_operation['generation']
                assert actions[0].prepared.op_id == operation['op_id'] == killed_operation['op_id']
                assert actions[0].prepared.digest == operation['digest'] == killed_operation['digest']
                assert operation['approval_id'] == killed_operation['approval_id']
                effects = destination_rows(tmp_path)
                assert len(effects) == len({effect['path'] for effect in effects}) == 5
                assert effects[-1]['path'].endswith('/pulls')
            if case in {'lost-branch-response', 'scanner-after-branch'}:
                from agentogami.contracts import LookupResumable
                assert len(witnesses) == 1
                assert len(lookup_results) == (2 if case == 'scanner-after-branch' else 1)
                assert all(isinstance(result, LookupResumable) for result in lookup_results)
                assert lookup_results[0].op_id == operation['op_id'] and lookup_results[0].digest == operation['digest']
                assert dict(lookup_results[0].receipt) == {**operation['preconditions']['target'], 'completed_phase': 'branch'}
                assert len(actions) == 2 and actions[0].prepared == actions[1].prepared
                async with kernel.host.engine.connect() as conn:
                    attempts = (await conn.execute(select(tables.outbox_events).where(
                        tables.outbox_events.c.run_id == run, tables.outbox_events.c.type == 'operation.attempt')
                        .order_by(tables.outbox_events.c.seq))).mappings().all()
                assert tuple(r['payload'].get('purpose', 'tool') for r in attempts) == (
                    ('tool', 'lookup', 'lookup', 'tool') if case == 'scanner-after-branch' else ('tool', 'lookup', 'tool'))
                assert len({r['attempt_id'] for r in attempts}) == len(attempts)
                if case == 'scanner-after-branch':
                    assert actions[1].generation > actions[0].generation == operation['generation']
                assert len([r for r in requests if r.method == 'POST']) == 5
            if case in {'lost-tool-response', 'cancelled-lost-tool-response'}:
                assert len(witnesses) == len(lookup_calls) == 1, publication_errors
                assert witnesses[0]['op_id'] == operation['op_id']
                assert operation['receipt']['omitted'] == {}
                assert witnesses[0]['receipt'] == operation['receipt']['destination']
                result = await kernel.runtime.result(run, harness.principal)
                assert result.status is (RunStatus.CANCELLED if case == 'cancelled-lost-tool-response'
                    else RunStatus.COMPLETED)
        assert all('/merge' not in r.url.path for r in requests)
        if composition is not None:
            from agentogami.testing.conformance.tasks import _check_fixture_control
            from agentogami.testing.lost_response import ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts
            async with kernel.host.engine.connect() as conn:
                attempts = (await conn.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run, tables.outbox_events.c.type == 'operation.attempt')
                    .order_by(tables.outbox_events.c.seq))).mappings().all()
                approved = (await conn.execute(select(tables.approvals).where(
                    tables.approvals.c.approval_id == operation['approval_id']))).mappings().one()
            assert len(actions) == 1 and len(attempts) == 2
            ids = tuple(r['attempt_id'] for r in attempts)
            assert len(set(ids)) == 2 and all(r['op_id'] == operation['op_id'] for r in attempts)
            assert tuple(r['payload'].get('purpose', 'tool') for r in attempts) == ('tool', 'lookup')
            assert approved['status'] == 'consumed' and approved['decided_by'] == 'u1'
            assert approved['digest'] == operation['digest'] and approved['op_id'] == operation['op_id']
            after = await schema_rows(kernel.host.engine)
            for table, expected in (('cap_exec.pr_phases', phase_witnesses),
                    ('operations', [dict(operation)]), ('approvals', [dict(approved)])):
                delta = set(after[table]) - set(before[table])
                assert len(delta) == len(expected) and all(after[table][key] in expected for key in delta)
                after[table] = {key: value for key, value in after[table].items() if key not in delta}
            inspected = await kernel.runtime.inspect(run, harness.operator)
            budget_keys = frozenset((k.kind.value, k.key, k.period,
                '*' if k.kind.value == 'deployment' else harness.principal.tenant_id)
                for k in kernel.budget.scope_keys(inspected.run))
            _check_fixture_control(before, after, runs=(*setup_runs, run), client_id=harness.client_id,
                tenant_id=harness.principal.tenant_id, budget_keys=budget_keys)
            proof = ToolLostResponseEvidence(fixture.spec.effect.name, operation['status'], ('send', 'lookup'),
                1, ids, run, result.status.value, case == 'cancelled-lost-tool-response', composition, fixture)
            return replace(proof, _seal=(_PROOF_AUTHORITY, _proof_facts(proof)))
    async def scenario(kernel):
        with ExitStack() as stack:
            if composition is not None:
                from agentogami.testing.task_fixture import TaskLostResponseFixture
                from agentogami.testing.verification_fixture import VerificationLostResponseFixture
                surface = kernel.composer._assembled_surface(kernel.spec_ref)
                assert any(item is fixture for item in surface.fixtures)
                assert surface.callbacks['open_pr'] is fixture.callback
                for item in surface.fixtures:
                    if type(item) is TaskLostResponseFixture:
                        stack.enter_context(fixture_setup(item, units=kernel.host.units,
                            fence=kernel.composer._tasks.mutation_fence(surface.registry,
                                kernel.composer._conditional_approval_defaults),
                            artifacts=kernel.host.artifacts, artifact_fence=kernel.runtime.fence))
                    if type(item) is VerificationLostResponseFixture:
                        stack.enter_context(fixture_setup(item, units=kernel.host.units,
                            fence=kernel.composer._verification.mutation_fence(surface.registry)))
                stack.enter_context(fixture_setup(fixture, binding=kernel.composer._pr.bind(surface.registry, kernel.spec_ref)))
            return await drive_scenario(kernel)
    proof = harness._drive(scenario)
    if composition is not None:
        model = harness.model_census(proof.run_id)
        assert model.http_requests and model.mismatches() == []
    return proof


def pr_lost_response(composition, schema, fixture, *, cancel):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from agentogami.testing.lost_response import _checked_contributions
    with TemporaryDirectory(prefix='agentogami-pr-f3-') as directory, pytest.MonkeyPatch.context() as patch:
        with _checked_contributions(composition) as redemptions:
            return native_pr_case(schema, Path(directory), patch,
                'cancelled-lost-tool-response' if cancel else 'lost-tool-response',
                composition=composition, fixture=fixture, redemptions=redemptions)
