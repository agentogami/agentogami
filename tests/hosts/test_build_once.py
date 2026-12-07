"""P8 (live d-faq 20261018T032338Z, ws_6d322516e26b): one committed build, one card, no uncertain quality write.

The live run: a stage_quality_set naming draft revision 0 of a draft that never existed raised a GuardViolation inside its
write, so the outcome was "uncertain" and the run stopped; the brain then called brain.build_agent again with the same
spec hash, the client approved a second card, and the workspace held two succeeded build operations for one committed
build, so every publication answered "requires the client's approval of the committed build" from then on.

Here: building the committed design again is a no-op answered before any operation or card exists; a workspace that
already holds several build operations of its one committed build publishes under the most recently decided valid
approval; staging needs no build and runs beside a pending build card; a draft revision that does not match and a build
record that cannot be proven are bare named refusals with no effect. No live model: the designer is scripted.
"""
import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import insert, select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card, build_call, built, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.capabilities.quality.tables import drafts, versions
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

SET = {'cases': [CASE], 'settings': {}}


def _set_calls(wid, draft='first'):
    base = {'workspace_id': wid, 'draft_id': draft, 'payload': SET}
    return [ToolCall('stage_quality_set', {**base, 'expected_revision': None}), Text('Drafted'),
            ToolCall('approve_quality_set', {**base, 'expected_revision': 0}), Text('Published')]


async def _work(api, wid):
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200


async def _rows(kernel, table, **where):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(table).where(*(table.c[name] == value for name, value in where.items()))
                )).mappings().all()


@pytest.mark.postgres
def test_building_the_committed_design_again_asks_no_second_card_and_publishing_still_works(
        brain_api_db, brain_client, tmp_path):
    """(1a) the second brain.build_agent with the committed build's spec hash is answered at preparation: the committed
    receipt, no operation, no card. Approving the first card recorded the shown default audience (live P7), which bumps
    that choice's revision only; that is bookkeeping, not a new agent. The set then publishes under the first approval."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    build = build_call(products, wid)
    model = CensusTransport('anthropic', [build, Text('Built'), build, Text('Already built'), *_set_calls(wid)])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            card = await built(api, kernel, wid, 'once-build')
            again = await _turn(api, kernel, wid, 'once-again')
            shown = json.dumps(_results(model)[-1])
            assert 'this design is already the committed build of this workspace' in shown, shown
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'a second build card'
            assert (await kernel.runtime.result(again, _who(settings.client_id))).status.value == 'completed'
            assert len(await _rows(kernel, tables.operations, tool='brain.build_agent', resource_key=f'brain:workspace:{wid}')) == 1
            await _turn(api, kernel, wid, 'once-stage')
            await _turn(api, kernel, wid, 'once-publish')
            published = await _rows(kernel, versions, workspace_id=wid)
            assert {row['kind'] for row in published} == {'case', 'set'}
            assert all(row['approval_id'] == card['approval_id'] for row in published)
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('tamper', [None, 'latest_invalid', 'all_invalid'])
def test_a_workspace_built_twice_with_the_same_spec_publishes_under_its_latest_build_approval(
        brain_api_db, brain_client, tmp_path, tamper):
    """(1b) the live workspace's record: two succeeded build operations (two consumed card approvals) whose receipt keys
    resolve to the same committed build. The publication is authorized, deterministically, by the most recently decided
    valid approval; the other one stays as it was. Review: when the latest is invalid (another person decided it) the
    older valid one authorizes; when none is valid the publication is refused by name."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), *_set_calls(wid)])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            card = await built(api, kernel, wid, 'twice-build')
            # the second build of the same spec, as the live run left it (written as data: the no-op prevents it now)
            [first] = await _rows(kernel, tables.operations, tool='brain.build_agent', resource_key=f'brain:workspace:{wid}')
            [approval] = await _rows(kernel, tables.approvals, approval_id=card['approval_id'])
            second_op, second_approval = str(uuid.uuid4()), uuid.uuid4().hex
            async with kernel.host.engine.begin() as conn:
                await conn.execute(insert(tables.operations).values({**first, 'op_id': second_op,
                    'tool_call_id': 'second-build', 'idempotency_key': 'second-build', 'approval_id': second_approval}))
                await conn.execute(insert(tables.approvals).values({**approval, 'approval_id': second_approval,
                    'op_id': second_op, 'decided_at': approval['decided_at'] + timedelta(minutes=1)}))
            store = products.owned(_who(settings.client_id), wid)
            with store.writer(wid):
                status = store.status(wid)
                [receipt] = status['build_keys'].values()
                status['build_keys']['second-build'] = receipt
                store._write_status(wid, status)
            invalid = {None: (), 'latest_invalid': (second_approval,), 'all_invalid': (second_approval, card['approval_id'])}
            async with kernel.host.engine.begin() as conn:
                for approval_id in invalid[tamper]:
                    await conn.execute(update(tables.approvals).where(tables.approvals.c.approval_id == approval_id)
                        .values(decided_by='u2'))
            await _turn(api, kernel, wid, 'twice-stage')
            await _turn(api, kernel, wid, 'twice-publish')
            shown = json.dumps(_results(model)[-1])
            published = await _rows(kernel, versions, workspace_id=wid)
            if tamper == 'all_invalid':
                assert "requires the client's approval of the committed build" in shown, shown
                assert not published
                return
            assert "requires the client's approval of the committed build" not in shown, shown
            assert {row['kind'] for row in published} == {'case', 'set'}
            expected = card['approval_id'] if tamper == 'latest_invalid' else second_approval
            assert all(row['approval_id'] == expected for row in published), 'not the latest decided valid approval'
    run_async(scenario())


@pytest.mark.postgres
def test_a_build_and_a_stage_in_one_batch_leave_no_uncertain_outcome(brain_api_db, brain_client, tmp_path):
    """(2) staging a draft needs no committed build: called in the same assistant message as brain.build_agent, the stage
    writes its draft while the build waits on its card, and nothing is left uncertain. After the card, the set publishes."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    build = build_call(products, wid)
    base = {'workspace_id': wid, 'draft_id': 'batch', 'payload': SET}
    model = CensusTransport('anthropic', [
        ToolCall(build.name, build.args, also=(('stage_quality_set', {**base, 'expected_revision': None}),)),
        Text('Built and drafted'),
        ToolCall('approve_quality_set', {**base, 'expected_revision': 0}), Text('Published')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            assert (await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                json={'profile': 'act', 'expected_revision': 0})).status_code == 200
            run = await _turn(api, kernel, wid, 'batch-build')
            [draft] = await _rows(kernel, drafts, workspace_id=wid)
            assert (draft['state'], draft['revision']) == ('draft', 0)
            statuses = {row['tool']: row['status'] for row in await _rows(kernel, tables.operations, run_id=run)}
            assert statuses == {'brain.build_agent': 'awaiting_approval', 'stage_quality_set': 'succeeded'}, statuses
            card = await approve_card(api, kernel, run, 'batch-card')
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
            await _turn(api, kernel, wid, 'batch-publish')
            published = await _rows(kernel, versions, workspace_id=wid)
            assert {row['kind'] for row in published} == {'case', 'set'}
            assert all(row['approval_id'] == card['approval_id'] for row in published)
            assert not [row for row in await _rows(kernel, tables.operations, client_id=settings.client_id)
                        if row['status'] == 'unknown']
    run_async(scenario())


@pytest.mark.postgres
def test_a_stage_naming_a_revision_of_a_draft_that_does_not_exist_is_a_named_refusal(brain_api_db, brain_client, tmp_path):
    """(2) the live failure itself: stage_quality_set with expected_revision 0 for a draft that was never written. The
    refusal names it, nothing is written, the operation failed with no effect and the run goes on."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'never',
        'payload': SET, 'expected_revision': 0}), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            run = await _turn(api, kernel, wid, 'never-stage')
            shown = json.dumps(_results(model)[-1])
            assert "quality draft revision is unavailable: no draft 'never' exists" in shown, shown
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
            [op] = await _rows(kernel, tables.operations, run_id=run)
            assert op['status'] == 'failed'
            assert not await _rows(kernel, drafts, workspace_id=wid)
            from agentogami.capabilities.quality.tables import workspaces
            assert not await _rows(kernel, workspaces, workspace_id=wid), 'the refused stage rolled its root back too'
    run_async(scenario())


@pytest.mark.postgres
def test_a_build_record_that_cannot_be_proven_is_a_named_refusal_with_no_effect(brain_api_db, brain_client, tmp_path):
    """(2) where a quality tool needs the committed build, a record that cannot prove one (here the binding names a build
    whose receipt is gone) is a bare named refusal: no version, the operation failed with no effect, the run goes on."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), *_set_calls(wid)])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            await built(api, kernel, wid, 'unproven-build')
            await _turn(api, kernel, wid, 'unproven-stage')
            store = products.owned(_who(settings.client_id), wid)
            with store.writer(wid):
                status = store.status(wid)
                status['build_keys'] = {}
                store._write_status(wid, status)
            run = await _turn(api, kernel, wid, 'unproven-publish')
            shown = json.dumps(_results(model)[-1])
            assert 'requires a current committed kernel build' in shown, shown
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
            [op] = await _rows(kernel, tables.operations, run_id=run)
            assert op['status'] == 'failed'
            assert not await _rows(kernel, versions, workspace_id=wid)
    run_async(scenario())
