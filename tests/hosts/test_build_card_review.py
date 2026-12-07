"""Review of g/g2/P8 (REQUEST CHANGES, probes ~/agentogami-temp/claude-gates/stage5/brain-p11-g4-review2/).

HIGH-1 (since (2) the server refuses a peer's decision, test_a_peer_reads_the_owners_build_card_but_cannot_decide_it;
the projections below stay the owner's by construction): the build card's projections (the exact-spec approval, the shown choices, and with them the purpose
confirmation) are the workspace OWNER's: another person of the client who decides the card (bob, role client) builds the
agent, but records none of them, and the build approval then authorizes nothing. A session-grant build records none.
HIGH-2: the binding names its own build manifest, so the same design rebuilt for a changed purpose line (a second
manifest with the same spec_ref and source hash) stays readable and publishes under the new card.
MEDIUM-3: the purpose counts as confirmed by the build only when the built spec is approved, and only while S1 is the line
the card showed. No live model: the designer is scripted.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from stated_view import newest
from agentogami.kernel.context.tail import REPLACES
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card, build_call, built, configured
from tests.capabilities.test_quality_sets import CASE
from agentogami.contracts import SpecRef
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

SET = {'cases': [CASE], 'settings': {}}
PURPOSE = 'An FAQ helper that answers Blue Door Cafe customers about hours and delivery'


def _set_calls(wid, draft='first'):
    base = {'workspace_id': wid, 'draft_id': draft, 'payload': SET}
    return [ToolCall('stage_quality_set', {**base, 'expected_revision': None}), Text('Drafted'),
            ToolCall('approve_quality_set', {**base, 'expected_revision': 0}), Text('Published')]


async def _work(api, wid):
    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
        json={'selected_mode': 'work'})).status_code == 200


def _purpose(products, wid, text=PURPOSE):
    # a needs file without [S] statements is its own purpose line (records.purpose_of), so a test can change it
    products.store().write_file(wid, 'needs/user-needs.md', f'{text}\n', authority='brain')


def _approved(products, settings, wid):
    from agentogami.hosts.spec_approval import spec_approval_state
    store = products.owned(_who(settings.client_id), wid)
    return spec_approval_state(store, wid, _who(settings.client_id),
                               SpecRef.model_validate(store.status(wid)['spec_ref'])).approved


@pytest.mark.postgres
def test_a_peer_reads_the_owners_build_card_but_cannot_decide_it(brain_api_db, brain_client, tmp_path):
    """Only the person who
    started the build, or an administrator, decides its card. The peer still lists it; the decision is refused by name
    at the server, with the card untouched and nothing built; the owner's own approval then builds it, and it is the
    owner's exact-spec approval."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    _purpose(products, wid)
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), *_set_calls(wid)])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            run = await _turn(api, kernel, wid, 'peer-build')
            [card] = (await api.get('/api/approvals', headers=_headers('bob'))).json()   # the peer can read it
            for decision in ('deny', 'approve'):
                refused = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers('bob'),
                    json={'decision': decision, 'revision': card['revision']})
                assert refused.status_code == 403, refused.text
                assert 'u2' in refused.json()['detail'] and 'brain.build_agent' in refused.json()['detail']
            [still] = (await api.get('/api/approvals', headers=_headers())).json()
            assert (still['approval_id'], still['status'], still['revision']) == (card['approval_id'], 'pending', card['revision'])
            assert not products.store().status(wid).get('spec_ref'), 'nothing was built by the refused decisions'
            decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                json={'decision': 'approve', 'revision': card['revision']})
            assert decided.status_code == 200, decided.text
            [lease] = await kernel.runtime.claim('peer-card', 1)
            assert lease.run_id == run
            await kernel.runtime.execute(lease)
            assert products.store().status(wid).get('spec_ref'), 'the owner-approved build committed'
            assert _approved(products, settings, wid), "the owner's own decision is the exact-spec approval"
    run_async(scenario())


@pytest.mark.postgres
def test_a_session_grant_build_records_no_spec_approval_and_no_purpose(brain_api_db, brain_client, tmp_path):
    """The owner approves the first card for the session; a changed design is then built under that grant, with no
    card of its own: the new build records no exact-spec approval, and its purpose line is not a confirmation."""
    import hashlib
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    _purpose(products, wid)
    changed = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, briefly.',
                          'dials': {'max_cost_usd': 0.5}})

    async def rebuild(_):
        products.store().write_file(wid, 'design/proposed-spec.json', changed, authority='brain')
        return ToolCall('brain.build_agent', {'workspace_id': wid,
            'spec_hash': 'sha256:' + hashlib.sha256(changed.encode()).hexdigest()})
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), rebuild, Text('Rebuilt')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            run = await _turn(api, kernel, wid, 'grant-build')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                json={'decision': 'approve_for_session', 'revision': card['revision']})
            assert decided.status_code == 200, decided.text
            [lease] = await kernel.runtime.claim('grant-card', 1)
            await kernel.runtime.execute(lease)
            first = products.store().status(wid)['spec_ref']
            assert _approved(products, settings, wid), "the owner's own card is the exact-spec approval"
            await _turn(api, kernel, wid, 'grant-rebuild')
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'the grant built it, no card'
            assert products.store().status(wid)['spec_ref'] != first
            assert not _approved(products, settings, wid), 'a session-grant build is not an exact-spec approval'
            # The earlier statement stays in the history; the newest design phases says that it replaces it, without the line
            current = newest(model.requests[-1].body)['design-phases']
            assert 'Purpose confirmed by the client.' not in current.split('</design-phases-')[0]
            assert REPLACES in current.split('\n')[1], current   # The newest statement replaces the earlier one
    run_async(scenario())


@pytest.mark.postgres
def test_the_build_confirms_only_the_purpose_line_its_card_showed(brain_api_db, brain_client, tmp_path):
    """MEDIUM-3 / stale S1: after the owner's card, the purpose is confirmed; once S1 changes, it is not, until a card
    shows the new line."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    _purpose(products, wid)
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'), Text('Hello'), Text('Hello')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            await built(api, kernel, wid, 'purpose-build')
            await _turn(api, kernel, wid, 'purpose-same')
            assert 'Purpose confirmed by the client.' in newest(model.requests[-1].body)['design-phases']
            _purpose(products, wid, PURPOSE + ' and staff')
            await _turn(api, kernel, wid, 'purpose-changed')
            # The earlier statement stays in the history; the newest design phases says that it replaces it, without the line
            current = newest(model.requests[-1].body)['design-phases']
            assert 'Purpose confirmed by the client.' not in current.split('</design-phases-')[0]
            assert REPLACES in current.split('\n')[1], current   # The newest statement replaces the earlier one
    run_async(scenario())


@pytest.mark.postgres
def test_a_rebuild_for_a_changed_purpose_line_stays_readable_and_publishes_under_its_card(
        brain_api_db, brain_client, tmp_path):
    """HIGH-2 (probe test_probe_rebuild.py): the same design rebuilt after S1 changed writes a second manifest with the
    same spec_ref and source hash; the binding names the new one, so the committed build is read and the set publishes
    under the second card."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    _purpose(products, wid)
    build = build_call(products, wid)
    model = CensusTransport('anthropic', [build, Text('Built'), build, Text('Rebuilt'), *_set_calls(wid)])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await _work(api, wid)
            first = await built(api, kernel, wid, 'purpose-rebuild')
            ref = products.store().status(wid)['spec_ref']
            _purpose(products, wid, PURPOSE + ' and staff')
            run = await _turn(api, kernel, wid, 'purpose-rebuild-again')
            second = await approve_card(api, kernel, run, 'purpose-rebuild-card')
            assert second['approval_id'] != first['approval_id']
            status = products.store().status(wid)
            assert status['spec_ref'] == ref, 'the same spec, a second manifest'
            from agentogami.hosts.committed_build import build_manifests, read_committed_build
            store = products.owned(_who(settings.client_id), wid)
            with store.writer(wid):
                assert len([m for m in build_manifests(store, wid) if m['spec_ref'] == ref]) == 2
                _, _, manifest = read_committed_build(store, wid, _who(settings.client_id), store.status(wid),
                                                      client_root=kernel.client.root)
            assert manifest['purpose']['text'].strip() == PURPOSE + ' and staff'
            await _turn(api, kernel, wid, 'purpose-stage')
            await _turn(api, kernel, wid, 'purpose-publish')
            from sqlalchemy import select
            from agentogami.capabilities.quality.tables import versions
            async with kernel.host.engine.connect() as conn:
                published = (await conn.execute(select(versions).where(versions.c.workspace_id == wid))).mappings().all()
            assert published and all(row['approval_id'] == second['approval_id'] for row in published), \
                json.dumps(_results(model)[-1])
    run_async(scenario())


def test_same_build_is_the_built_values_not_the_choice_records():
    """P8 (1a) as reviewed: only bookkeeping (a choice record's revision/actor) is ignored; a changed built profile, a
    changed purpose line or a changed self-test cap is a new build."""
    from agentogami.hosts.buildspec_destination import _same_build
    base = {'source_hash': 's', 'spec': {'profile': 'act', 'audience': 'customer'},
            'build_profile': {'profile': 'act', 'revision': 0, 'actor': None},
            'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None},
            'purpose': {'text': 'p', 'subject_ref': 'r'}, 'self_test_cap': {'amount': 1, 'currency': 'USD'}}
    recorded = {**base, 'build_profile': {'profile': 'act', 'revision': 1, 'actor': {'subject_id': 'u1'}},
                'build_audience': {'audience': 'customer', 'revision': 1, 'actor': {'subject_id': 'u1'}}}
    assert _same_build(recorded, base)
    assert not _same_build({**base, 'spec': {'profile': 'assist', 'audience': 'customer'}}, base)
    assert not _same_build({**base, 'purpose': {'text': 'q', 'subject_ref': 's'}}, base)
    assert not _same_build({**base, 'self_test_cap': {'amount': 2, 'currency': 'USD'}}, base)
