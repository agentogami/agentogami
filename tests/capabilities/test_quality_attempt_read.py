"""Frozen pending journal reads only; synthetic storage rows grant no authority."""
from uuid import uuid4
import pytest
from sqlalchemy import update
from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.capabilities.quality.evaluation import AttemptClaim
from agentogami.capabilities.quality.tables import evaluation_attempts, evaluation_jobs
from agentogami.contracts import GuardViolation
from tests.capabilities.test_quality_evaluation_rows import claim, root
from tests.kernel.state.conftest import state_db


@pytest.mark.postgres
@pytest.mark.parametrize('damage', [None, 'revision', 'hash', 'session', 'request', 'job', 'owner'])
def test_quality_initial_attempt_reader_keeps_zero_to_one_revision_relation(state_db, damage):
    async def scenario(engine):
        proposed = claim()
        await root(engine, proposed)
        async with engine.begin() as conn:
            original = await rows.admit(conn, proposed)
        assert callable(getattr(rows, 'read_job', None)), 'starter lacks a validated scoped job reader'
        assert callable(getattr(rows, 'initial_attempt', None)), 'starter lacks a validated frozen attempt reader'
        async with engine.begin() as conn:
            job = await rows.read_job(conn, proposed.scope, original.evaluation_id)
            assert job == original and await rows.initial_attempt(conn, job) is None
            proposal = AttemptClaim(role='case',case_index=0,case_sha256=proposed.schedule[0],retry=0,
                session_id='eval_'+uuid4().hex,request_key='eval_'+uuid4().hex,
                allowance=proposed.request.case_limits)
            pending = await rows.reserve_initial_attempt(conn, original, proposal)
        async with engine.begin() as conn:
            current = await rows.read_job(conn, proposed.scope, original.evaluation_id)
            assert current.revision == 1 and pending.job_revision == 0
            assert await rows.initial_attempt(conn, current) == pending
        if damage is None:
            return
        async with engine.begin() as conn:
            if damage == 'revision':
                await conn.execute(update(evaluation_jobs).where(evaluation_jobs.c.evaluation_id == original.evaluation_id)
                    .values(revision=2))
            elif damage != 'owner':
                values = {'hash': {'claim_sha256':'f'*64}, 'session': {'session_id':'eval_'+uuid4().hex},
                    'request': {'request_key':'eval_'+uuid4().hex}, 'job': {'job_sha256':'f'*64}}[damage]
                await conn.execute(update(evaluation_attempts).where(evaluation_attempts.c.attempt_id == pending.attempt_id)
                    .values(**values))
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):
                selected = proposed.scope if damage != 'owner' else proposed.scope.model_copy(update={'subject_id':'foreign'})
                current = await rows.read_job(conn, selected, original.evaluation_id)
                await rows.initial_attempt(conn, current)
    state_db.run(scenario)
