"""Issue #111 / (spec copy-agent section 6): a carried report counts only after the recipient's click, for this exact report and owner, and no approval is forged or carried."""
import pytest
from sqlalchemy import select, update
from starlette.exceptions import HTTPException
from uuid import uuid4

from agentogami.capabilities.quality.models import QualityScope, digest
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.contracts import Scope, SpecRef, TenantScope
from agentogami.hosts import agent_copy
from agentogami.hosts.agent_copy_origins import agent_copies, copy_of_target, is_copy_job, knowledge_origins
from agentogami.hosts.brain_designer import CarriedBody, DesignerFlow
from agentogami.hosts.build_approval import build_approval
from agentogami.hosts.build_task import current_fixture_pin, current_set_pin
from agentogami.hosts.client_export_knowledge import read_owned_index, render_index
from agentogami.hosts.quality_progress import open_evaluations
from agentogami.capabilities.quality.service import QualityRefused
from agentogami.hosts.self_test_estimate import latest_set_counts
from agentogami.kernel.policy.erasure import erasure_workspace
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.hosts.knowledge_erasure import knowledge_census
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.hosts.product import ProductServices
from tests.hosts.agent_copy_rig import INDEX, person, ports_of, seed_source, start_for
from tests.hosts.test_brain_designer_review import Facts, ok_inputs
from tests.kernel.state.conftest import state_db, StateDb  # noqa: F401

pytestmark = pytest.mark.postgres


def me(**over):
    token = uuid4().hex[:10]
    return person(**{'subject': 's' + token, 'tenant': 't' + token, **over})


@pytest.fixture
def products(tmp_path):
    return ProductServices(tmp_path / 'workspaces')


async def copied(engine, products, alice):
    source = await seed_source(engine, products, alice)
    ports = ports_of(engine, products, alice)
    result, _ = await start_for(ports, alice, source.wid)
    return source, ports, result['workspace_id'], result['copy_id']


def flow_for(ports):
    return DesignerFlow(ports.evaluation, units=ports.units, facts=Facts(inputs=ok_inputs()))


def test_build_approval_refuses_copy(state_db, products):
    alice = me()

    async def scenario(engine):
        _, ports, target, _ = await copied(engine, products, alice)
        status = products.owned(alice, target).status(target)
        assert [key.split(':')[0] for key in status['build_keys']] == ['copy']
        async with ports.units(Scope(client_id=alice.client_id, tenant_id=alice.tenant_id)) as uow:
            with pytest.raises(QualityRefused):
                await build_approval(uow, alice, target, tuple(status['build_keys']), authority=ports.authority)
    state_db.run(scenario)


def test_marker_text_elsewhere_grants_nothing(state_db, products):
    alice, stranger = me(), me()

    async def scenario(engine):
        _, ports, target, copy_id = await copied(engine, products, alice)
        async with ports.units(Scope(client_id=alice.client_id, tenant_id=alice.tenant_id)) as uow:
            row = await copy_of_target(uow.session, alice.client_id, alice.tenant_id, alice.subject_id, target)
            assert await knowledge_origins(uow.session, alice.client_id, alice.tenant_id, alice.subject_id, target) == (row['job_run_id'],)
            # an exact target owner, not a prefix: another subject, another workspace id or a fabricated run id grants nothing
            assert await knowledge_origins(uow.session, alice.client_id, alice.tenant_id, stranger.subject_id, target) == ()
            assert await knowledge_origins(uow.session, alice.client_id, alice.tenant_id, alice.subject_id, 'ws_nothere') == ()
            assert not await is_copy_job(uow.session, alice.client_id, alice.tenant_id, alice.subject_id, target, row['job_run_id'] + 'x')
            assert not await is_copy_job(uow.session, alice.client_id, alice.tenant_id, alice.subject_id, target, 'copy-job-' + 'a' * 32)
    state_db.run(scenario)


def test_carried_report_needs_the_click(state_db, products):
    alice = me()

    async def scenario(engine):
        _, ports, target, _ = await copied(engine, products, alice)
        flow = flow_for(ports)
        card = await flow.review(alice, target)
        assert card.gates is not None and card.gates.eligible is False and card.gates.failing == ['Accept the carried test results']
        assert card.gates.carried is not None and card.gates.carried.accepted is False
        assert card.can_accept_risk == [], 'acceptable_gates offers no risk while the click is missing'
        assert card.can_approve is True and card.test.state == 'passed', 'a report, holding back no approval'
        report_sha = card.gates.report_sha256
        spec_hash = card.spec.spec_hash
        with pytest.raises(HTTPException) as bad_spec:
            await flow.accept_carried(alice, target, CarriedBody(spec_hash='0' * 64, report_sha256=report_sha, request_id='r1'))
        assert bad_spec.value.status_code == 409
        with pytest.raises(HTTPException) as bad_digest:
            await flow.accept_carried(alice, target, CarriedBody(spec_hash=spec_hash, report_sha256='f' * 64, request_id='r2'))
        assert bad_digest.value.status_code == 409
        after = await flow.accept_carried(alice, target, CarriedBody(spec_hash=spec_hash, report_sha256=report_sha, request_id='r3'))
        assert after.gates.eligible is True and after.gates.carried.accepted is True and after.can_approve is True
    state_db.run(scenario)


def test_carried_report_mismatch_reads_as_no_report(state_db, products):
    alice = me()

    async def scenario(engine):
        _, ports, target, copy_id = await copied(engine, products, alice)
        flow = flow_for(ports)
        card = await flow.review(alice, target)
        spec_hash, report_sha = card.spec.spec_hash, card.gates.report_sha256
        async with engine.begin() as conn:
            await conn.execute(update(agent_copies).where(agent_copies.c.copy_id == copy_id).values(report_sha256='0' * 64))
        assert (await flow.review(alice, target)).gates is None, 'a carried report not proved by its copy row reads as no report'
        with pytest.raises(HTTPException) as refused:
            await flow.accept_carried(alice, target, CarriedBody(spec_hash=spec_hash, report_sha256=report_sha, request_id='r1'))
        assert refused.value.status_code == 409
    state_db.run(scenario)


def test_carried_job_is_completed_and_never_driven(state_db, products):
    """§8 builder gap: `quality_starter` reads `claim.run_id` only of jobs it drives; a carried job is `completed`, so it never reaches the starter."""
    alice = me()

    async def scenario(engine):
        _, ports, target, copy_id = await copied(engine, products, alice)
        async with engine.connect() as conn:
            assert await open_evaluations(conn, client_id=alice.client_id, tenant_id=alice.tenant_id, workspace_id=target) == []
            [job] = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == target))).mappings().all()
        assert job['phase'] == 'completed'
        assert job['claim']['run_id'].startswith('copy-job-') and job['claim']['approval_id'].startswith('copy-quality-')
    state_db.run(scenario)


def test_later_real_set_wins(state_db, products):
    alice = me()

    async def scenario(engine):
        _, ports, target, _ = await copied(engine, products, alice)
        scope = QualityScope(client_id=alice.client_id, tenant_id=alice.tenant_id, workspace_id=target, subject_id=alice.subject_id)
        async with engine.connect() as conn:
            copied_pin = await current_set_pin(conn, scope)
            fixture_pin = await current_fixture_pin(conn, scope)
            assert copied_pin is not None and fixture_pin is not None
            assert (await latest_set_counts(conn, alice.client_id, alice.tenant_id, target)) is not None
        # A real set approved later (an operation row) wins over the copy's.
        from sqlalchemy import insert
        from datetime import datetime, timedelta, timezone
        later_op = uuid4().hex
        set_payload = {'cases': [], 'safety': [], 'safety_version': '4', 'settings': {}}
        set_sha = digest(set_payload)
        async with engine.begin() as conn:
            await conn.execute(insert(versions).values(client_id=alice.client_id, tenant_id=alice.tenant_id, workspace_id=target, version_key=digest([target, 'set', set_sha]),
                version_id=set_sha, revision=0, kind='set', payload=set_payload, sha256=set_sha, approval_id='a2', op_id=later_op, state='approved'))
            row = StateDb.operation_row(op_id=later_op, client_id=alice.client_id, tenant_id=alice.tenant_id, idempotency_key=later_op, run_id='run-' + later_op, tool_call_id='call-' + later_op,
                                        created_at=datetime.now(timezone.utc) + timedelta(hours=1))
            await conn.execute(insert(tables.operations).values(**row))
        async with engine.connect() as conn:
            assert (await current_set_pin(conn, scope)).version_id == set_sha, 'a real set approved after the copy wins'
    state_db.run(scenario)


def test_go_live_export_of_copy_carries_every_passage(state_db, products):
    from types import SimpleNamespace
    alice = me()

    async def scenario(engine):
        source, ports, target, _ = await copied(engine, products, alice)
        host = SimpleNamespace(units=ports.units, engine=engine)
        export = await read_owned_index(host, alice, target, INDEX)
        assert len(export.sources) == 2 and len(export.chunks) == 4, 'without knowledge_origins the export finds nothing and the copy goes live empty'
        files = render_index(export)
        assert files[f'knowledge/{INDEX}/manifest.json'].count('doc-') == 2
        assert files[f'knowledge/{INDEX}/chunks.jsonl'].count('warranty') == 4
    state_db.run(scenario)


def test_the_erasure_census_of_a_copy_finds_its_rows_and_never_the_original(state_db, products):
    """The erasure census of a copy finds its rows through the copy row (spec section 2 readers) and never the original's. The real coordinator: tests/kernel/runtime/test_agent_copy_retirement.py."""
    alice = me()

    async def scenario(engine):
        source, ports, target, _ = await copied(engine, products, alice)
        workspace = WorkspaceAttribution(client_id=alice.client_id, tenant_id=alice.tenant_id, workspace_id=target, subject_id=alice.subject_id, kind='user')
        async with ports.units(Scope(client_id=alice.client_id, tenant_id=alice.tenant_id)) as uow:
            census = await knowledge_census(uow, erasure_workspace(workspace))
        assert census.counts == {'ingest_results': 1, 'sources': 2, 'chunks': 4}
        original_docs = set(source.source_ids)
        assert not any(item.split('/')[1] in original_docs for item in census.source_ids), 'the census of the copy never names the original'
    state_db.run(scenario)


def test_a_task_criterion_cannot_pass_on_a_carried_report_without_the_click(state_db, products):
    """The review's gap: `verification_eval` reads `gates.eligible` from `completion_card`. The click gate now sits under every report card."""
    from types import SimpleNamespace
    from agentogami.hosts.verification_eval import eval_evidence
    alice = me()

    async def scenario(engine):
        _, ports, target, _ = await copied(engine, products, alice)
        async with engine.connect() as conn:
            [job] = (await conn.execute(select(evaluation_jobs).where(evaluation_jobs.c.workspace_id == target))).mappings().all()
        request = job['claim']['request']
        gate = SimpleNamespace(workspace_id=target, evaluation_id=job['evaluation_id'], agent=SpecRef.model_validate(request['agent_version']),
                               set_version=request['set_version'], set_sha256=request['set_sha256'])
        before = await eval_evidence(ports.evaluation, alice, gate)
        assert before == {'result': 'failed', 'references': []}, 'not eligible until the owner accepts it'
        flow = flow_for(ports)
        card = await flow.review(alice, target)
        await flow.accept_carried(alice, target, CarriedBody(spec_hash=card.spec.spec_hash, report_sha256=card.gates.report_sha256, request_id='r1'))
        after = await eval_evidence(ports.evaluation, alice, gate)
        assert after['result'] == 'passed'
    state_db.run(scenario)


def test_a_carried_report_never_lets_a_recheck_skip_cases(state_db, products):
    from agentogami.hosts.quality_recheck import eligible_report
    alice = me()

    async def scenario(engine):
        _, ports, target, _ = await copied(engine, products, alice)
        status = products.owned(alice, target).status(target)
        scope = QualityScope(client_id=alice.client_id, tenant_id=alice.tenant_id, workspace_id=target, subject_id=alice.subject_id)
        async with engine.connect() as conn:
            assert await eligible_report(conn, scope, SpecRef.model_validate(status['spec_ref']), ()) is None
    state_db.run(scenario)


def test_a_copy_of_a_copy_needs_its_results_accepted_first(state_db, products):
    """Spec section 9 Q3: yes, under the same checks; an unclicked carried report cannot be carried again."""
    from agentogami.hosts import agent_copy as module
    alice = me()

    async def scenario(engine):
        _, ports, target, _ = await copied(engine, products, alice)
        view = await module.preview_own_agent(ports, alice, target)
        assert view['ok'] is False and 'no_carryable_report' in view['refusals']
        flow = flow_for(ports)
        card = await flow.review(alice, target)
        await flow.accept_carried(alice, target, CarriedBody(spec_hash=card.spec.spec_hash, report_sha256=card.gates.report_sha256, request_id='r1'))
        result, _ = await start_for(ports, alice, target, request_key='second-generation')
        assert result['state'] == 'published' and result['workspace_id'] != target
    state_db.run(scenario)
