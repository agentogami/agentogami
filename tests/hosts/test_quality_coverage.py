"""04.96 T04.96c at whole-item level (G1): the coverage report is produced from the stored approved cases
and the target spec's configured tiles, on Postgres, through the owner-checked evaluation host."""
import pytest
from sqlalchemy import insert

from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.capabilities.quality.service import version_key
from agentogami.capabilities.quality.tables import versions, workspaces
from starlette.exceptions import HTTPException

from agentogami.contracts import GuardViolation, NotFound
from tests.capabilities.test_quality_report_rollup import V1
from tests.hosts.current_set_fixture import add_current_set
from tests.hosts.test_quality_named_risk import SPEC_TILES, committed, host, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401


def case(tile, **changes):
    return normalize_case({'kind': 'question', 'input': f'Question for {tile}?', 'expected': {'answer': 'A'},
        'difficulty': 'easy', 'source': 'client', 'provenance': 'upload:1', 'tile': tile, 'privacy': 'normal',
        **changes}).model_dump(mode='json')


async def store_cases(engine, wid, *rows, owner='u1'):
    """What QualityService.publish writes for a set: one `case` version row each, the set holding them (the CURRENT set,
    which is what coverage reads, 05.27) and the workspace root."""
    async with engine.begin() as conn:
        await conn.execute(insert(workspaces).values(client_id='c1', tenant_id='t1', workspace_id=wid,
            owner_subject_id=owner, revision=0, state='active'))
        for index, (payload, state) in enumerate(rows):
            version = digest(payload)
            await conn.execute(insert(versions).values(client_id='c1', tenant_id='t1',
                version_key=version_key(wid, 'case', version), workspace_id=wid, version_id=version, revision=0,
                kind='case', payload=payload, sha256=version, approval_id=f'approval-{index}', op_id=f'op-{index}',
                state=state))
        if rows:
            await add_current_set(conn, wid, [payload for payload, _ in rows],
                states={digest(payload): state for payload, state in rows})


@pytest.mark.postgres
def test_a_tile_without_an_approved_case_is_listed_and_a_tile_with_one_is_not(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)   # the committed build's spec configures SPEC_TILES

    async def scenario(engine):
        service = host(engine, products, alice)
        assert await service.configured_tiles(alice, wid) == SPEC_TILES
        await store_cases(engine, wid, (case('knowledge'), 'approved'), (case('actions'), 'quarantined'),
                          (case('not-in-the-spec'), 'approved'))
        report = await service.coverage(alice, wid)
        assert report == {'untested_tiles': ['purpose', 'actions', 'guardrails', 'model'],
                          'untested_evidence_settings': None}   # not tracked; 'knowledge' is covered; quarantined does not count
    state_db.run(scenario)


@pytest.mark.postgres
def test_coverage_is_owner_only_and_empty_before_any_build(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, None)   # no build yet: nothing is configured, so nothing is untested

    async def scenario(engine):
        service = host(engine, products, alice, principal('u2'))
        await store_cases(engine, wid, (case('knowledge'), 'approved'))
        assert await service.coverage(alice, wid) == {'untested_tiles': [], 'untested_evidence_settings': None}
        with pytest.raises((GuardViolation, NotFound, HTTPException)):   # a person who does not own the workspace reads nothing
            await service.coverage(principal('u2'), wid)
    state_db.run(scenario)


@pytest.mark.postgres
def test_an_owner_with_no_quality_workspace_yet_has_every_configured_tile_untested(state_db, owned, monkeypatch):
    """F2: the root row appears at the first staging; before it, coverage is "nothing approved", not an error."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)

    async def scenario(engine):
        report = await host(engine, products, alice).coverage(alice, wid)
        assert report['untested_tiles'] == list(SPEC_TILES)
    state_db.run(scenario)


@pytest.mark.postgres
def test_approved_case_versions_refuses_a_foreign_owner_and_an_inactive_root(state_db):
    """F4: the store-level owner and active checks, independent of the host's own check."""
    from sqlalchemy import update
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import approved_case_versions
    scope = dict(client_id='c1', tenant_id='t1', workspace_id='w-store')

    async def read(engine, subject):
        async with engine.begin() as conn:
            return await approved_case_versions(conn, QualityScope(**scope, subject_id=subject))

    async def scenario(engine):
        assert await read(engine, 'u1') == ()   # no root yet
        await store_cases(engine, 'w-store', (case('knowledge'), 'approved'))
        assert len(await read(engine, 'u1')) == 1
        with pytest.raises(GuardViolation):
            await read(engine, 'u2')            # another person's workspace
        async with engine.begin() as conn:
            await conn.execute(update(workspaces).where(workspaces.c.workspace_id == 'w-store').values(state='deleting'))
        with pytest.raises(GuardViolation):
            await read(engine, 'u1')            # a workspace being deleted
    state_db.run(scenario)
