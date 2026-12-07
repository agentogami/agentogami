"""04.93 slice 93-2 (a, b): the build-task marker and the workspace's current golden-set pin.

The marker is a private host row (cap_quality.build_tasks, canonical migration 0033), written only by the
trusted host entry from host state: never by a tool, a task argument or a criterion. It binds the task to
one workspace and one candidate SpecRef and cannot change. The current golden-set pin is read from the
approved set versions: the one approved most recently (by its approving operation); a tie fails closed.
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import update

from agentogami.capabilities.quality import build_task_rows as rows
from agentogami.capabilities.quality.models import QualityScope, digest, make_manifest
from agentogami.capabilities.quality.store import QualityHostStore
from agentogami.capabilities.quality.tables import build_tasks, versions
from agentogami.contracts import GuardViolation, SpecRef
from agentogami.hosts.build_task import current_set_pin
from agentogami.kernel.state import tables
from tests.capabilities.test_quality_grading import case
from tests.capabilities.test_quality_store import reservation
from tests.kernel.state.conftest import state_db  # noqa: F401

T0 = datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc)


def ids(workspace=None):
    """A workspace scope, a candidate of it and a task id; unique per test because the schema may be shared."""
    ws = workspace or 'ws' + uuid4().hex[:10]
    return (QualityScope(client_id='c1', tenant_id='t1', workspace_id=ws, subject_id='u1'),
            SpecRef(client_id='c1', name=ws, version='v2', spec_hash='a' * 64), 'task-' + uuid4().hex[:10])


async def root(engine, scope):
    async def authorize(conn, _scope):
        pass
    return await QualityHostStore(engine, authorize=authorize).reserve_world(scope, reservation())


@pytest.mark.postgres
def test_a_marker_binds_the_task_to_one_workspace_and_candidate_and_never_changes(state_db):
    scope, candidate, task = ids()
    other_scope, other_candidate, _ = ids()

    async def scenario(engine):
        await root(engine, scope)
        await root(engine, other_scope)
        async with engine.begin() as conn:
            assert await rows.read(conn, 'c1', 't1', task) is None, 'no marker: not a build task'
            marker = await rows.mark(conn, scope, task, candidate)
        assert (marker.workspace_id, marker.task_id, marker.candidate) == (scope.workspace_id, task, candidate)
        async with engine.begin() as conn:
            assert await rows.mark(conn, scope, task, candidate) == marker, 'marking again is a replay'
            assert await rows.read(conn, 'c1', 't1', task) == marker
            for other in (candidate.model_copy(update={'version': 'v3'}),
                          candidate.model_copy(update={'spec_hash': 'b' * 64})):
                with pytest.raises(GuardViolation, match='immutable'):
                    await rows.mark(conn, scope, task, other)
            with pytest.raises(GuardViolation, match='immutable'):   # another workspace of the same owner
                await rows.mark(conn, other_scope, task, other_candidate)
        async with engine.begin() as conn:
            assert (await rows.read(conn, 'c1', 't1', task)) == marker
            assert await rows.read(conn, 'c1', 't2', task) is None, 'another tenant sees no marker'
            assert await rows.read(conn, 'c2', 't1', task) is None, 'another client sees no marker'
            assert await rows.read(conn, 'c1', 't1', task + '-x') is None
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_marker_must_name_a_candidate_of_its_own_client_and_workspace(state_db):
    scope, candidate, task = ids()

    async def scenario(engine):
        await root(engine, scope)
        async with engine.begin() as conn:
            for bad in (candidate.model_copy(update={'client_id': 'c2'}), candidate.model_copy(update={'name': 'ws9'})):
                with pytest.raises(GuardViolation):
                    await rows.mark(conn, scope, task, bad)
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_tampered_marker_row_is_refused_not_read_as_no_marker(state_db):
    scope, candidate, task = ids()

    async def scenario(engine):
        await root(engine, scope)
        async with engine.begin() as conn:
            await rows.mark(conn, scope, task, candidate)
        async with engine.begin() as conn:
            await conn.execute(update(build_tasks).where(build_tasks.c.task_id == task).values(sha256='f' * 64))
        async with engine.begin() as conn:
            with pytest.raises(GuardViolation):   # a broken marker must never switch the requirement off
                await rows.read(conn, 'c1', 't1', task)
    state_db.run(scenario)


@pytest.mark.postgres
def test_the_marker_is_not_a_model_reachable_store_and_is_erased_with_the_workspace(state_db):
    from agentogami.hosts.quality_schema import quality_tables
    from agentogami.hosts.task_schema import task_tables
    assert 'build_tasks' not in quality_tables() and 'build_tasks' not in task_tables()
    scope, candidate, task = ids()
    other_scope, other_candidate, other_task = ids()

    async def scenario(engine):
        world = await root(engine, scope)
        await root(engine, other_scope)
        async with engine.begin() as conn:
            await rows.mark(conn, scope, task, candidate)
            await rows.mark(conn, other_scope, other_task, other_candidate)

        async def authorize(conn, _scope):
            pass
        store = QualityHostStore(engine, authorize=authorize)
        pending = await store.compare_world(scope, world, 'cleanup_pending')
        await store.compare_world(scope, pending, 'dropped')      # worlds are dropped before payload erasure
        assert await store.begin_deletion(scope, expected_revision=0) == 1
        assert await store.purge_payloads(scope, expected_revision=1) == 2
        async with engine.begin() as conn:
            assert await rows.read(conn, 'c1', 't1', task) is None
            assert await rows.read(conn, 'c1', 't1', other_task) is not None, 'a foreign workspace keeps its marker'
    state_db.run(scenario)


# the workspace's current golden-set pin -------------------------------------------------------------
def set_manifest(n):
    return make_manifest((case({'answer': f'A{n}'}, input=f'Q{n}'),), settings={})


async def approve_manifest(engine, db_run, manifest, at, scope, *, state='approved', kind='set', spec_hash='spec-1'):
    """An approved set version whose approving operation was admitted at `at` (the real publisher's trail)."""
    payload = manifest.model_dump(mode='json')
    op = f'op-{kind}-{manifest.sha256[:12]}-{scope.workspace_id}'
    async with engine.begin() as conn:
        await conn.execute(tables.runs.insert().values(**db_run.run_row(
            client_id=scope.client_id, tenant_id=scope.tenant_id, run_id=f'run-{op}', status='completed', spec_hash=spec_hash)))
        await conn.execute(tables.operations.insert().values(**db_run.operation_row(
            client_id=scope.client_id, tenant_id=scope.tenant_id, op_id=op, run_id=f'run-{op}', created_at=at)))
        await conn.execute(versions.insert().values(
            client_id=scope.client_id, tenant_id=scope.tenant_id,
            version_key=digest([scope.workspace_id, kind, manifest.sha256]),
            workspace_id=scope.workspace_id, version_id=manifest.sha256, revision=0, kind=kind, payload=payload,
            sha256=manifest.sha256, approval_id='approval-1', op_id=op, state=state))
    return manifest.sha256


@pytest.mark.postgres
def test_the_current_set_pin_is_the_most_recently_approved_set(state_db):
    scope, _, _ = ids()

    async def scenario(engine):
        await root(engine, scope)
        async with engine.begin() as conn:
            assert await current_set_pin(conn, scope) is None, 'no approved set: no pin'
        first = await approve_manifest(engine, state_db, set_manifest(1), T0, scope)
        async with engine.begin() as conn:
            pin = await current_set_pin(conn, scope)
        assert (pin.version_id, pin.sha256) == (first, first)
        second = await approve_manifest(engine, state_db, set_manifest(2), T0 + timedelta(hours=1), scope)
        async with engine.begin() as conn:
            pin = await current_set_pin(conn, scope)
        assert pin.version_id == second != first, 'a newer approved set replaces the pin'
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_quarantined_set_a_case_row_another_workspace_or_a_tie_never_gives_a_pin(state_db):
    scope, _, _ = ids()
    other, _, _ = ids()

    async def scenario(engine):
        await root(engine, scope)
        await root(engine, other)
        one = await approve_manifest(engine, state_db, set_manifest(1), T0, scope)
        await approve_manifest(engine, state_db, set_manifest(2), T0 + timedelta(hours=2), scope, state='quarantined')
        await approve_manifest(engine, state_db, set_manifest(3), T0 + timedelta(hours=3), scope, kind='case')
        await approve_manifest(engine, state_db, set_manifest(4), T0 + timedelta(hours=4), other)
        async with engine.begin() as conn:
            assert (await current_set_pin(conn, scope)).version_id == one, \
                'only an approved set of this workspace counts'
        await approve_manifest(engine, state_db, set_manifest(5), T0, scope)   # at the very same instant as set 1
        async with engine.begin() as conn:
            assert await current_set_pin(conn, scope) is None, 'an ambiguous pin fails closed'
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_set_whose_payload_no_longer_matches_its_digest_gives_no_pin(state_db):
    scope, _, _ = ids()

    async def scenario(engine):
        await root(engine, scope)
        await approve_manifest(engine, state_db, set_manifest(1), T0, scope)
        async with engine.begin() as conn:
            await conn.execute(update(versions).where(versions.c.workspace_id == scope.workspace_id,
                versions.c.kind == 'set').values(payload={'cases': []}))
        async with engine.begin() as conn:
            assert await current_set_pin(conn, scope) is None
    state_db.run(scenario)
