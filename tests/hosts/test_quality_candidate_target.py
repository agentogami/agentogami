"""04.99 / 99-E: an evaluation can pin a stored candidate, and admission refuses a target no starter can run.

Real approved design, real committed build, a real `edit_candidate` publication, a real approved
`eval_run`; the provider is the only fake. The live committed build never changes.
"""
import httpx
import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _who  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_starter import SOURCE_OBJECTIVE, _fixture, _published
from agentogami.capabilities.quality.candidate_rows import candidates
from agentogami.capabilities.quality.tables import evaluation_jobs
from agentogami.capabilities.quality import evaluation_rows
from agentogami.contracts import SpecRef
from agentogami.hosts.task_schema import tasks
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

CANDIDATE_TEXT = 'CANDIDATE_INSTRUCTIONS_ONLY: reply Ready.'


async def _candidate_ref(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        rows = (await conn.execute(select(candidates).where(candidates.c.workspace_id == wid))).mappings().all()
    [row] = rows
    spec = row['payload']['spec']
    return SpecRef(client_id=row['client_id'], name=spec['name'], version=spec['version'],
                   spec_hash=row['payload']['spec_hash']).model_dump(mode='json')


def _steps(text=CANDIDATE_TEXT):
    def build(shared, products, wid):
        async def edit(_):
            kernel = shared['kernel']
            async with kernel.host.engine.connect() as conn:
                # the source task the scripted brain created (the build also makes its own improvement task)
                task = (await conn.execute(select(tasks).where(
                    tasks.c.client_id == kernel.spec_ref.client_id, tasks.c.objective == SOURCE_OBJECTIVE))).mappings().one()
            return ToolCall('edit_candidate', dict(workspace_id=wid, task=task['task_id'],
                base=products.store().status(wid)['spec_ref'], parent=None,
                operations=[dict(kind='instructions', text=text, reason='The observed failure needs it.')]))
        return [edit, Text('Edited')]
    return build


async def _live_bytes(products, wid):
    store = products.store()
    return {str(path.relative_to(store._find(wid))): path.read_bytes()
            for path in store._find(wid).rglob('*') if path.is_file()}


@pytest.mark.postgres
def test_candidate_target_evaluates_the_candidate_and_leaves_the_live_build_unchanged(
        brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client,
        before_eval=_steps(), agent=_candidate_ref,
        task_tools=('eval_run', 'edit_candidate'))
    target_model = CensusTransport('anthropic', [Text('Ready')])
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid, extra=(('candidate', False),))
            committed = products.store().status(wid)['spec_ref']
            live = await _live_bytes(products, wid)
            ref = job.claim.request.agent_version
            assert ref.model_dump(mode='json') != committed and ref.spec_hash != committed['spec_hash']
            from agentogami.hosts.quality_starter import QualityCaseStarter
            async with httpx.AsyncClient(transport=target_model) as http:
                starter = QualityCaseStarter(kernel, job, products=products)
                async with starter.open(http_client=http) as case:
                    assert case.target_spec.instructions == CANDIDATE_TEXT
                    run_id = await case.start()
                    evidence = await case.execute()
                    assert evidence.result.run_id == run_id and evidence.result.output == 'Ready'
            body = target_model.requests[0].body.decode()
            assert CANDIDATE_TEXT in body and 'Answer the supplied case.' not in body
            from agentogami.kernel.state import tables
            async with kernel.host.engine.connect() as conn:
                run = (await conn.execute(select(tables.runs.c.spec_hash).where(
                    tables.runs.c.run_id == run_id))).scalar_one()
            assert run == ref.spec_hash
            assert products.store().status(wid)['spec_ref'] == committed
            assert await _live_bytes(products, wid) == live
    run_async(scenario())


@pytest.mark.postgres
def test_candidate_from_an_older_build_is_not_evaluable(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client,
        before_eval=_steps(), agent=_candidate_ref, task_tools=('eval_run', 'edit_candidate'))
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid, extra=(('candidate', False),))
            ref = job.claim.request.agent_version
            build_ref = SpecRef.model_validate(products.store().status(wid)['spec_ref'])
            from agentogami.hosts.committed_build import read_committed_build
            from agentogami.hosts.quality_target import candidate_of, proof_of
            from agentogami.contracts import GuardViolation
            principal = _who(kernel.spec_ref.client_id)
            store = products.owned(principal, wid)
            _, _, manifest = read_committed_build(store, wid, principal, store.status(wid),
                client_root=kernel.client.root)
            async with kernel.host.engine.connect() as conn:
                found = await candidate_of(conn, job.claim.scope, ref, build_ref, proof_of(manifest))
                assert found is not None and found.spec.instructions == CANDIDATE_TEXT
                assert await candidate_of(conn, job.claim.scope, ref, build_ref, 'f' * 64) is None
                other = build_ref.model_copy(update={'version': 'a-newer-build'})
                assert await candidate_of(conn, job.claim.scope, ref, other, proof_of(manifest)) is None
                foreign = job.claim.scope.model_copy(update={'workspace_id': 'ws-foreign'})
                assert await candidate_of(conn, foreign, ref, build_ref, proof_of(manifest)) is None
            # A starter whose committed build moved on must not run the old candidate.
            from agentogami.hosts.quality_starter import QualityCaseStarter
            starter = QualityCaseStarter(kernel, job, products=products)
            real = starter._build
            starter._build = lambda who: (*real(who)[:2], 'e' * 64)
            with pytest.raises(GuardViolation, match='committed target changed'):
                async with starter.open(http_client=httpx.AsyncClient(transport=CensusTransport('anthropic', []))):
                    pass
    run_async(scenario())



@pytest.mark.postgres
@pytest.mark.parametrize('attack', ['unknown_hash', 'committed_name_other_version', 'registered_but_not_the_build'])
def test_admission_refuses_a_target_no_starter_can_run(brain_api_db, brain_client, tmp_path, attack):
    """C5: a human-approved eval_run for a version that is neither the committed build nor its candidate
    would create a job that can never run. It is refused, and no job exists."""
    async def agent(kernel, wid):
        committed = products.store().status(wid)['spec_ref']
        if attack == 'registered_but_not_the_build':
            return kernel.spec_ref.model_dump(mode='json')   # a registered snapshot, but no starter can run it
        return {**committed, 'spec_hash': 'f' * 64} if attack == 'unknown_hash' else {
            **committed, 'version': 'not-the-committed-build'}
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client, agent=agent)
    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            with pytest.raises(Exception):
                await _published(api, kernel, wid)
            async with kernel.host.engine.connect() as conn:
                assert not (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == wid))).all()
                from agentogami.kernel.state import tables
                ops = (await conn.execute(select(tables.operations.c.tool, tables.operations.c.status).where(
                    tables.operations.c.client_id == kernel.spec_ref.client_id))).all()
            assert [row.status for row in ops if row.tool == 'eval_run'] not in ([], ['succeeded'])
    run_async(scenario())
