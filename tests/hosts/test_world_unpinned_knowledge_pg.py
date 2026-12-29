"""Live round 3 (2026-11-18, uc06 on Haiku 5.5): a self-test that can never give a result was accepted silently.

The brain staged its test world with `knowledge_refs: []` for a build that reads 12 documents; the stage, the approval and the
self-test were all admitted, and every case that needed a document then ended inside the built agent's run with
`GuardViolation: test world knowledge index not pinned` (197 runs). The platform now refuses it where it is first knowable, by name,
with the refs to copy, and records the refusal:

1. `stage_quality_fixture` when the workspace already has a committed build that reads documents (hosts/quality.py `fixture_refusal`);
2. `approve_quality_fixture`, which always has a committed build (hosts/quality.py `pinned_documents`);
3. the self-test's own admission (hosts/quality_evaluation.py), which `eval_run` and the Quality tab's "Run the self-test again"
   share: a world approved before the rule, or by another way, still never starts a run that cannot answer, so no rerun spends money.

The documents the build reads are `hosts/knowledge_scope.required_world_refs`; its own behaviour is tested against real sources in
tests/hosts/test_world_unpinned_knowledge.py. Here it is replaced by a fixed answer (as tests/hosts/test_world_joins.py replaces
`agent_knowledge_refs`), so the three call sites run through the real kernel, approvals and admission. No model call.
"""
import json

import pytest
from sqlalchemy import func, select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_evaluation_route import PATH, _jobs, _owner, _post, _prepare, _route_runs
from test_quality_native import approve_card
from test_quality_starter import _fixture
from test_selftest_evicted import _script
from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore, chunk_rows
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.contracts import TenantScope
from agentogami.hosts import knowledge_scope
from agentogami.hosts.test_world_knowledge import knowledge_bytes_expression
from agentogami.kernel.gateway.embeddings import EmbeddingVector
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

REF = {'index_name': 'client-knowledge', 'source_id': 'leave-policy', 'content_sha256': 'a' * 64, 'chunk_count': 5,
       'byte_count': 21758}


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


@pytest.fixture
def build_reads(monkeypatch):
    """What the committed build reads, as `required_world_refs` answers: switched on and off by the test between steps."""
    state = {'refs': ()}

    async def required(connection, principal, workspace_id, manifest):
        return tuple(state['refs'])
    monkeypatch.setattr(knowledge_scope, 'required_world_refs', required)
    return state


def _shown(source):
    return json.dumps(_results(source)[-1])


async def _rows(kernel, table, wid):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(table).where(table.c.workspace_id == wid))).mappings().all()


async def _operations(kernel, tool):
    async with kernel.host.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(tables.operations.c.status, tables.operations.c.tool).where(
            tables.operations.c.tool == tool))).mappings()]


@pytest.mark.postgres
def test_staging_a_test_world_that_pins_nothing_for_a_build_that_reads_documents_is_refused_with_the_refs_to_copy(
        brain_api_db, brain_client, tmp_path, build_reads):
    """The earliest honest place: the build is committed, its documents are known, the staged world pins none. The refusal names
    the argument and carries the refs (copyable), nothing is saved, and the same payload with the refs is accepted."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings)[:-2])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _prepare(api, kernel, wid, 'u-build')
            for name in ('set-draft', 'set-publish'):
                await _turn(api, kernel, wid, 'u-' + name)
            build_reads['refs'] = (REF,)
            await _turn(api, kernel, wid, 'u-fixture-draft')
            shown = _shown(source)
            assert 'quality fixture pins no documents' in shown and 'knowledge_refs' in shown, shown
            assert 'get_sample_world' in shown and 'leave-policy' in shown and '"chunk_count":5' in shown.replace('\\', ''), shown   # The refusal is inside {error, code}
            assert not [row for row in await _rows(kernel, drafts, wid) if row['draft_key'] and row['payload'].get('schema')], \
                'a refused stage saved a draft'
            refused = [row for row in await _operations(kernel, 'stage_quality_fixture')]
            assert refused and all(row['status'] != 'succeeded' for row in refused), refused   # recorded, and no effect
    run_async(scenario())


@pytest.mark.postgres
def test_approving_a_test_world_that_pins_nothing_for_a_build_that_reads_documents_is_refused_and_publishes_nothing(
        brain_api_db, brain_client, tmp_path, build_reads):
    """A world staged before the build (nothing known then) still cannot be approved once the build reads documents: the approval
    always has a committed build. Plant: remove the check and the empty world is published."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings)[:-2])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _prepare(api, kernel, wid, 'a-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft'):
                await _turn(api, kernel, wid, 'a-' + name)
            assert len(await _rows(kernel, drafts, wid)) >= 2
            build_reads['refs'] = (REF,)
            await _turn(api, kernel, wid, 'a-fixture-publish')
            shown = _shown(source)
            assert 'quality fixture pins no documents' in shown and 'leave-policy' in shown, shown
            assert 'fixture' not in [row['kind'] for row in await _rows(kernel, versions, wid)], 'the empty world was published'
            refused = await _operations(kernel, 'approve_quality_fixture')
            assert refused and all(row['status'] != 'succeeded' for row in refused), refused
    run_async(scenario())


@pytest.mark.postgres
def test_a_self_test_of_a_world_that_pins_nothing_is_refused_before_any_run_for_eval_run_and_for_the_clients_button(
        brain_api_db, brain_client, tmp_path, build_reads):
    """A world approved before the rule (or while the build read nothing) never starts a run that cannot answer: `eval_run` and the
    Quality tab's start share the admission, so the client's "Run the self-test again" is refused with the same reason and no job,
    no task and no model request. The refusal is the host run's recorded result. A build that reads nothing starts as before; the
    recovery, a corrected world on the client's card, is the next test."""
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _prepare(api, kernel, wid, 'e-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'e-' + name)
            build_reads['refs'] = (REF,)
            await _turn(api, kernel, wid, 'e-eval')
            shown = _shown(source)
            assert 'pins no documents' in shown and 'leave-policy' in shown and 'eval_run' in shown, shown
            assert await _jobs(kernel, wid) == [], 'a self-test that can never answer was admitted'
            sent = len(source.requests)
            response = await _post(api, wid, 'button-1')
            assert response.status_code == 409, response.text
            detail = response.json()['detail']
            assert 'pins no documents' in detail and 'leave-policy' in detail and 'Run the self-test again' in detail, detail
            # review of 03cd893f (Critical 1): the way out is the client's card, never a second approval under the build's own
            assert 'publish_quality_change' in detail and 'approve_quality_fixture' not in detail and "client's own card" in detail, detail
            assert await _jobs(kernel, wid) == [] and len(source.requests) == sent, 'a refused start made a job or a model request'
            [(run, status, result)] = await _route_runs(kernel)
            assert status == 'completed' and result == 'Did not start the self-test: ' + detail, result   # recorded
            build_reads['refs'] = ()    # the build reads nothing: the same start is admitted
            assert (await _post(api, wid, 'button-2')).status_code == 202
    run_async(scenario())


@pytest.mark.postgres
def test_the_way_out_is_the_clients_change_card_and_the_host_admits_exactly_that(brain_api_db, brain_client, tmp_path, build_reads):
    """Review of 03cd893f (Critical 1), checked against the real host. A world approved under the build approval pins nothing; the
    build then reads a document. The brain's staging of a corrected world is accepted, but `approve_quality_fixture` is refused (a
    build approval publishes only the first test world of a build), the self-test start is refused with a text that names the card
    path, `read_agent_quality`'s `new_self_test.admitted` is False for the same reason, and `publish_quality_change` (kind fixture) on the
    client's card publishes the corrected world, after which the start is admitted while the build still reads the document."""
    from agentogami.hosts.brain_home import quality_facts
    from agentogami.hosts.test_world import demo_fixture
    from agentogami.capabilities.quality.models import QualityScope
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    fixed = demo_fixture(QualityScope(client_id=settings.client_id, tenant_id='t1', subject_id='u1', workspace_id=wid)).model_dump(
        mode='json', by_alias=True)
    fixed = {**fixed, 'knowledge_refs': [dict(REF)], 'provenance': 'synthetic:agentogami-demo-corrected'}
    args = dict(workspace_id=wid, draft_id='recover', payload=fixed)
    replies = [*_script(products, wid, shared, settings)[:-2],
               ToolCall('stage_quality_fixture', {**args, 'expected_revision': None}), Text('Staged'),
               ToolCall('approve_quality_fixture', {**args, 'expected_revision': 0}), Text('Approved?'),
               ToolCall('publish_quality_change', {**args, 'expected_revision': 0, 'kind': 'fixture'}), Text('Changed')]
    source = CensusTransport('anthropic', replies)

    async def facts(kernel):
        return (await quality_facts(kernel, products, kernel._quality_evaluation.authority, await _owner(kernel, settings), wid))['new_self_test']

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _prepare(api, kernel, wid, 'r-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'r-' + name)
            # the admission reads the document itself too (hosts/test_world_documents.py), so it is really there
            scope, knowledge = TenantScope(client_id=settings.client_id, tenant_id='t1'), KnowledgeStore(kernel.host.engine)
            await knowledge.create_index(REF['index_name'], scope=scope, model_id='offline', dimensions=768)
            await knowledge.replace_source(REF['index_name'], REF['source_id'], scope=scope, kind='document', source='leave.pdf', workspace_id=wid,
                content_sha256=REF['content_sha256'], chunks=[KnowledgeChunk('leave-1', 'Leave is 25 days.', EmbeddingVector('offline', 768, (1.,) + (0.,) * 767))])
            async with kernel.host.engine.connect() as conn:
                count, size = (await conn.execute(select(func.count(), knowledge_bytes_expression()).select_from(chunk_rows))).one()
            fixed['knowledge_refs'][0].update(chunk_count=int(count), byte_count=int(size))
            build_reads['refs'] = tuple(fixed['knowledge_refs'])             # the build reads a document from now on
            await _turn(api, kernel, wid, 'r-stage')
            assert 'pins no documents' not in _shown(source), 'a corrected world with the refs is accepted at the stage'
            assert len([row for row in await _rows(kernel, drafts, wid) if row['payload'].get('knowledge_refs')]) == 1
            await _turn(api, kernel, wid, 'r-approve')
            assert 'version already published under this build approval' in _shown(source), _shown(source)
            assert [row['kind'] for row in await _rows(kernel, versions, wid)].count('fixture') == 1, 'a second world under the build approval'
            response = await _post(api, wid, 'before-card')
            assert response.status_code == 409 and 'publish_quality_change' in response.json()['detail'], response.text
            before = await facts(kernel)
            assert before['admitted'] is False and 'pins no documents' in before['why_not'] and 'publish_quality_change' in before['why_not'], before
            run = await _turn(api, kernel, wid, 'r-change')
            await approve_card(api, kernel, run, 'r-card')
            assert [row['kind'] for row in await _rows(kernel, versions, wid)].count('fixture') == 2, _shown(source)
            after = await facts(kernel)
            assert after == {'admitted': True, 'why_not': None}, after
            assert (await _post(api, wid, 'after-card')).status_code == 202, 'the corrected world is admitted while the build reads the document'
    run_async(scenario())
