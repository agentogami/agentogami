"""05.55: the feedback custodian (hosts/feedback_custody.py), on the real forward migrations, in S8's order.

A workspace's feedback is found by its 0027 origin pair and by its runs, live or already erased (the runtime's receipts).
The census refuses custody it cannot prove; the members are frozen in the published manifest; the purge runs only after the
retirement COMMIT, deletes exactly the frozen members and replays to the same end. A delivered agent's customer chat (no
workspace), another workspace's, tenant's and client's rows are never touched.

`ManifestMember.kind` carries `'feedback'` (kernel/runtime/workspace_lifecycle.py), and `purge_payloads` refuses while a
feedback row remains (`tests/capabilities/test_quality_store.py`).
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.sql.dml import Delete
from test_run_erasure import OWNER, SCOPE, _binding, _bound_root, _lifecycle, _planted_run, _units

from agentogami.capabilities.quality.tables import feedback, workspaces
from agentogami.contracts import GuardViolation, Scope
from agentogami.hosts import feedback_custody as custody
from agentogami.hosts.workspace_binding import binding_guard
from agentogami.kernel.policy.erasure import CustodyRefused
from agentogami.kernel.runtime import workspace_lifecycle as lifecycle
from agentogami.kernel.state import SqlUnitOfWorkFactory

pytestmark = pytest.mark.postgres


def test_the_manifest_accepts_the_feedback_member_kind():
    """The root edit this module needed: ManifestMember.kind has 'feedback' (custodian 'quality')."""
    member = lifecycle.ManifestMember(custodian='quality', kind='feedback', identity_digest='a' * 64, provenance_digest='b' * 64)
    assert member.kind == 'feedback'
    with pytest.raises(ValueError):
        lifecycle.ManifestMember(custodian='quality', kind='gossip', identity_digest='a' * 64, provenance_digest='b' * 64)


def _row(feedback_id, run_id, *, origin=None, client='c1', tenant='t1', subject='widget-user:1', comment='wrong'):
    return dict(client_id=client, tenant_id=tenant, feedback_id=feedback_id, run_id=run_id, spec_hash='a' * 64,
                subject_id=subject, giver_kind='end_user', rating='down', comment=comment,
                workspace_id=None if origin is None else origin.workspace_id,
                workspace_owner_subject_id=None if origin is None else origin.subject_id)


def _plant(db, *rows, roots=()):
    async def go(engine):
        async with engine.begin() as conn:
            for client, tenant, workspace in roots:
                await conn.execute(insert(workspaces).values(client_id=client, tenant_id=tenant, workspace_id=workspace,
                    owner_subject_id='u1', revision=0, state='active'))
            for row in rows:
                await conn.execute(insert(feedback).values(**row))
    db.run(go)


def _all(db, tag):
    """This test's own feedback rows (the module shares one migrated schema)."""
    async def go(engine):
        async with engine.connect() as conn:
            return {r['feedback_id']: dict(r) for r in (await conn.execute(select(feedback).where(
                feedback.c.feedback_id.like(f'fb_{tag}_%')))).mappings().all()}
    return db.run(go)


def _world(db):
    tag = uuid4().hex[:8]
    binding, other = _binding(), _binding()
    root, session, _ = _bound_root(db, binding)
    child = _planted_run(db, session, origin=binding, root=root)
    chat_run = _planted_run(db, 'widget:chat', origin=None)  # a delivered agent's customer chat: no workspace
    other_root, _, _ = _bound_root(db, other)
    rows = {
        'mine_root': _row(f'fb_{tag}_mine_root', root, origin=binding),
        'mine_child': _row(f'fb_{tag}_mine_child', child, origin=binding, subject='widget-user:2'),
        'chat': _row(f'fb_{tag}_chat', chat_run),
        'other_workspace': _row(f'fb_{tag}_other', other_root, origin=other),
        'foreign_tenant': _row(f'fb_{tag}_tenant', root, origin=binding, tenant='t2'),
        'foreign_client': _row(f'fb_{tag}_client', root, origin=binding, client='c2'),
    }
    _plant(db, *rows.values(), roots=[('c1', 't1', binding.workspace_id), ('c1', 't1', other.workspace_id),
                                      ('c1', 'tX', 'unused')][:2] + [('c1', 't2', binding.workspace_id), ('c2', 't1', binding.workspace_id)])
    return {'binding': binding, 'other': other, 'root': root, 'child': child, 'rows': rows, 'tag': tag,
            'mine': {f'fb_{tag}_mine_root', f'fb_{tag}_mine_child'}}


async def _retire(engine, binding, *, tamper=None):
    from agentogami.kernel.runtime import run_erasure as runtime
    async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
        permit = await lifecycle.lock_retirement(decision, binding)
        runs = await runtime.run_census(decision, binding)
        found = await custody.feedback_census(decision, binding)
        members = runs.members + tuple(lifecycle.ManifestMember(**m) for m in found.members)
        if tamper is not None:
            members = tamper(members)
        await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
            workspace=binding, coverage_digest='a' * 64, custodians=('quality', 'runtime'), members=members))
        await runtime.write_run_receipts(permit, runs.closure)
        await custody.check_feedback_manifest(decision, found)
    return runs, found


def _purge(db, binding):
    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id=binding.client_id, tenant_id=binding.tenant_id)) as uow:
            return await custody.purge_feedback_rows(uow, binding)
    return db.run(go)


def _runtime_purge(db, closure):
    from agentogami.kernel.runtime import run_erasure as runtime

    async def go(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            return await runtime.purge_run_payloads(uow, closure)
    return db.run(go)


def test_members_freeze_before_commit_and_the_purge_follows_it_even_after_the_runtime_purge(runtime_db):
    w = _world(runtime_db)
    binding, before = w['binding'], _all(runtime_db, w['tag'])
    runs, found = runtime_db.run(lambda engine: _retire(engine, binding))
    assert found.counts == {'feedback': 2} and {m['kind'] for m in found.members} == {'feedback'}
    assert {m['custodian'] for m in found.members} == {'quality'}
    frozen = [m for m in _lifecycle(runtime_db, binding)['manifest']['members'] if m['kind'] == 'feedback']
    assert len(frozen) == 2 and _all(runtime_db, w['tag']) == before, 'the retirement transaction deletes no feedback row'
    # The runtime purges its payload first: the runs' rows are gone, the feedback is still found through the receipts.
    _runtime_purge(runtime_db, runs.closure)
    assert _purge(runtime_db, binding) == custody.FeedbackPurge(feedback=2)
    left = _all(runtime_db, w['tag'])
    assert set(left) == set(before) - w['mine'], 'only this workspace\'s own rows went'
    assert left[f"fb_{w['tag']}_chat"] == before[f"fb_{w['tag']}_chat"], "a delivered agent's customer chat stays: it belongs to the deployment"
    for key in ('other', 'tenant', 'client'):
        assert left[f"fb_{w['tag']}_{key}"] == before[f"fb_{w['tag']}_{key}"]
    assert _purge(runtime_db, binding) == custody.FeedbackPurge(feedback=0), 'a replay deletes nothing more'


@pytest.mark.parametrize('bad', ['null_origin', 'other_workspace_origin'])
def test_census_refuses_custody_it_cannot_prove_and_writes_nothing(runtime_db, bad):
    w = _world(runtime_db)
    binding, other = w['binding'], w['other']
    _plant(runtime_db, _row(f"fb_{w['tag']}_bad", w['child'], subject='widget-user:9',
                            origin=None if bad == 'null_origin' else other))
    before = _all(runtime_db, w['tag'])

    async def census(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            return await custody.feedback_census(uow, binding)
    with pytest.raises(CustodyRefused) as refused:
        runtime_db.run(census)
    assert refused.value.residue == (f"fb_{w['tag']}_bad",) and refused.value.custodian == 'feedback'
    with pytest.raises(CustodyRefused):
        runtime_db.run(lambda engine: _retire(engine, binding))
    assert _lifecycle(runtime_db, binding)['state'] == 'active' and _all(runtime_db, w['tag']) == before


def test_a_row_of_this_workspace_with_another_owner_is_refused(runtime_db):
    w = _world(runtime_db)
    binding = w['binding']
    _plant(runtime_db, _row(f"fb_{w['tag']}_owner", w['root'], origin=binding.model_copy(update={'subject_id': 'someone-else'}),
                            subject='widget-user:7'))

    async def census(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            return await custody.feedback_census(uow, binding)
    with pytest.raises(GuardViolation, match='owner differs'):
        runtime_db.run(census)


def test_purge_refuses_before_the_commit_inside_its_transaction_and_outside_the_permit(runtime_db):
    w = _world(runtime_db)
    binding, before = w['binding'], _all(runtime_db, w['tag'])
    with pytest.raises(GuardViolation, match='retir'):  # still active
        _purge(runtime_db, binding)

    async def same_transaction(engine):
        from agentogami.kernel.runtime import run_erasure as runtime
        async with binding_guard(_units(engine), OWNER, binding.workspace_id) as decision:
            permit = await lifecycle.lock_retirement(decision, binding)
            runs = await runtime.run_census(decision, binding)
            found = await custody.feedback_census(decision, binding)
            await lifecycle.publish_retirement(permit, retirement_id=uuid4().hex, manifest=lifecycle.ErasureManifest(
                workspace=binding, coverage_digest='a' * 64, custodians=('quality', 'runtime'),
                members=runs.members + tuple(lifecycle.ManifestMember(**m) for m in found.members)))
            await runtime.write_run_receipts(permit, runs.closure)
            await custody.purge_feedback_rows(decision, binding)
    with pytest.raises(GuardViolation, match='commit'):
        runtime_db.run(same_transaction)
    assert _lifecycle(runtime_db, binding)['state'] == 'active' and _all(runtime_db, w['tag']) == before

    async def census(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            return await custody.feedback_census(uow, binding)
    found = runtime_db.run(census)

    async def plain(engine):
        async with SqlUnitOfWorkFactory(engine)(SCOPE) as uow:
            await custody.check_feedback_manifest(uow, found)
    with pytest.raises(GuardViolation, match='permit'):
        runtime_db.run(plain)


def test_a_member_missing_from_the_frozen_manifest_stops_the_retirement_and_the_purge(runtime_db):
    w = _world(runtime_db)
    binding, before = w['binding'], _all(runtime_db, w['tag'])
    drop = lambda members: tuple(m for m in members if m.kind != 'feedback')[:]
    with pytest.raises(GuardViolation, match='frozen manifest'):
        runtime_db.run(lambda engine: _retire(engine, binding, tamper=drop))
    assert _lifecycle(runtime_db, binding)['state'] == 'active' and _all(runtime_db, w['tag']) == before
    # A row planted after the freeze is not a frozen member: the purge refuses and deletes nothing.
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    _plant(runtime_db, _row(f"fb_{w['tag']}_late", w['child'], origin=binding, subject='widget-user:5'))
    with pytest.raises(GuardViolation, match='frozen manifest'):
        _purge(runtime_db, binding)
    assert set(_all(runtime_db, w['tag'])) == set(before) | {f"fb_{w['tag']}_late"}


def test_a_crash_inside_the_purge_rolls_the_whole_purge_back(runtime_db, monkeypatch):
    w = _world(runtime_db)
    binding = w['binding']
    runtime_db.run(lambda engine: _retire(engine, binding))
    before = _all(runtime_db, w['tag'])

    async def crashing(engine):
        async with SqlUnitOfWorkFactory(engine)(Scope(client_id='c1', tenant_id='t1')) as uow:
            original = uow.session.execute

            async def execute(statement, *args, **kwargs):
                result = await original(statement, *args, **kwargs)
                if isinstance(statement, Delete):
                    raise RuntimeError('synthetic crash after the DELETE')
                return result
            monkeypatch.setattr(uow.session, 'execute', execute)
            await custody.purge_feedback_rows(uow, binding)
    with pytest.raises(RuntimeError, match='synthetic crash'):
        runtime_db.run(crashing)
    assert _all(runtime_db, w['tag']) == before
    monkeypatch.undo()
    assert _purge(runtime_db, binding) == custody.FeedbackPurge(feedback=2)


def test_the_workspaces_own_feedback_switch_goes_with_its_feedback_and_no_other_switch_does(runtime_db):
    """`feedback_settings` keeps a `workspace:<ws>` row per workspace whose owner switched feedback; erasing the workspace
    removes that row (it names the workspace and who switched it). The deployment's switch and another workspace's stay."""
    from agentogami.capabilities.quality.feedback_rows import set_enabled
    from agentogami.capabilities.quality.tables import feedback_settings
    w = _world(runtime_db)
    binding, other = w['binding'], w['other']
    keys = (f'workspace:{binding.workspace_id}', f'workspace:{other.workspace_id}')

    async def plant(engine):
        async with engine.begin() as conn:
            for key in keys:
                await set_enabled(conn, 'c1', 't1', key, False, 'u1')
            await set_enabled(conn, 'c1', 't2', keys[0], False, 'u9')   # another tenant's row under the same key

    def left():
        async def go(engine):
            async with engine.connect() as conn:
                return set((await conn.execute(select(feedback_settings.c.tenant_id, feedback_settings.c.scope_key).where(
                    feedback_settings.c.scope_key.in_(keys)))).all())
        return runtime_db.run(go)
    runtime_db.run(plant)
    runs, _ = runtime_db.run(lambda engine: _retire(engine, binding))
    assert left() == {('t1', keys[0]), ('t1', keys[1]), ('t2', keys[0])}, 'the retirement transaction deletes no switch'
    assert _purge(runtime_db, binding) == custody.FeedbackPurge(feedback=2, settings=1)
    assert left() == {('t1', keys[1]), ('t2', keys[0])}
    assert _purge(runtime_db, binding) == custody.FeedbackPurge(feedback=0, settings=0), 'a replay deletes nothing more'
