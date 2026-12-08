"""04.90 deterministic gates through real task/file/verification dispatch."""
from dataclasses import replace
import hashlib
import json
from uuid import uuid4

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec, RunStatus, VerificationStatus
from agentogami.testing import tasks
from agentogami.testing.reference.harness import ReferenceKernel


async def independent_run(harness,kernel,script,session):
    """A second real worker task must not inherit the first SDK tool frontier."""
    import asyncio
    from contextvars import Context
    async def worker():
        run = await tasks.admit(harness,kernel,script,session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,run)
        return run
    return await Context().run(asyncio.create_task,worker())


def client():
    original = tasks.fixture_client()
    raw = original.spec.model_dump(mode='json')
    raw['capabilities']['ver'] = {'idempotency_window_s': 600.0}
    return replace(original, spec=AgentSpec.model_validate(raw))


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['artifact', 'missing-artifact', 'old-revision', 'prose', 'empty','check','eval'])
def test_gates_set_verification_status(pg_schema, case):
    harness = ReferenceKernel(pg_schema, client=client(), catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes': frozenset({'tasks.read', 'tasks.write'})})
    async def scenario(kernel):
        session = 'verification-'+uuid4().hex
        criteria = [json.dumps({'gate':'artifact','path':'report.txt','sha256':hashlib.sha256(b'report\n').hexdigest()},
                               sort_keys=True,separators=(',',':'))]
        if case == 'prose': criteria = ['I ran the tests; everything passed.']
        if case == 'empty': criteria = []
        if case in {'check','eval'}: criteria = ['{"gate":"'+case+'"}']
        create = {**tasks.CREATE, 'done_criteria': criteria}
        created = await tasks.admit(harness,kernel,(('create_task',create),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,created)
        data = await tasks.rows(kernel,harness)
        assert len(data['tasks']) == 1
        task_id = data['tasks'][0]['task_id']
        if case != 'missing-artifact':
            written = await tasks.admit(harness,kernel,(('ws_write',{'task':task_id,'path':'report.txt','content':'report\n'}),),
                                        session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,written)
            assert (await kernel.runtime.result(written,harness.principal)).status is RunStatus.COMPLETED
        checked = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,checked)
        result = await kernel.runtime.result(checked,harness.principal)
        expected = (VerificationStatus.UNVERIFIED if case in {'prose','empty','check','eval'} else
                    VerificationStatus.FAILED if case == 'missing-artifact' else VerificationStatus.PASSED)
        assert result.status is RunStatus.COMPLETED
        assert result.verification_status is expected, 'verification must derive from real current task evidence'
        if case=='artifact':
            from agentogami.contracts import NotFound
            reader = kernel.composer._assembled_surface(kernel.spec_ref).parts['ver'].verifier
            assert await reader.status(checked,harness.principal) is VerificationStatus.PASSED
            for update in ({'client_id':'other-client'},{'tenant_id':'other-tenant'},{'subject_id':'other-owner'}):
                with pytest.raises(NotFound):
                    await reader.status(checked,harness.principal.model_copy(update=update))
        assert (await tasks.rows(kernel,harness))['tasks'][0]['state'] == 'open', 'verification never writes task state'
        if case == 'old-revision':
            rewritten = await tasks.admit(harness,kernel,(
                ('ws_read',{'task':task_id,'path':'report.txt'}),
                ('ws_write',{'task':task_id,'path':'report.txt','content':'report\n',
                             'base_hash':hashlib.sha256(b'report\n').hexdigest()})),session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,rewritten)
            assert (await kernel.runtime.result(checked,harness.principal)).verification_status is VerificationStatus.UNVERIFIED
        return checked
    harness._drive(scenario)


@pytest.mark.postgres
def test_verification_same_run_replaces_stale_receipts_after_fix(pg_schema):
    from sqlalchemy import select
    from agentogami.hosts.verification_schema import results
    harness = ReferenceKernel(pg_schema,client=client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        run = await tasks.admit(harness,kernel,(
            ('verify_task',{'task':task_id}),
            ('ws_read',{'task':task_id,'path':'report.txt'}),
            ('ws_write',{'task':task_id,'path':'report.txt','content':'broken\n',
                         'base_hash':hashlib.sha256(b'report\n').hexdigest()}),
            ('verify_task',{'task':task_id}),
            ('ws_read',{'task':task_id,'path':'report.txt'}),
            ('ws_write',{'task':task_id,'path':'report.txt','content':'report\n',
                         'base_hash':hashlib.sha256(b'broken\n').hexdigest()}),
            ('verify_task',{'task':task_id})),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,run)
        result = await kernel.runtime.result(run,harness.principal)
        assert result.status is RunStatus.COMPLETED
        assert result.verification_status is VerificationStatus.PASSED
        async with kernel.host.engine.connect() as conn:
            history = (await conn.execute(select(results).where(results.c.task_id==task_id)
                .order_by(results.c.files_revision))).mappings().all()
        assert [row['result'] for row in history]==['passed','failed','passed']
        assert [row['files_revision'] for row in history]==[1,2,3]
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('change',['file','criteria','membership'])
def test_verification_publication_rechecks_current_task(pg_schema,monkeypatch,change):
    from sqlalchemy import select,update
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.task_schema import tasks as task_table
    from agentogami.hosts.verification_schema import results
    harness = ReferenceKernel(pg_schema,client=client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        task = (await tasks.rows(kernel,harness))['tasks'][0]
        raw = kernel.composer._verification.artifacts
        original = raw.open
        changed = []
        async def race(ref):
            data = await original(ref)
            if not changed:
                changed.append(True)
                if change=='membership':
                    # External administrator revocation is a negative fault;
                    # no success/evidence row is seeded.
                    async with kernel.host.engine.begin() as conn:
                        await conn.execute(update(task_table).where(task_table.c.task_id==task_id,
                            task_table.c.client_id==harness.client_id).values(owner_subject_id='other',members=[]))
                else:
                    script = (('ws_write',{'task':task_id,'path':'raced.txt','content':'edit'}),) if change=='file' else (
                        ('attach_task',{'task':task_id,'session':session+'-writer'}),
                        ('revise_task',{'task':task_id,'expected_revision':0,'done_criteria':['new criterion'],
                            'reason':'revise the requested report','source_message':task['source_message']}),)
                    written = await independent_run(harness,kernel,script,session+'-writer')
                    assert (await kernel.runtime.result(written,harness.principal)).status is RunStatus.COMPLETED
                    if change=='criteria':
                        assert (await tasks.rows(kernel,harness))['tasks'][0]['done_criteria']==['new criterion']
            return data
        monkeypatch.setattr(raw,'open',race)
        checked = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        with pytest.raises(GuardViolation):
            await tasks.execute(harness,kernel,checked)
        assert changed
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(results).where(results.c.task_id==task_id))).all()
        assert (await kernel.runtime.result(checked,harness.principal)).verification_status is VerificationStatus.UNVERIFIED
    harness._drive(scenario)


async def report_task(harness,kernel):
    session = 'verification-'+uuid4().hex
    criterion = json.dumps({'gate':'artifact','path':'report.txt','sha256':hashlib.sha256(b'report\n').hexdigest()},
                           sort_keys=True,separators=(',',':'))
    created = await tasks.admit(harness,kernel,(('create_task',{**tasks.CREATE,'done_criteria':[criterion]}),),
                                session=session,key=uuid4().hex)
    await tasks.execute(harness,kernel,created)
    task_id = next(row['task_id'] for row in (await tasks.rows(kernel,harness))['tasks']
                   if row['source_message']['run_id']==created)
    written = await tasks.admit(harness,kernel,(('ws_write',{'task':task_id,'path':'report.txt','content':'report\n'}),),
                                session=session,key=uuid4().hex)
    await tasks.execute(harness,kernel,written)
    return session,task_id


@pytest.mark.postgres
def test_verification_replay_in_another_run_reads_original_current_receipt(pg_schema):
    from sqlalchemy import select
    from agentogami.hosts.verification_schema import results
    harness = ReferenceKernel(pg_schema,client=client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        runs = []
        for _ in range(2):
            run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
            await tasks.execute(harness,kernel,run)
            runs.append(run)
        async with kernel.host.engine.connect() as conn:
            assert len((await conn.execute(select(results).where(results.c.task_id==task_id))).all()) == 1
        for run in runs:
            assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
    harness._drive(scenario)


@pytest.mark.postgres
def test_verification_never_replays_a_pass_for_a_missing_current_artifact(pg_schema,monkeypatch):
    """04.92 follow-up: the missing artifact is new evidence, so it gets its own FAILED result (the key holds the
    evidence digest) and the earlier passing row stays immutable; a stale pass is never returned."""
    from sqlalchemy import select
    from agentogami.contracts import ArtifactMissing
    from agentogami.hosts.verification_schema import results
    harness = ReferenceKernel(pg_schema,client=client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        checked = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,checked)
        assert (await kernel.runtime.result(checked,harness.principal)).verification_status is VerificationStatus.PASSED
        async def missing(ref):
            raise ArtifactMissing(ref.name, 'missing')
        monkeypatch.setattr(kernel.composer._verification.artifacts,'open',missing)
        replay = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        await tasks.execute(harness,kernel,replay)
        assert (await kernel.runtime.result(replay,harness.principal)).verification_status is VerificationStatus.FAILED
        async with kernel.host.engine.connect() as conn:
            saved = (await conn.execute(select(results).where(results.c.task_id==task_id))).mappings().all()
        assert sorted(row['result'] for row in saved)==['failed','passed']
    harness._drive(scenario)


@pytest.mark.postgres
def test_verification_lease_expiring_during_final_evidence_read_publishes_nothing(pg_schema,monkeypatch):
    from sqlalchemy import select
    from agentogami.contracts import StaleGeneration
    from agentogami.hosts.verification_schema import results
    harness = ReferenceKernel(pg_schema,client=client(),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        raw = kernel.composer._verification.artifacts
        original = raw.open
        calls = []
        async def expire(ref):
            data = await original(ref)
            calls.append(ref)
            if len(calls)==2:
                harness.clock.advance(31)
            return data
        monkeypatch.setattr(raw,'open',expire)
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        with pytest.raises(StaleGeneration):
            await tasks.execute(harness,kernel,run)
        assert len(calls)>=2
        async with kernel.host.engine.connect() as conn:
            assert not (await conn.execute(select(results).where(results.c.task_id==task_id))).all(), 'expired lease published a verification result'
    harness._drive(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('mode,attack',[
    ('once',None),('once','revoked'),('once','missing'),('once','binding'),
    ('once','reviewer'),('session',None),('session','ended')])
def test_verification_publication_validates_current_policy_approval(pg_schema,monkeypatch,mode,attack):
    from sqlalchemy import delete,select,update
    from agentogami.contracts import GuardViolation,NotFound,PolicyApprovalSpec
    from agentogami.hosts.verification_schema import results
    from agentogami.hosts.verification import VerificationService
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.kernel.state import tables
    original = client()
    policy = original.spec.policy.model_copy(update={'approvals':{
        'verify_task':PolicyApprovalSpec(reviewers={'role':'supervisor'})}})
    harness = ReferenceKernel(pg_schema,client=replace(original,
        spec=original.spec.model_copy(update={'policy':policy})),catalog=CATALOG)
    harness.principal = harness.principal.model_copy(update={'scopes':frozenset({'tasks.read','tasks.write'})})
    active,tampered = {},[]
    original_fence = VerificationService._publication_fence
    def publication_fence(service,registry):
        original = original_fence(service,registry)
        async def fence(uow,run_fence):
            action = authorized_action()
            if action is not None and action.prepared.call_key[0]==active.get('run') and not tampered:
                tampered.append(True)
                async with active['kernel'].host.engine.begin() as conn:
                    predicate = tables.approvals.c.approval_id==active['approval']
                    if attack=='missing':
                        await conn.execute(delete(tables.approvals).where(predicate))
                    elif attack=='revoked':
                        await conn.execute(update(tables.approvals).where(predicate).values(status='superseded'))
                    elif attack=='binding':
                        await conn.execute(update(tables.approvals).where(predicate).values(digest='0'*64))
                    elif attack=='reviewer':
                        await conn.execute(update(tables.approvals).where(predicate).values(decided_by='missing-reviewer'))
                    elif attack=='ended':
                        assert action.grant_id is not None, 'fault must target actual session-grant admission'
                        await conn.execute(update(tables.session_grants).where(
                            tables.session_grants.c.grant_id==action.grant_id).values(
                            ended_at=harness.clock(),end_reason='session_ended'))
            return await original(uow,run_fence)
        return fence
    monkeypatch.setattr(VerificationService,'_publication_fence',publication_fence)
    async def scenario(kernel):
        session,task_id = await report_task(harness,kernel)
        run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        [lease] = await kernel.runtime.claim('verification-approval',1)
        await kernel.runtime.execute(lease)
        async with kernel.host.engine.connect() as conn:
            approval = (await conn.execute(select(tables.approvals).where(
                tables.approvals.c.run_id==run))).mappings().one()
        assert approval['status']=='pending'
        declarations,_ = kernel.composer._assembled_tools(kernel.spec_ref)
        authority = kernel.composer._authority
        reviewer = await authority.current(harness.client_id,'t1','reviewer-1')
        decisions = ApprovalDecisions(kernel.host.units,authority,tools=declarations,
            clock=harness.clock,approvals_decided=kernel.runtime.approvals_decided)
        await decisions.decide(approval['approval_id'],reviewer.principal,
            'approve_for_session' if mode=='session' else 'approve',approval['revision'])
        if mode=='session':
            # The approved pending call consumes its once approval. A NEW call
            # in the same human session is what actually exercises the grant.
            [seed_lease] = await kernel.runtime.claim('verification-approval',1)
            await kernel.runtime.execute(seed_lease)
            assert (await kernel.runtime.result(run,harness.principal)).verification_status is VerificationStatus.PASSED
            run = await tasks.admit(harness,kernel,(('verify_task',{'task':task_id}),),session=session,key=uuid4().hex)
        async with kernel.host.engine.connect() as conn:
            before = [dict(row) for row in (await conn.execute(select(results).where(
                results.c.task_id==task_id))).mappings()]
        active.update(kernel=kernel,run=run,approval=approval['approval_id'])
        [lease] = await kernel.runtime.claim('verification-approval',1)
        if attack is None:
            await kernel.runtime.execute(lease)
            result = await kernel.runtime.result(run,harness.principal)
            assert result.status is RunStatus.COMPLETED
            assert result.verification_status is VerificationStatus.PASSED
        else:
            with pytest.raises((GuardViolation,NotFound)):
                await kernel.runtime.execute(lease)
        assert tampered, 'negative control must reach the admitted native publication'
        async with kernel.host.engine.connect() as conn:
            saved = (await conn.execute(select(results).where(results.c.task_id==task_id))).mappings().all()
        if attack is None:
            assert len(saved)==1
        else:
            assert [dict(row) for row in saved]==before, 'refused publication must preserve original rows exactly'
    harness._drive(scenario)
