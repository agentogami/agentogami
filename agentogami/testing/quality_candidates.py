"""04.99 candidate publication through genuine native dispatch; offline only."""
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
import hashlib
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose import DeploySpec
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.tasks import CREATE, fixture_client
from agentogami.testing.fixture_harness import fixture_setup


def native_candidates(schema, directory, patch, *, exercise=None, compose_only=False,
                      composition=None,fixture=None,redemptions=(),cancel=False,hosted=False):
    client = fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw['audience'] = 'internal'
    raw['capabilities']['quality'] = {'idempotency_window_s':600.0}
    # Every quality tool that asks has a reviewer rule (internal audience).
    raw['policy']['approvals'].update({name:{'reviewers':{'role':'supervisor'}} for name in
        ('transition_quality_case','publish_quality_change')})
    deployment = client.deploy.model_dump(mode='json')
    deployment['identity']['tokens'][0]['scopes'].append('workspace.propose')
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment))
    if composition is not None:
        client = replace(composition.client,deploy=composition.client.deploy.model_copy(update={'identity':client.deploy.identity}))
    products = ProductServices(directory/'products')
    from importlib.util import find_spec
    if not hosted and find_spec('agentogami.hosts.quality_candidates') is not None:
        from agentogami.hosts.quality_candidates import QualityCandidates
        from agentogami.kernel.compose import Composer
        original_init = Composer.__init__
        def inject(composer, *args, **kwargs):
            original_init(composer, *args, **kwargs)
            if composer._quality is not None:
                composer._quality.candidates = QualityCandidates(composer=composer,
                    client=replace(client,root=composer._client_root,deploy=composer._deploy))
        patch.setattr(Composer,'__init__',inject)
    @asynccontextmanager
    async def wired(*args, **kwargs):
        async with open_kernel(*args, **{**kwargs, 'products': products}) as kernel:
            # Production constructor wiring and the canonical migrated schema
            # (0029) are used as-is; no test-only table is created here.
            yield kernel
    patch.setattr('agentogami.testing.reference.harness.open_kernel', wired)
    harness = ReferenceKernel(schema, client=client, **({} if composition is None else {'catalog':composition.composer._catalog}))
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({
        'tasks.read','tasks.write','workspace.propose'})})
    async def drive(kernel):
        declared, _ = kernel.composer._assembled_tools(kernel.spec_ref)
        assert 'edit_candidate' in {item.name for item in declared}, 'native shared candidate editor is absent'
        if hosted:
            # The normal host must bind both its real Composer and its existing
            # SpecRoutes. This mode never patches Composer or assigns the host.
            from agentogami.hosts.quality_candidates import QualityCandidates
            candidate_host=kernel.composer._quality.candidates
            assert type(candidate_host) is QualityCandidates
            assert candidate_host.composer is kernel.composer and candidate_host.client is kernel.client
            assert candidate_host.routes is kernel._spec_routes
        if compose_only:
            from types import SimpleNamespace
            built = await kernel.composer.assemble(kernel.spec_ref)
            declared,_ = kernel.composer._assembled_tools(kernel.spec_ref,engine=built.engine)
            return SimpleNamespace(client=kernel.client,composer=kernel.composer,spec_ref=kernel.spec_ref,
                bindings=declared,engine=built.engine)
        wid = products.create(harness.principal)
        token = (await kernel.host.secrets.resolve(client.deploy.identity.tokens[0].token)).reveal()
        app = create_app(kernel, await authenticator_for(kernel), products=products)
        if not hosted:
            kernel.composer._quality.candidates.routes = kernel._spec_routes
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://candidate.test',
                headers={'Authorization':'Bearer '+token}) as api:
            async def start(name, args):
                response = await api.post('/api/sessions/brain:'+wid+'/runs', json={
                    'input':'Prepare the requested quarterly report.','request_key':uuid4().hex,'mode':'work'})
                assert response.status_code == 202, response.text
                run = response.json()['run_id']
                harness._scripts[run] = ((name, args),)
                [lease] = await kernel.runtime.claim('candidate-proof',1)
                assert lease.run_id == run
                await kernel.runtime.execute(lease)
                return run
            task_run = await start('create_task',CREATE)
            from agentogami.hosts.task_schema import tasks
            async with kernel.host.engine.connect() as conn:
                task = (await conn.execute(select(tasks).where(tasks.c.client_id==harness.client_id))).mappings().one()
            # Existing build fixture: native candidate publication below still
            # requires its own real admitted tool action and current owner/task.
            from agentogami.testing.quality_build import commit_build
            store = await commit_build(kernel,products,harness.principal,wid,task_run,profile='act')
            args = dict(workspace_id=wid,task=task['task_id'],base=store.status(wid)['spec_ref'],parent=None,
                operations=[dict(kind='instructions',text='Ask for the order identifier before looking up an order.',
                    reason='The observed failure omitted the identifier.')])
            before = {str(path.relative_to(store._find(wid))):path.read_bytes()
                for path in store._find(wid).rglob('*') if path.is_file()}
            if exercise is not None:
                return await exercise(kernel,harness,products,store,wid,args,start,before)
            from agentogami.capabilities.quality.candidate_rows import candidates
            from agentogami.capabilities.quality.tables import drafts,versions
            if fixture is None:
                from agentogami.testing.quality import CASE
                await start('stage_quality_set',dict(workspace_id=wid,draft_id='protected-oracle',expected_revision=None,
                    payload={'cases':[{**CASE,'expected':{'answer':'ORACLE_EXPECTED_MUST_STAY_PRIVATE'}}],'settings':{}}))
            async with kernel.host.engine.connect() as conn:
                oracle = {table.name:[dict(item) for item in (await conn.execute(select(table).where(table.c.workspace_id==wid))).mappings()]
                    for table in (drafts,versions)}
            calls, witnessed, actions = [], [], []
            if fixture is not None:
                service = kernel.composer._quality.candidates
                original_publish = service.publish
                async def lose(binding,action):
                    assert any(item[4].prepared==action.prepared and item[4].idempotency_key==action.idempotency_key
                        for item in redemptions), 'candidate send lacks its exact redeemed dispatch token'
                    calls.append('send')
                    actions.append(action)
                    result = await original_publish(binding,action)
                    async with kernel.host.engine.connect() as conn:
                        snapshot = dict((await conn.execute(select(candidates).where(candidates.c.workspace_id==wid))).mappings().one())
                    if not witnessed:
                        witnessed.append(snapshot)
                        if cancel:
                            async with open_kernel(kernel.host,kernel.client,http_client=kernel.http_client,
                                    clock=harness.clock,products=products) as remote:
                                await remote.runtime.cancel(action.prepared.call_key[0],harness.principal)
                        from agentogami.testing.fakes.connector import ResponseLost
                        raise ResponseLost('candidate reply lost after independently witnessed COMMIT')
                    assert snapshot==witnessed[0]
                    return result
                patch.setattr(service,'publish',lose)
            candidate_run = await start('edit_candidate',args)
            async with kernel.host.engine.connect() as conn:
                rows = (await conn.execute(select(candidates).where(candidates.c.workspace_id==wid))).mappings().all()
                from agentogami.kernel.state import tables
                operations = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id==candidate_run))).mappings().all()
                messages = (await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id==candidate_run))).scalars().all()
            if len(rows)!=1:
                pytest.fail('candidate publication absent: '+json.dumps({'operations':[dict(item) for item in operations], 'messages':messages},default=str))
            row = rows[0]
            assert row['payload']['spec']['instructions'] == args['operations'][0]['text']
            assert row['payload']['request'] == args
            assert row['payload']['spec']['version'] != args['base']['version']
            assert 'ORACLE_EXPECTED_MUST_STAY_PRIVATE' not in json.dumps(dict(row))
            async with kernel.host.engine.connect() as conn:
                after_oracle = {table.name:[dict(item) for item in (await conn.execute(select(table).where(table.c.workspace_id==wid))).mappings()]
                    for table in (drafts,versions)}
            assert after_oracle==oracle
            assert {str(path.relative_to(store._find(wid))):path.read_bytes()
                for path in store._find(wid).rglob('*') if path.is_file()} == before
            if fixture is not None:
                assert dict(row)==witnessed[0]
                assert calls==(['send'] if cancel else ['send','send'])
                assert all(item.prepared==actions[0].prepared and item.idempotency_key==actions[0].idempotency_key for item in actions)
                [operation] = operations
                assert operation['status']==('unknown' if cancel else 'succeeded')
                async with kernel.host.engine.connect() as conn:
                    attempts=(await conn.execute(select(tables.outbox_events).where(tables.outbox_events.c.run_id==candidate_run,
                        tables.outbox_events.c.type=='operation.attempt'))).mappings().all()
                ids=tuple(item['attempt_id'] for item in attempts)
                assert len(set(ids))==len(calls)
                result=await kernel.runtime.result(candidate_run,harness.principal)
                from agentogami.testing.lost_response import ToolLostResponseEvidence,_PROOF_AUTHORITY,_proof_facts
                proof=ToolLostResponseEvidence(fixture.spec.effect.name,operation['status'],tuple(calls),1,ids,
                    candidate_run,result.status.value,cancel,composition,fixture)
                return replace(proof,_seal=(_PROOF_AUTHORITY,_proof_facts(proof)))
            return dict(row)
    async def scenario(kernel):
        if fixture is None:
            return await drive(kernel)
        from agentogami.hosts.quality_schema import quality_tables
        from agentogami.kernel.state.namespaces import NamespaceStore
        from agentogami.kernel.dispatch.namespaces import namespace_context
        from agentogami.testing.quality_fixture import QualityLostResponseFixture
        from agentogami.testing.task_fixture import TaskLostResponseFixture
        surface=kernel.composer._assembled_surface(kernel.spec_ref)
        assert surface.callbacks[fixture.spec.name] is fixture.callback
        bound=kernel.composer._quality.bind(surface.registry,kernel.spec_ref)
        store=bound.store(NamespaceStore('quality',quality_tables(),units=kernel.host.units,
            fence=bound.mutation_fence(),authority=namespace_context,_fence_reads=True))
        with ExitStack() as stack:
            for item in surface.fixtures:
                if type(item) is QualityLostResponseFixture:
                    stack.enter_context(fixture_setup(item, binding=bound) if item.spec.name=='edit_candidate' else fixture_setup(item, store=store))
                elif type(item) is TaskLostResponseFixture:
                    fence=kernel.composer._tasks.mutation_fence(surface.registry,kernel.composer._conditional_approval_defaults)
                    stack.enter_context(fixture_setup(item, units=kernel.host.units,fence=fence,
                        artifacts=kernel.host.artifacts,artifact_fence=kernel.runtime.fence))
            return await drive(kernel)
    return harness._drive(scenario)


def candidate_lost_response(composition,schema,fixture,*,cancel):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from agentogami.testing.lost_response import _checked_contributions
    with TemporaryDirectory(prefix='b0499-') as directory, pytest.MonkeyPatch.context() as patch:
        with _checked_contributions(composition) as redemptions:
            return native_candidates(schema,Path(directory),patch,composition=composition,fixture=fixture,
                redemptions=redemptions,cancel=cancel)
