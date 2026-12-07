"""04.98 journal tests. Synthetic claims test storage, never human approval."""
import asyncio
from uuid import uuid4

import pytest

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.capabilities.quality.evaluation import EvaluationClaim
from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.contracts import GuardViolation
from tests.capabilities.test_quality_store import reservation
from tests.kernel.state.conftest import state_db


def claim():
    cap = dict(model_requests=20,tool_calls=20,active_time_s=100.0,policy_denials=2,spend=100)
    scope = QualityScope(client_id='c1',tenant_id='t1',workspace_id=uuid4().hex,subject_id='u1')
    return EvaluationClaim(scope=scope,request=dict(workspace_id=scope.workspace_id,task='task-1',
        set_version='a'*64,set_sha256='a'*64,fixture_version='b'*64,fixture_sha256='b'*64,
        agent_version=dict(client_id='c1',name='target',version='1',spec_hash='c'*64),
        total_limits=cap,case_limits=cap),op_id=uuid4().hex,idempotency_key=uuid4().hex,digest='d'*64,
        approval_id='approval-1',run_id='run-1',generation=1,task_revision=0,
        schedule=tuple(str(i)*64 for i in range(7)))


async def root(engine, item):
    async def authorize(conn, scope):
        pass
    # An inert world reservation creates the scoped root through its real writer.
    await QualityHostStore(engine,authorize=authorize).reserve_world(item.scope,reservation())


@pytest.mark.postgres
def test_evaluation_journal_concurrent_admission_freezes_one_identity(state_db):
    async def scenario(engine):
        proposed=claim()
        await root(engine,proposed)
        async def send():
            async with engine.begin() as conn:
                return await rows.admit(conn,proposed)
        one,two=await asyncio.gather(send(),send())
        assert one==two and one.claim==proposed and one.phase=='admitted'
        async with engine.begin() as conn:
            assert await rows.lookup(conn,proposed.scope,op_id=proposed.op_id,
                idempotency_key=proposed.idempotency_key,digest=proposed.digest)==one
    state_db.run(scenario)


@pytest.mark.postgres
def test_evaluation_journal_refuses_changed_pins_and_foreign_owner(state_db):
    async def scenario(engine):
        proposed=claim()
        await root(engine,proposed)
        async with engine.begin() as conn:
            await rows.admit(conn,proposed)
        changes=[{'digest':'e'*64},{'op_id':'foreign'},{'approval_id':'foreign'},
            {'request':proposed.request.model_copy(update={'set_sha256':'e'*64})},
            {'scope':proposed.scope.model_copy(update={'subject_id':'foreign'})}]
        for change in changes:
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation):
                    await rows.admit(conn,proposed.model_copy(update=change))
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):
                await rows.lookup(conn,proposed.scope.model_copy(update={'subject_id':'foreign'}),
                    op_id=proposed.op_id,idempotency_key=proposed.idempotency_key,digest=proposed.digest)
    state_db.run(scenario)


@pytest.mark.postgres
def test_evaluation_journal_rollback_remains_absent_and_allows_authorized_retry(state_db):
    async def scenario(engine):
        proposed=claim()
        await root(engine,proposed)
        with pytest.raises(RuntimeError,match='before commit'):
            async with engine.begin() as conn:
                await rows.admit(conn,proposed)
                raise RuntimeError('before commit')
        async with engine.begin() as conn:
            assert await rows.lookup(conn,proposed.scope,op_id=proposed.op_id,
                idempotency_key=proposed.idempotency_key,digest=proposed.digest) is None
        async with engine.begin() as conn:
            assert (await rows.admit(conn,proposed)).claim==proposed
    state_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('role',['case','judge'])
def test_eval_pending_claim_pins_session_request_and_allowance_before_launch(state_db,role):
    from agentogami.capabilities.quality.evaluation import AttemptClaim
    async def scenario(engine):
        proposed=claim()
        await root(engine,proposed)
        async with engine.begin() as conn:
            job=await rows.admit(conn,proposed)
        attempt=AttemptClaim(role=role,case_index=0,case_sha256=proposed.schedule[0],retry=0,
            session_id='eval_'+uuid4().hex,request_key='eval_'+uuid4().hex,allowance=proposed.request.case_limits)
        if role=='judge':
            # 98-J carry (98-D): a judge can never be a job's first attempt; nothing is reserved.
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation,match='never a judge'):
                    await rows.reserve_initial_attempt(conn,job,attempt)
            async with engine.begin() as conn:
                assert await rows.initial_attempt(conn,job) is None  # no reservation, job revision still 0
            return
        async def reserve():
            async with engine.begin() as conn:
                return await rows.reserve_initial_attempt(conn,job,attempt)
        first,again=await asyncio.gather(reserve(),reserve())
        assert first==again and first.claim==attempt and first.phase=='pending'
        assert first.evaluation_id==job.evaluation_id
        for change in ({'session_id':'eval_'+uuid4().hex},{'request_key':'eval_'+uuid4().hex},
                       {'case_index':1,'case_sha256':proposed.schedule[1]},{'retry':1},
                       {'case_sha256':'f'*64},
                       {'allowance':attempt.allowance.model_copy(update={'spend':101})}):
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation):
                    await rows.reserve_initial_attempt(conn,job,attempt.model_copy(update=change))
        for field in ('client_id','tenant_id','workspace_id','subject_id'):
            foreign=proposed.model_copy(update={'scope':proposed.scope.model_copy(update={field:'foreign'})})
            async with engine.begin() as conn:
                with pytest.raises(GuardViolation):
                    await rows.reserve_initial_attempt(conn,job.model_copy(update={'claim':foreign}),attempt)
    state_db.run(scenario)
