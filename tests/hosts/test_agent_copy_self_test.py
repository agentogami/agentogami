"""Issue #111 / phase 2 (spec copy-agent section 6): a self-test of a copy that carried no report needs the recipient's own click on the exact committed SpecRef. Nothing else starts it: no carried
approval, no marker text, no other person's click. Offline, real Postgres and files; the composer is the rig's stand-in (no model is called)."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.service import QualityRefused
from agentogami.capabilities.quality.tables import evaluation_attempt_states, evaluation_attempts, evaluation_jobs, evaluation_reports
from agentogami.contracts import Scope, SpecRef
from agentogami.hosts import agent_copy
from agentogami.hosts import quality_starter
from agentogami.hosts.agent_copy_origins import agent_copies, is_copy_claim
from agentogami.hosts.agent_copy_origins import testable_copy as copy_row
from agentogami.hosts.brain_designer import CopySelfTestBody, DesignerFlow
from agentogami.hosts.product import ProductServices
from agentogami.hosts.quality_evaluation import _CopySelfTest
from agentogami.hosts.spec_approval import COPY_SELF_TEST_SUBJECT, SpecApprovals
from agentogami.kernel.state import SqlUnitOfWorkFactory
from tests.hosts.agent_copy_rig import ports_of, person, seed_source
from tests.hosts.test_agent_copy_offers import accept, email_of, me, send
from tests.hosts.test_brain_designer_review import Facts, ok_inputs
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres


@pytest.fixture
def products(tmp_path):
    return ProductServices(tmp_path / 'workspaces')


async def strip_report(engine, wid):
    async with engine.begin() as conn:
        await conn.execute(evaluation_reports.delete().where(evaluation_reports.c.workspace_id == wid))
        await conn.execute(evaluation_attempt_states.delete().where(evaluation_attempt_states.c.workspace_id == wid))
        await conn.execute(evaluation_attempts.delete().where(evaluation_attempts.c.workspace_id == wid))
        await conn.execute(evaluation_jobs.delete().where(evaluation_jobs.c.workspace_id == wid))


async def untested_copy(engine, products, alice, bob):
    source = await seed_source(engine, products, alice)
    await strip_report(engine, source.wid)
    ports = ports_of(engine, products, alice, bob, emails={alice: email_of(alice), bob: email_of(bob)})
    answer, _ = await send(ports, alice, source.wid, to=email_of(bob))
    result, _ = await accept(ports, bob, answer['offer_id'])
    return ports, result['workspace_id'], result['copy_id']


def flow_for(ports):
    return DesignerFlow(ports.evaluation, units=ports.units, facts=Facts(inputs=ok_inputs()))


def bound(ports, spec_ref=None):
    return ports.evaluation.bind(None, spec_ref)


def test_the_click_alone_admits_the_quality_tabs_self_test(state_db, products):
    alice, bob = me(), me()

    async def scenario(engine):
        ports, target, copy_id = await untested_copy(engine, products, alice, bob)
        flow = flow_for(ports)
        card = await flow.review(bob, target)
        assert card.gates is None and card.copy_self_test is not None and card.copy_self_test.clicked is False
        assert (card.copy_self_test.cap_amount, card.copy_self_test.cap_currency) == (1000000, 'USD'), 'the figure the click binds is shown'
        with pytest.raises(HTTPException) as moved:
            await flow.click_copy_self_test(bob, target, CopySelfTestBody(spec_hash=card.spec.spec_hash, request_id='old-figure', cap_amount=1, cap_currency='USD'))
        assert moved.value.status_code == 409, 'the click binds the figure the owner read'
        evaluation = bound(ports)
        async with ports.units(Scope(client_id=bob.client_id, tenant_id=bob.tenant_id)) as uow:
            with pytest.raises(QualityRefused):
                await evaluation._route_build_approval(uow, bob, target)
            with pytest.raises(QualityRefused):
                await evaluation.build_approval(uow, bob, target)
        with pytest.raises(HTTPException) as refused:
            await flow.click_copy_self_test(bob, target, CopySelfTestBody(spec_hash='0' * 64, request_id='wrong-build', cap_amount=1000000, cap_currency='USD'))
        assert refused.value.status_code == 409, 'the click binds the exact committed spec'
        after = await flow.click_copy_self_test(bob, target, CopySelfTestBody(spec_hash=card.spec.spec_hash, request_id='r1', cap_amount=1000000, cap_currency='USD'))
        assert after.copy_self_test.clicked is True
        async with ports.units(Scope(client_id=bob.client_id, tenant_id=bob.tenant_id)) as uow:
            approval, manifest = await evaluation._route_build_approval(uow, bob, target)
            row = await copy_row(uow.session, bob.client_id, bob.tenant_id, bob.subject_id, target)
            assert isinstance(approval, _CopySelfTest) and approval.approval_id == row['quality_op_id'] and manifest['self_test_cap']['amount'] == 1000000
            with pytest.raises(QualityRefused):
                await evaluation.build_approval(uow, bob, target)   # the brain's own `eval_run` path is refused, the click never widens it
    state_db.run(scenario)


def test_the_click_binds_this_exact_build_and_person(state_db, products):
    """A click recorded on another SpecRef, or by the sender of the copy, does not count; a carried-report copy is not `testable` and refuses the click."""
    alice, bob = me(), me()

    async def scenario(engine):
        ports, target, copy_id = await untested_copy(engine, products, alice, bob)
        flow = flow_for(ports)
        card = await flow.review(bob, target)
        other = SpecRef(client_id=bob.client_id, name=target, version='other', spec_hash='0' * 64)
        await SpecApprovals(products, ports.authority, subject=COPY_SELF_TEST_SUBJECT).decide(bob, target, other, decision='confirm', request_id='elsewhere')
        evaluation = bound(ports)
        async with ports.units(Scope(client_id=bob.client_id, tenant_id=bob.tenant_id)) as uow:
            with pytest.raises(QualityRefused):
                await evaluation._route_build_approval(uow, bob, target)
        with pytest.raises(HTTPException):
            await flow.click_copy_self_test(alice, target, CopySelfTestBody(spec_hash=card.spec.spec_hash, request_id='sender', cap_amount=1000000, cap_currency='USD'))   # `products.owned` 404: not their workspace
        third = me()
        source = await seed_source(engine, products, alice)
        ports2 = ports_of(engine, products, alice, third, emails={alice: email_of(alice), third: email_of(third)})
        answer, _ = await send(ports2, alice, source.wid, to=email_of(third), request_key='carried')
        result, _ = await accept(ports2, third, answer['offer_id'])
        flow2 = flow_for(ports2)
        carried_card = await flow2.review(third, result['workspace_id'])
        assert carried_card.gates is not None and carried_card.copy_self_test is None, 'a carried-report copy has its own click, not this one'
        with pytest.raises(HTTPException) as refused:
            await flow2.click_copy_self_test(third, result['workspace_id'], CopySelfTestBody(spec_hash=carried_card.spec.spec_hash, request_id='nope', cap_amount=1000000, cap_currency='USD'))
        assert refused.value.status_code == 409
    state_db.run(scenario)


def test_superseded_follows_the_copys_own_build_key(state_db, products, monkeypatch):
    """§6: the scanner closes a copy's self-test only when the copy's own build is no longer the committed one; a claim of another approval falls through to the build-card rule."""
    alice, bob = me(), me()

    async def scenario(engine):
        ports, target, copy_id = await untested_copy(engine, products, alice, bob)
        scope = QualityScope(client_id=bob.client_id, tenant_id=bob.tenant_id, workspace_id=target, subject_id=bob.subject_id)
        async with ports.units(Scope(client_id=bob.client_id, tenant_id=bob.tenant_id)) as uow:
            marker = (await copy_row(uow.session, bob.client_id, bob.tenant_id, bob.subject_id, target))['quality_op_id']
            conn = uow.session
            assert await quality_starter.evaluation_superseded(conn, products, bob, scope, marker, client_root=None) is False
            assert await quality_starter.evaluation_superseded(conn, products, bob, scope, 'another-approval', client_root=None) is True, 'not this copy: the ordinary build-card rule, no such operation'
            from agentogami.hosts import build_approval as module
            real = module.committed_build_keys
            def rebuilt(products_, principal, wid, *, client_root):
                ref, manifest, keys = real(products_, principal, wid, client_root=client_root)
                return ref, manifest, ('some-real-build-key',)
            monkeypatch.setattr(module, 'committed_build_keys', rebuilt)
            assert await quality_starter.evaluation_superseded(conn, products, bob, scope, marker, client_root=None) is True, 'rebuilt: the click for the old build no longer covers a job'
    state_db.run(scenario)


def test_is_copy_claim_is_keyed_to_this_copys_row(state_db, products):
    alice, bob, carol = me(), me(), me()

    async def scenario(engine):
        ports, target, copy_id = await untested_copy(engine, products, alice, bob)
        scope = QualityScope(client_id=bob.client_id, tenant_id=bob.tenant_id, workspace_id=target, subject_id=bob.subject_id)
        carol_scope = QualityScope(client_id=carol.client_id, tenant_id=carol.tenant_id, workspace_id=target, subject_id=carol.subject_id)
        async with ports.units(Scope(client_id=bob.client_id, tenant_id=bob.tenant_id)) as uow:
            marker = (await copy_row(uow.session, bob.client_id, bob.tenant_id, bob.subject_id, target))['quality_op_id']
            claim = SimpleNamespace(approval_id=marker)
            assert await is_copy_claim(uow.session, scope, claim) is True
            assert await is_copy_claim(uow.session, scope, SimpleNamespace(approval_id='copy-quality-' + uuid4().hex)) is False, 'a marker-shaped string is nothing'
            assert await is_copy_claim(uow.session, carol_scope, claim) is False, 'another person, same string: nothing'
        async with engine.begin() as conn:
            await conn.execute(update(agent_copies).where(agent_copies.c.copy_id == copy_id).values(state='failed'))
        async with ports.units(Scope(client_id=bob.client_id, tenant_id=bob.tenant_id)) as uow:
            assert await is_copy_claim(uow.session, scope, claim) is False, 'only a published copy counts'
    state_db.run(scenario)


def test_current_versions_accepts_the_copys_marker_and_no_other(state_db, products):
    """The copy's versions were published under its marker, so the click's authority serves them; a different authority does not (the same `_current_versions` rule as a build card)."""
    alice, bob = me(), me()

    async def scenario(engine):
        ports, target, copy_id = await untested_copy(engine, products, alice, bob)
        evaluation = bound(ports)
        async with ports.units(Scope(client_id=bob.client_id, tenant_id=bob.tenant_id)) as uow:
            row = await copy_row(uow.session, bob.client_id, bob.tenant_id, bob.subject_id, target)
            status = products.owned(bob, target).status(target)
            ref_payload = status['spec_ref']
            set_row, fixture_row = await _pins(uow, bob, target)
            request = SimpleNamespace(workspace_id=target, set_version=set_row.version_id, fixture_version=fixture_row.version_id)
            await evaluation._current_versions(uow, bob, request, row['quality_op_id'], ref_payload)
            with pytest.raises(QualityRefused):
                await evaluation._current_versions(uow, bob, request, 'some-other-approval', ref_payload)
    state_db.run(scenario)


async def _pins(uow, bob, target):
    from agentogami.hosts.build_task import current_fixture_pin, current_set_pin
    scope = QualityScope(client_id=bob.client_id, tenant_id=bob.tenant_id, workspace_id=target, subject_id=bob.subject_id)
    return await current_set_pin(uow.session, scope), await current_fixture_pin(uow.session, scope)
