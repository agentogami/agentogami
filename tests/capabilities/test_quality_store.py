"""04.95d/04.97 handshake: real scoped storage, no fabricated dispatch authority."""
from uuid import uuid4
import asyncio

import pytest

from agentogami.capabilities.quality.models import QualityScope, WorldReservation
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.testing.db import run_async
from tests.kernel.state.conftest import state_db
from agentogami.contracts import GuardViolation


SCOPE = QualityScope(client_id='c1',tenant_id='t1',workspace_id='ws1',subject_id='u1')


@pytest.fixture
def scope():
    return SCOPE.model_copy(update={'workspace_id':'ws-'+uuid4().hex})


def reservation():
    return WorldReservation(world_id=uuid4().hex,
        agent_spec_ref={'client_id':'c1','name':'agent','version':'1','spec_hash':'a'*64},
        run_id='run-1',generation=1,fixture_version_id='b'*64,fixture_sha256='b'*64,
        resource_name='quality_'+uuid4().hex)


@pytest.mark.postgres
def test_quality_world_reservation_is_durable_and_exact(state_db,scope):
    async def scenario(engine):
        calls = []
        async def authority(conn, scope):
            # Storage unit test uses a trusted host boundary, not an approval.
            calls.append(scope)
        store = QualityHostStore(engine,authorize=authority)
        proposed = reservation()
        first = await store.reserve_world(scope,proposed)
        assert first.phase == 'reserved' and first.revision == 0
        assert first.scope == scope
        again = await QualityHostStore(engine,authorize=authority).reserve_world(scope,proposed)
        assert again == first
        assert len(calls) >= 4, 'authority checked before work and before COMMIT'
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_data_isolated_between_clients(state_db,scope):
    async def scenario(engine):
        async def authority(conn, scope): pass
        store = QualityHostStore(engine,authorize=authority)
        original = await store.reserve_world(scope,reservation())
        for change in ({'client_id':'foreign'},{'tenant_id':'foreign'},
                       {'workspace_id':'foreign'},{'subject_id':'foreign'}):
            foreign = scope.model_copy(update=change)
            with pytest.raises(GuardViolation):
                await store.unfinished_worlds(foreign)
            with pytest.raises(GuardViolation):
                await store.compare_world(foreign,original,'cleanup_pending')
        assert await store.unfinished_worlds(scope) == (original,)
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_world_cleanup_races_late_ready_without_resurrection(state_db,scope):
    async def scenario(engine):
        async def authority(conn, scope): pass
        store = QualityHostStore(engine,authorize=authority)
        original = await store.reserve_world(scope,reservation())
        cleaned = await store.compare_world(scope,original,'cleanup_pending')
        assert cleaned.phase == 'cleanup_pending'
        assert await store.compare_world(scope,original,'ready') is None
        one,two = await asyncio.gather(store.compare_world(scope,cleaned,'dropped'),
                                       store.compare_world(scope,cleaned,'dropped'))
        assert (one is None) != (two is None)
        assert await store.unfinished_worlds(scope) == ()
        assert (await store.reserve_world(scope,WorldReservation.model_validate(
            original.model_dump(exclude={'scope','revision','phase'})))).phase == 'dropped'
        with pytest.raises(GuardViolation):
            await store.compare_world(scope,one or two,'ready')
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_world_cas_binds_every_immutable_identity(state_db,scope):
    async def scenario(engine):
        async def authority(conn, scope): pass
        store = QualityHostStore(engine,authorize=authority)
        original = await store.reserve_world(scope,reservation())
        for key,value in {'run_id':'foreign','generation':9,'fixture_sha256':'c'*64,
                          'fixture_version_id':'c'*64,'resource_name':'quality_'+'0'*32,
                          'agent_spec_ref':original.agent_spec_ref.model_copy(update={'name':'foreign'})}.items():
            assert await store.compare_world(scope,original.model_copy(update={key:value}),'ready') is None
        assert await store.unfinished_worlds(scope) == (original,)
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_fixture_reader_pins_scope_hash_state_and_projection(state_db,scope):
    """Storage-reader contract only; seeded rows are NOT human-approval evidence."""
    from sqlalchemy import insert, update
    from agentogami.capabilities.quality.tables import versions
    from agentogami.capabilities.quality.models import digest
    from tests.capabilities.test_quality_sets import FIXTURE
    async def scenario(engine):
        async def authority(conn, bound): pass
        store = QualityHostStore(engine,authorize=authority)
        await store.reserve_world(scope,reservation())
        version = digest(FIXTURE)
        key = digest([scope.workspace_id,'fixture',version])
        async with engine.begin() as conn:
            await conn.execute(insert(versions).values(client_id=scope.client_id,tenant_id=scope.tenant_id,
                workspace_id=scope.workspace_id,version_key=key,version_id=version,revision=0,
                kind='fixture',payload=FIXTURE,sha256=version,approval_id='reader-test-only',
                op_id='reader-test-only',state='approved'))
        projection = await store.approved_fixture(scope,version,version)
        assert projection.scope==scope and projection.sha256==version
        assert projection.payload.sample_rows['orders'][0]['id']==1
        for foreign in (scope.model_copy(update={'client_id':'other'}),
                        scope.model_copy(update={'workspace_id':'other'})):
            with pytest.raises(GuardViolation):
                await store.approved_fixture(foreign,version,version)
        with pytest.raises(GuardViolation):
            await store.approved_fixture(scope,version,'f'*64)
        for values in ({'payload':{**FIXTURE,'expected':{'answer':'oracle'}}},
                       {'payload':FIXTURE,'state':'quarantined'}):
            async with engine.begin() as conn:
                await conn.execute(update(versions).where(versions.c.version_key==key).values(**values))
            with pytest.raises(GuardViolation):
                await store.approved_fixture(scope,version,version)
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_host_authority_loss_at_commit_rolls_back_world(state_db,scope):
    async def scenario(engine):
        calls = []
        async def authority(conn, scope):
            calls.append(scope)
            if len(calls)==2:
                raise GuardViolation('owner revoked')
        store = QualityHostStore(engine,authorize=authority)
        proposed = reservation()
        with pytest.raises(GuardViolation,match='owner revoked'):
            await store.reserve_world(scope,proposed)
        from sqlalchemy import select
        from agentogami.capabilities.quality.tables import worlds
        async with engine.connect() as conn:
            assert not (await conn.execute(select(worlds).where(worlds.c.world_id==proposed.world_id))).all()
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_erasure_drops_payloads_retains_creation_fence_and_exact_revision(state_db,scope):
    from sqlalchemy import insert,select
    from agentogami.capabilities.quality.tables import candidates,drafts,versions,worlds,workspaces
    async def scenario(engine):
        async def authority(conn,bound): pass  # storage contract, not lifecycle authority evidence
        store = QualityHostStore(engine,authorize=authority)
        world = await store.reserve_world(scope,reservation())
        other_scope = scope.model_copy(update={'client_id':'other'})
        other_world = await store.reserve_world(other_scope,reservation().model_copy(update={
            'agent_spec_ref':reservation().agent_spec_ref.model_copy(update={'client_id':'other'})}))
        async with engine.begin() as conn:
            for target in (scope,other_scope):
                await conn.execute(insert(drafts).values(client_id=target.client_id,tenant_id=target.tenant_id,
                    workspace_id=target.workspace_id,draft_key='private',draft_id='private',revision=0,
                    payload={'private':'erase me'},sha256='a'*64,state='draft'))
                await conn.execute(insert(versions).values(client_id=target.client_id,tenant_id=target.tenant_id,
                    workspace_id=target.workspace_id,version_key='private',version_id='a'*64,revision=0,
                    kind='case',payload={'private':'erase this oracle too'},sha256='a'*64,
                    approval_id='erasure-storage-test-only',op_id='erasure-storage-test-only',state='approved'))
                for name,parent in (('root',None),('child','root')):  # one parent chain per scope
                    await conn.execute(insert(candidates).values(client_id=target.client_id,tenant_id=target.tenant_id,
                        workspace_id=target.workspace_id,candidate_id=name,parent_id=parent,op_id='op-'+name+target.client_id,
                        idempotency_key='key-'+name+target.client_id,payload={'private':'erase candidate spec'},sha256='a'*64))
        assert await store.workspace_revision(scope)==0
        assert await store.begin_deletion(scope,expected_revision=7) is None
        assert await store.begin_deletion(scope,expected_revision=0)==1
        assert await store.begin_deletion(scope,expected_revision=0)==1
        with pytest.raises(GuardViolation):
            await store.reserve_world(scope,reservation())
        with pytest.raises(GuardViolation):
            await store.purge_payloads(scope,expected_revision=1)
        with pytest.raises(GuardViolation):
            await store.purge_payloads(scope.model_copy(update={'subject_id':'foreign'}),expected_revision=1)
        pending = await store.compare_world(scope,world,'cleanup_pending')
        await store.compare_world(scope,pending,'dropped')
        assert await store.purge_payloads(scope,expected_revision=0) is None
        assert await store.purge_payloads(scope,expected_revision=1)==2
        assert await store.purge_payloads(scope,expected_revision=1)==2
        with pytest.raises(GuardViolation):
            await store.reserve_world(scope,reservation())
        assert await store.unfinished_worlds(other_scope)==(other_world,)
        async with engine.connect() as conn:
            for table in (candidates,drafts,versions,worlds):
                assert not (await conn.execute(select(table).where(table.c.client_id==scope.client_id,
                    table.c.tenant_id==scope.tenant_id,table.c.workspace_id==scope.workspace_id))).all()
            root = (await conn.execute(select(workspaces).where(workspaces.c.client_id==scope.client_id,
                workspaces.c.workspace_id==scope.workspace_id))).mappings().one()
            assert root['state']=='deleting' and root['revision']==2
            assert (await conn.execute(select(drafts).where(drafts.c.client_id=='other',
                drafts.c.workspace_id==scope.workspace_id))).one()
            assert len((await conn.execute(select(candidates).where(candidates.c.client_id=='other'))).all())==2
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_deleting_root_blocks_create_admitted_before_cleanup(state_db,scope):
    async def scenario(engine):
        async def authority(conn,bound): pass
        store=QualityHostStore(engine,authorize=authority)
        initial=await store.reserve_world(scope,reservation())
        pending=await store.compare_world(scope,initial,'cleanup_pending')
        await store.compare_world(scope,pending,'dropped')
        admitted,release=asyncio.Event(),asyncio.Event()
        async def delayed_authority(conn,bound):
            admitted.set()
            await release.wait()
        late=QualityHostStore(engine,authorize=delayed_authority)
        creating=asyncio.create_task(late.reserve_world(scope,reservation()))
        await admitted.wait()
        assert await store.begin_deletion(scope,expected_revision=0)==1
        assert await store.purge_payloads(scope,expected_revision=1)==2
        release.set()
        with pytest.raises(GuardViolation,match='quality workspace is unavailable'):
            await creating
        assert await store.unfinished_worlds(scope)==()
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_world_cleanup_cursor_visits_later_scoped_reservations(state_db,scope):
    async def scenario(engine):
        async def authority(conn,bound): pass
        store=QualityHostStore(engine,authorize=authority)
        expected=[]
        for index in (3,1,2):
            expected.append(await store.reserve_world(scope,reservation().model_copy(update={'world_id':str(index)})))
        observed=[]
        cursor=None
        while True:
            page=await store.unfinished_worlds(scope,limit=1,after_world_id=cursor)
            if not page: break
            observed.extend(page)
            cursor=page[-1].world_id
        assert observed==sorted(expected,key=lambda row:row.world_id)
        with pytest.raises(GuardViolation):
            await store.unfinished_worlds(scope.model_copy(update={'subject_id':'foreign'}),after_world_id='1')
        with pytest.raises(ValueError):
            await store.unfinished_worlds(scope,after_world_id='x'*129)
    state_db.run(scenario)


@pytest.mark.postgres
def test_quality_payload_purge_refuses_while_a_feedback_row_of_the_workspace_remains(state_db,scope):
    """05.55: feedback is erased by its custodian (census, frozen manifest, purge after COMMIT), never by this purge. The
    payload purge refuses, deleting nothing, while any feedback row of the workspace is left, and in the replay branch too."""
    from sqlalchemy import delete,insert,select
    from agentogami.capabilities.quality.tables import drafts,feedback
    async def scenario(engine):
        async def authority(conn,bound): pass
        store = QualityHostStore(engine,authorize=authority)
        await store.reserve_world(scope,reservation())
        other_scope = scope.model_copy(update={'workspace_id':'ws-other-'+uuid4().hex})
        await store.reserve_world(other_scope,reservation())
        async def feedback_row(target,key,**more):
            async with engine.begin() as conn:
                await conn.execute(insert(feedback).values(client_id=target.client_id,tenant_id=target.tenant_id,
                    feedback_id=key,run_id='run-'+key,spec_hash='a'*64,subject_id='u',giver_kind='end_user',rating='down',
                    comment='private words',workspace_id=target.workspace_id,workspace_owner_subject_id=target.subject_id,**more))
        await feedback_row(scope,'fb_mine'+uuid4().hex[:8])
        await feedback_row(other_scope,'fb_other'+uuid4().hex[:8])
        async with engine.begin() as conn:
            await conn.execute(insert(drafts).values(client_id=scope.client_id,tenant_id=scope.tenant_id,
                workspace_id=scope.workspace_id,draft_key='d',draft_id='d',revision=0,payload={'x':1},sha256='a'*64,state='draft'))
        assert await store.begin_deletion(scope,expected_revision=0)==1
        with pytest.raises(GuardViolation,match='custodian'):
            await store.purge_payloads(scope,expected_revision=1)
        async def counts():
            async with engine.connect() as conn:
                return {name:len((await conn.execute(select(table).where(table.c.client_id==scope.client_id,
                    table.c.tenant_id==scope.tenant_id,table.c.workspace_id==target))).all())
                    for name,table,target in (('feedback',feedback,scope.workspace_id),('drafts',drafts,scope.workspace_id),
                                               ('other_feedback',feedback,other_scope.workspace_id))}
        assert await counts()=={'feedback':1,'drafts':1,'other_feedback':1}, 'a refused purge deleted nothing, and not another workspace\'s'
        # The custodian erased the rows (here: by hand, after its frozen manifest): the purge now goes through.
        async with engine.begin() as conn:
            await conn.execute(delete(feedback).where(feedback.c.client_id==scope.client_id,
                feedback.c.workspace_id==scope.workspace_id))
        # Drop the open worlds first, as the purge demands.
        for world in await store.unfinished_worlds(scope):
            cleaning = await store.compare_world(scope,world,'cleanup_pending')
            await store.compare_world(scope,cleaning,'dropped')
        assert await store.purge_payloads(scope,expected_revision=1)==2
        # Replay: a feedback row written after the purge (a late write) makes the replay answer "not done", not success.
        await feedback_row(scope,'fb_late'+uuid4().hex[:8])
        assert await store.purge_payloads(scope,expected_revision=1) is None
    state_db.run(scenario)
