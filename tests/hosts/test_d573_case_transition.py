"""fix 2 (the gap the class test left open): transition_quality_case required the case version's sha256 and expected
revision, which no tool showed the brain.

Now the brain names the case by the id read_agent_quality lists (`version_id`); the host fills the version's sha256 and revision
from the case's current version when the call is prepared, and binds the current set the case is in. The client's card binds all of
it (the preconditions its approval hashes). If the set changed after the card was shown, the transition is refused by name and
nothing changes; a case of no current set, a version that changed or a state it cannot go to is refused before any card.

No live model: the designer is scripted (CensusTransport); Postgres is the real store.
"""
import json

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from test_brain_mounting_union import _turn
from test_quality_case_lifecycle import _decide, _published, _resume
from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.tables import versions
from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres


async def _row(kernel, key):
    async with kernel.host.engine.connect() as conn:
        return dict((await conn.execute(select(versions).where(versions.c.version_key == key))).mappings().one())


async def _stored(kernel, run):
    async with kernel.host.engine.connect() as conn:
        return json.dumps([row.payload for row in (await conn.execute(select(tables.messages.c.payload).where(
            tables.messages.c.run_id == run))).all()])


def test_the_transition_schema_asks_for_the_case_id_and_the_state_only():
    """The schema the model reads asks for the case id and the state only; `apart_from_build` is there to be left out (a question that goes
    with a coming build stands on the build's own card)."""
    from agentogami.capabilities.quality.tools import CaseTransitionRequest
    schema = CaseTransitionRequest.model_json_schema()
    assert set(schema['properties']) == {'version_id', 'state', 'apart_from_build'} and set(schema['required']) == {'version_id', 'state'}
    assert 'read_agent_quality' in schema['properties']['version_id']['description']


def test_a_transition_by_the_listed_id_alone_is_carried_out_on_the_clients_card(brain_api_db, brain_client, tmp_path):
    """Plant: put sha256 and expected_revision back as required and the call is refused by validation (the brain cannot read
    them). The second transition's revision (1) comes from the host, not from the model."""
    action = {}

    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))

    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition, Text('Quarantined'), transition,
                                                                     Text('Retired')]) as (
                api, kernel, products, scope, reader, case, manifest):
            listed = digest(case['payload'])   # the id read_agent_quality's current_set lists
            assert listed == case['version_id'] == case['sha256']
            for state, revision in (('quarantined', 1), ('retired', 2)):
                action.update(version_id=listed, state=state)
                run = await _turn(api, kernel, scope.workspace_id, 'by-id-' + state)
                [pending] = (await api.get('/api/approvals', headers=_headers())).json()
                assert pending['args'] == {'version_id': listed, 'state': state}, pending['args']
                await _decide(api, kernel)
                await _resume(kernel)
                row = await _row(kernel, case['version_key'])
                assert (row['state'], row['revision']) == (state, revision), row
                async with kernel.host.engine.connect() as conn:
                    op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().one()
                assert op['status'] == 'succeeded'
                assert (op['preconditions']['sha256'], op['preconditions']['expected_revision']) == (listed, revision - 1)
                assert op['preconditions']['set_version'] == manifest['version_id'], 'the card binds the set it was decided on'
    run_async(scenario())


def test_a_set_changed_after_the_card_was_shown_refuses_the_transition_by_name_and_changes_nothing(
        brain_api_db, brain_client, tmp_path):
    """Plant: drop the set comparison in `transition_case` and the case is quarantined on a card shown for another set."""
    action = {}

    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))

    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition, Text('Refused')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(version_id=case['version_id'], state='quarantined')
            run = await _turn(api, kernel, scope.workspace_id, 'set-changed')
            # while the card waits, a newer set is published (its approving operation is the newest: the current set pin)
            async with kernel.host.engine.begin() as conn:
                op = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().one()
                payload = {**manifest['payload'], 'settings': {**manifest['payload']['settings'], 'pass_threshold': 0.5}}
                newer = digest(payload)
                await conn.execute(versions.insert().values(
                    client_id=manifest['client_id'], tenant_id=manifest['tenant_id'], workspace_id=scope.workspace_id,
                    version_key=digest([scope.workspace_id, 'set', newer]), version_id=newer, kind='set', revision=0,
                    payload=payload, sha256=newer, approval_id=manifest['approval_id'], op_id=op['op_id'], state='approved'))
            await _decide(api, kernel)
            await _resume(kernel)
            assert "the test set changed after the client's card was shown" in await _stored(kernel, run)
            row = await _row(kernel, case['version_key'])
            assert (row['state'], row['revision']) == ('approved', 0), 'nothing changed'
            async with kernel.host.engine.connect() as conn:
                status = (await conn.execute(select(tables.operations.c.status).where(
                    tables.operations.c.run_id == run))).scalar_one()
                run_status = (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == run))).scalar_one()
            assert status == 'failed' and run_status == 'completed', (status, run_status)
    run_async(scenario())
