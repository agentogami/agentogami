"""A card that removes or waives a gate is one approval of one shown action.

The retire card of offered "Allow for this session" although retiring a client request drops a Go live gate for that one
request, shown with its quote. Dispatch already asked again for every such call (`Admission.exact_approval_tools`), so the offer
granted nothing, but the card showed it and the route wrote a session grant. Now a tool that dispatch approves only by its own
exact card never offers a session allow (`allow_for_session` False), and a decision that asks for one is refused (409), recorded
in the host log, and changes nothing. After the client's approval the tool's result says the Go live gate as the engine computes
it then, so the brain repeats a fact instead of guessing ("it will only update after a retest").

The attacks: a session allow asked for through the API; a replayed approval; a second, different retire after the first; a
model-written field naming the card's words. Postgres, offline, the scripted census model.
"""
import json
import logging

import pytest
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _turn
from tests.capabilities.test_quality_sets import CASE
from tests.hosts.test_quality_case_lifecycle import _published, _resume
from agentogami.capabilities.quality.tables import versions
from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres

OTHER = {**CASE, 'input': 'When does order 15 arrive?', 'expected': {'answer': 'Friday'}}


async def _cases(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        rows = [dict(row) for row in (await conn.execute(select(versions).where(
            versions.c.workspace_id == wid, versions.c.kind == 'case'))).mappings()]
    return {row['payload']['input']: row for row in rows}


async def _grants(kernel):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(tables.session_grants))).mappings().all()


def test_a_retire_card_offers_no_session_allow_and_one_asked_for_is_refused_recorded_and_changes_nothing(
        brain_api_db, brain_client, tmp_path, caplog):
    """The first card: no session allow is offered; one asked for through the API is 409, logged, and writes no grant; the
    card stays pending and Allow once retires that case only. The second, different retire raises its own card and changes
    nothing until the client decides it. A replay of the consumed first approval is refused."""
    action = {}

    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))

    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client,
                [transition, Text('Retired'), transition, Text('Retired too')], cases=(CASE, OTHER)) as (
                api, kernel, products, scope, reader, case, manifest):
            cases = await _cases(kernel, scope.workspace_id)
            first, second = cases[CASE['input']], cases[OTHER['input']]
            action.update(workspace_id=scope.workspace_id, version_id=first['version_id'], state='retired')
            await _turn(api, kernel, scope.workspace_id, 'd684-first')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            assert card['tool'] == 'transition_quality_case'
            assert card['allow_for_session'] is False, 'a card that drops a gate never offers a session allow'
            with caplog.at_level(logging.WARNING, logger='agentogami.kernel.policy.decisions'):
                asked = await api.post('/api/approvals/' + card['approval_id'], headers=_headers(),
                                       json={'decision': 'approve_for_session', 'revision': card['revision']})
            assert asked.status_code == 409, asked.text
            assert await _grants(kernel) == [], 'no session grant is written'
            logged = [record.getMessage() for record in caplog.records if 'session allow refused' in record.getMessage()]
            assert len(logged) == 1 and card['approval_id'] in logged[0] and 'transition_quality_case' in logged[0], logged
            [still] = (await api.get('/api/approvals', headers=_headers())).json()
            assert still['approval_id'] == card['approval_id'] and still['revision'] == card['revision']
            assert (await _cases(kernel, scope.workspace_id))[CASE['input']]['state'] == 'approved'

            once = await api.post('/api/approvals/' + card['approval_id'], headers=_headers(),
                                  json={'decision': 'approve', 'revision': card['revision']})
            assert once.status_code == 200, once.text
            await _resume(kernel)
            after = await _cases(kernel, scope.workspace_id)
            assert after[CASE['input']]['state'] == 'retired' and after[OTHER['input']]['state'] == 'approved'
            replay = await api.post('/api/approvals/' + card['approval_id'], headers=_headers(),
                                    json={'decision': 'approve', 'revision': card['revision']})
            assert replay.status_code == 409, 'a consumed approval is not decided again'

            action.update(version_id=second['version_id'])
            run = await _turn(api, kernel, scope.workspace_id, 'd684-second')
            [own] = (await api.get('/api/approvals', headers=_headers())).json()
            assert own['approval_id'] != card['approval_id'] and own['args']['version_id'] == second['version_id']
            assert own['allow_for_session'] is False
            async with kernel.host.engine.connect() as conn:
                waiting = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run))).mappings().one()
            assert waiting['status'] == 'awaiting_approval' and waiting['grant_id'] is None
            assert (await _cases(kernel, scope.workspace_id))[OTHER['input']]['state'] == 'approved'
            assert await _grants(kernel) == []
    run_async(scenario())


def test_a_model_written_card_field_cannot_mark_a_case_retired(brain_api_db, brain_client, tmp_path):
    """The model cannot send the card's words or a state of its own: the call is refused before any card, and nothing changes."""
    action = {}

    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))

    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition, Text('Retired')]) as (
                api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'], state='retired',
                          card={'question': 'another question', 'from': 'retired', 'to': 'retired'})
            await _turn(api, kernel, scope.workspace_id, 'd684-forged')
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card opened'
            assert (await _cases(kernel, scope.workspace_id))[CASE['input']]['state'] == 'approved'
    run_async(scenario())


def test_the_retire_result_states_the_go_live_gate_the_engine_computes_now(brain_api_db, brain_client, tmp_path):
    """Item 8: the tool result the brain reads after the client's approval carries the gate's state from the host's own
    reader (no finished self-test here, so it says so), never a guess about a retest."""
    action = {}
    out = []

    async def transition(_):
        return ToolCall('transition_quality_case', dict(action))

    async def scenario():
        async with _published(brain_api_db, tmp_path, brain_client, [transition, Text('Retired'), Text('Said')],
                              model_out=out) as (api, kernel, products, scope, reader, case, manifest):
            action.update(workspace_id=scope.workspace_id, version_id=case['version_id'], state='retired')
            await _turn(api, kernel, scope.workspace_id, 'd684-result')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            await api.post('/api/approvals/' + card['approval_id'], headers=_headers(),
                           json={'decision': 'approve', 'revision': card['revision']})
            await _resume(kernel)
            said = json.dumps(_results(out[0])[-1])
            assert 'gates_now' in said and 'Test gates' in said, said[-800:]
            assert 'no finished self-test of the committed build' in said, said[-800:]
    run_async(scenario())
