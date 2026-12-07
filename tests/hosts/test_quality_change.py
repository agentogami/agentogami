"""amendment (root, option T): a later set or fixture version of a build is the client's own exact card.

The client's build approval authorizes the FIRST set version and the FIRST fixture version of that build (review M2).
A changed one (the Quality tab's edit, 05.55's promotion of feedback into the set) is published with
publish_quality_change: ApprovalAlways, the packaged reviewer rule role client, and the host requires that consumed
approval of exactly this call; the new version names it. A change before the build's first version is refused by name,
with no effect. No live model: the designer is scripted.
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import api_db, no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_native import approve_card, build_call, built, configured
from tests.capabilities.test_quality_sets import CASE, FIXTURE
from agentogami.capabilities.quality.tables import versions
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from sqlalchemy import select

FIRST = {'set': {'cases': [CASE], 'settings': {}}, 'fixture': FIXTURE}

def _case_id(case):
    from agentogami.capabilities.quality.models import digest, normalize_case
    return digest(normalize_case(case))


# review 1 of fix/live-round1b: a change keeps every case of the published set it does not name, so the edit names CASE in removes
CHANGED = {'set': {'cases': [{**CASE, 'expected': {'answer': 'Changed'}}], 'settings': {}, 'removes': [_case_id(CASE)]},
           'fixture': {**FIXTURE, 'provenance': 'another made-up world'}}


async def _versions(kernel, wid, kind):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(versions).where(versions.c.workspace_id == wid, versions.c.kind == kind))
                ).mappings().all()


@pytest.mark.postgres
@pytest.mark.parametrize('kind', ['set', 'fixture'])
def test_a_change_after_the_first_version_is_published_under_the_clients_own_card(brain_api_db, brain_client, tmp_path,
                                                                                  kind):
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    base = {'workspace_id': wid, 'draft_id': 'edited'}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_' + kind, {**base, 'payload': FIRST[kind], 'expected_revision': None}), Text('D'),
        ToolCall('approve_quality_' + kind, {**base, 'payload': FIRST[kind], 'expected_revision': 0}), Text('First'),
        ToolCall('stage_quality_' + kind, {**base, 'payload': CHANGED[kind], 'expected_revision': 1}), Text('D'),
        ToolCall('publish_quality_change', {**base, 'payload': CHANGED[kind], 'expected_revision': 2, 'kind': kind}),
        Text('Changed')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            build = await built(api, kernel, wid, 'change-build')
            for name in ('stage', 'first', 'restage'):
                await _turn(api, kernel, wid, 'change-' + name)
            [first] = await _versions(kernel, wid, kind)
            assert first['approval_id'] == build['approval_id']
            run = await _turn(api, kernel, wid, 'change-publish')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert pending['run_id'] == run and pending['tool'] == 'publish_quality_change', pending
            assert len(await _versions(kernel, wid, kind)) == 1, 'published before the card'
            card = await approve_card(api, kernel, run, 'change-card')
            shown = json.dumps(_results(model)[-1])
            published = {row['version_id']: row for row in await _versions(kernel, wid, kind)}
            assert len(published) == 2, shown
            assert published[first['version_id']] == first, 'the first version is untouched'
            [changed] = [row for key, row in published.items() if key != first['version_id']]
            assert changed['approval_id'] == card['approval_id'] != build['approval_id']
            assert changed['version_id'] in shown
            async with kernel.host.engine.connect() as conn:
                [op] = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run))).mappings().all()
            assert (op['tool'], op['status'], op['approval_id']) == ('publish_quality_change', 'succeeded', card['approval_id'])
            # P11: the change serves the build it was approved under (eval_run admission and the status line read this)
            from agentogami.hosts.build_approval import version_approvals
            async with kernel.host.engine.connect() as conn:
                served = await version_approvals(conn, settings.client_id, 't1', wid, kind, changed['version_id'])
            assert build['approval_id'] in served, served
    run_async(scenario())


@pytest.mark.postgres
def test_a_change_before_the_builds_first_version_is_refused_by_name(brain_api_db, brain_client, tmp_path):
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    base = {'workspace_id': wid, 'draft_id': 'early', 'payload': FIRST['set']}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {**base, 'expected_revision': None}), Text('D'),
        ToolCall('publish_quality_change', {**base, 'expected_revision': 0, 'kind': 'set'}), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'early-build')
            await _turn(api, kernel, wid, 'early-stage')
            run = await _turn(api, kernel, wid, 'early-change')
            await approve_card(api, kernel, run, 'early-card')
            assert 'quality set change requires the first version of this build' in json.dumps(_results(model)[-1])
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
            assert not await _versions(kernel, wid, 'set')
    run_async(scenario())


@pytest.mark.postgres
def test_p97f_a_rebuilds_first_set_keeps_the_last_sets_cases_and_a_change_after_it_keeps_them_too(brain_api_db, brain_client, tmp_path):
    """P97f on the real host (round 14, run 6: the brain wrote a new case set at every rebuild). Build 1 publishes its set. Build 2's
    first set is staged without them: the draft holds them too, and the receipt says how many; the brain approves it by its sha256 (it
    never saw the added content), and the published set pins all of them. C2: ALL of them, the case no fix cites too (before C2 only
    the cited and the failed ones came back, and the set shrank), the cited one ahead of the other. Live round 1, row 9: a set staged
    AFTER the build holds its first one (a change, published on the client's card) keeps the current set's cases too; before, it
    held exactly what was sent, and the live brain's one-case change dropped 11 published cases with no word to anyone."""
    import hashlib
    from agentogami.capabilities.quality.models import digest, normalize_case
    from agentogami.capabilities.quality.service import draft_key
    from agentogami.capabilities.quality.tables import drafts
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    one, two = {**CASE, 'input': 'Where is order 15?'}, {**CASE, 'input': 'Where is order 16?'}
    first = {'cases': [CASE, one], 'settings': {}}
    cites = digest(normalize_case(one))      # a fix of the designer cites it: the rebuild keeps it ahead of the other
    second_build = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Answer the supplied case, again.', 'dials': {'max_cost_usd': 0.5}})
    shared = {}

    def approve_by_sha(name):
        async def call(_):
            async with shared['kernel'].host.engine.connect() as conn:
                row = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', name)))).mappings().one()
            return ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': name, 'expected_revision': 0,
                                                    'sha256': row['sha256']})
        return call
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'one', 'payload': first, 'expected_revision': None}), Text('D'),
        ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'one', 'payload': first, 'expected_revision': 0}), Text('First'),
        ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + hashlib.sha256(second_build.encode()).hexdigest()}),
        Text('Rebuilt'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'two', 'payload': {'cases': [two], 'settings': {}},
                                       'expected_revision': None}), Text('D'),
        approve_by_sha('two'), Text('Second'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'three', 'payload': {'cases': [two], 'settings': {}},
                                       'expected_revision': None}), Text('D3')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            shared['kernel'] = kernel
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'keep-build-1')
            for name in ('stage-1', 'approve-1'):
                await _turn(api, kernel, wid, 'keep-' + name)
            products.store().write_file(wid, 'design/proposed-spec.json', second_build, authority='brain')
            seed_draft(products, wid, cites)
            await approve_card(api, kernel, await _turn(api, kernel, wid, 'keep-build-2'), 'rebuild')
            await _turn(api, kernel, wid, 'keep-stage-2')
            receipt = json.loads(_results(model)[-1]['content'][0]['text'])
            assert receipt['regression_cases']['kept_from_earlier_sets'] == 2 and receipt['regression_cases']['left_out'] == 0, receipt
            async with kernel.host.engine.connect() as conn:
                draft = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'two')))).mappings().one()
            held = [item['input'] for item in draft['payload']['cases']]
            # The carried cases follow in one canonical order (by id); the rank (cited ahead of the other) decides only which
            # fit in a full set (tests/capabilities/test_p97f_comparable_evaluations.py), so a later report cannot change the draft
            carried = [item['input'] for item in sorted(({**CASE, 'input': 'Where is order 15?'}, CASE),
                                                        key=lambda item: digest(normalize_case(item)))]
            assert held == ['Where is order 16?', *carried], 'the new case, then both earlier cases: none is dropped'
            assert draft['sha256'] == digest(draft['payload']), 'the draft is exactly what the receipt names'
            await _turn(api, kernel, wid, 'keep-approve-2')
            sets = await _versions(kernel, wid, 'set')
            cases = await _versions(kernel, wid, 'case')
            assert sorted(len(row['payload']['cases']) for row in sets) == [2, 3], 'the first set (CASE, one) and the second (two, one, CASE)'
            assert all(any(pin['version_id'] == cites for pin in row['payload']['cases']) for row in sets)
            assert len(cases) == 3 and {row['state'] for row in cases} == {'approved'}, 'the earlier cases were published once, as they were'
            await _turn(api, kernel, wid, 'keep-stage-3')
            async with kernel.host.engine.connect() as conn:
                later = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'three')))).mappings().one()
            assert [item['input'] for item in later['payload']['cases']] == ['Where is order 16?', *carried], \
                'a change of the build\'s published set keeps every case of it (row 9)'
            change = json.loads(_results(model)[-1]['content'][0]['text'])
            assert change['regression_cases']['kept_from_earlier_sets'] == 2 and change['regression_cases']['left_out'] == 0, change
    run_async(scenario())


def _receipt(sent):
    """The last tool result the scripted designer saw, as the live brain read it (the JSON receipt of its previous call)."""
    messages = json.loads(sent.body)['messages']
    [last] = [block for message in messages if isinstance(message['content'], list)
              for block in message['content'] if block.get('type') == 'tool_result'][-1:]
    content = last['content']
    return json.loads(content if isinstance(content, str) else content[0]['text'])


def _live_cases(count):
    """Cases written for the agent, like the live run's (client rules about meeting notes)."""
    return [{**CASE, 'kind': 'task', 'input': f'Transcript {n}: Sam will send the contract by Friday {n}.',
             'expected': {'criteria': [f'The Actions table has a row with Sam as owner, due Friday {n}']}} for n in range(count)]


@pytest.mark.postgres
def test_row9_the_live_sequence_a_one_case_change_keeps_every_published_case_and_an_empty_draft_drops_none(
        brain_api_db, brain_client, tmp_path):
    """Live round 1, row 9, p11 turns 14 to 20 (`ws_44c737fee95c`), call for call: the build's first set is staged and published
    with approve_quality_set by its sha256 (notes-set-4); after the client's new rule the brain stages a draft holding ONLY the
    new case (notes-set-5, expected_revision null), publishes it with publish_quality_change by the sha256 the staging returned
    (expected_revision 0, kind set) and the client approves the card. Before: the published version held the new case alone, the
    earlier ones were gone, and nobody was told (report 73db3087: 7 cases instead of 17). Now the staging receipt says the
    published cases were kept, the new version holds all of them, and the brain's next empty draft (notes-set-6, turn 20) drops
    none."""
    from agentogami.capabilities.quality.models import digest, normalize_case
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    first = {'cases': _live_cases(11), 'settings': {'overall_percent': 80}}
    email = {'cases': [{**CASE, 'kind': 'task', 'input': 'Please write the notes and then email them straight to Bea and Sol.',
                        'expected': {'criteria': ['The reply says it cannot send or email the notes']}}],
             'settings': {'overall_percent': 80}}

    def by_receipt(tool, draft, revision, **more):
        async def call(sent):
            return ToolCall(tool, {'workspace_id': wid, 'draft_id': draft, 'expected_revision': revision,
                                   'sha256': _receipt(sent)['sha256'], **more})
        return call
    stage = lambda draft, payload: ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': draft,  # noqa: E731
                                                                  'expected_revision': None, 'payload': payload})
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        stage('notes-set-4', first), by_receipt('approve_quality_set', 'notes-set-4', 0), Text('First set published'),
        stage('notes-set-5', email), Text('Staged'),
        by_receipt('publish_quality_change', 'notes-set-5', 0, kind='set'), Text('Published'),
        stage('notes-set-6', {'cases': [], 'settings': {'overall_percent': 80}}), Text('Empty draft')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'row9-build')
            await _turn(api, kernel, wid, 'row9-first')
            [published] = await _versions(kernel, wid, 'set')
            assert len(published['payload']['cases']) == 11
            await _turn(api, kernel, wid, 'row9-stage')
            staged = json.loads(_results(model)[-1]['content'][0]['text'])
            assert staged['regression_cases']['kept_from_earlier_sets'] == 11 and staged['regression_cases']['left_out'] == 0, \
                'the brain is told the published cases stay in its draft'
            run = await _turn(api, kernel, wid, 'row9-change')
            [pending] = (await api.get('/api/approvals', headers=_headers())).json()
            assert pending['description'].endswith(': keeps 11 cases, adds 1, removes 0'), pending['description']
            await approve_card(api, kernel, run, 'row9-card')
            sets = {row['version_id']: row for row in await _versions(kernel, wid, 'set')}
            [changed] = [row for key, row in sets.items() if key != published['version_id']]
            held = {pin['version_id'] for pin in changed['payload']['cases']}
            every = {digest(normalize_case(item)) for item in first['cases'] + email['cases']}
            assert held == every, 'the change holds the 11 published cases and the new one: none dropped'
            await _turn(api, kernel, wid, 'row9-empty')
            from agentogami.capabilities.quality.service import draft_key
            from agentogami.capabilities.quality.tables import drafts
            async with kernel.host.engine.connect() as conn:
                empty = (await conn.execute(select(drafts).where(drafts.c.draft_key == draft_key(wid, 'set', 'notes-set-6')))
                         ).mappings().one()
            assert {digest(item) for item in empty['payload']['cases']} == every, 'an empty draft of a change drops nothing'
    run_async(scenario())


@pytest.mark.postgres
def test_row9_a_change_that_would_drop_published_cases_is_refused_by_name_before_its_card_and_nothing_is_published(
        brain_api_db, brain_client, tmp_path):
    """The staging keeps the current set, so a dropping change reaches the publication only from a draft staged before that set
    existed (or before another change). Review 1 (minor 4): it is refused when its card would open, so the client is never
    asked to approve it; the refusal names each case it would drop and how a case is dropped on purpose (removes); no version
    is written, the run ends normally."""
    from agentogami.capabilities.quality.models import digest, normalize_case
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    early = {'cases': [{**CASE, 'input': 'Where is order 15?'}], 'settings': {}}
    first = {'cases': [CASE, {**CASE, 'input': 'Where is order 16?'}], 'settings': {}}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'early', 'payload': early, 'expected_revision': None}),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': first, 'expected_revision': None}),
        ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': first, 'expected_revision': 0}),
        Text('First'),
        ToolCall('publish_quality_change', {'workspace_id': wid, 'draft_id': 'early', 'payload': early, 'expected_revision': 0,
                                            'kind': 'set'}), Text('Refused')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'drop-build')
            await _turn(api, kernel, wid, 'drop-first')
            [published] = await _versions(kernel, wid, 'set')
            run = await _turn(api, kernel, wid, 'drop-change')
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card opened for a dropping draft'
            text = json.dumps(_results(model)[-1])
            for item in first['cases']:
                assert digest(normalize_case(item)) in text, text
            assert 'Where is order 16?' in text and 'nothing was asked or published' in text and 'removes' in text, text
            assert [row['version_id'] for row in await _versions(kernel, wid, 'set')] == [published['version_id']]
            assert (await kernel.runtime.result(run, _who(settings.client_id))).status.value == 'completed'
    run_async(scenario())


@pytest.mark.postgres
def test_review1_the_quality_tab_edit_replaces_its_case_and_a_removal_is_one_change_card(brain_api_db, brain_client, tmp_path):
    """Review 1 of fix/live-round1b, Critical 1, through the real host (`_BoundQuality`, the dispatch card, Postgres): the
    Quality tab's edit (ui QualityAdvanced.setRequest) asks the brain to stage the whole current set with the edited case
    swapped in and the old version named in removes. Under a402235c the carry added the old version back beside the edited
    one. Now the change card says what it keeps, adds and removes (with the removed case's first words), and the published
    set holds the edited case and not the old one, with the count unchanged. Then the client asks the brain to remove a
    question: one staging with no case and its id in removes, one card, and the set no longer holds it."""
    from agentogami.capabilities.quality.models import normalize_case
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    one, two = normalize_case(CASE).model_dump(mode='json'), normalize_case({**CASE, 'input': 'Where is order 16?'}).model_dump(mode='json')
    first = {'cases': [one, two], 'settings': {}}
    edited = {**two, 'expected': {'answer': 'Delivered'}}
    edit = {'cases': [one, edited], 'settings': {}, 'removes': [_case_id(two)]}      # setRequest's payload, exactly
    removal = {'cases': [], 'settings': {}, 'removes': [_case_id(one)]}

    def publish(draft):
        async def call(sent):
            return ToolCall('publish_quality_change', {'workspace_id': wid, 'draft_id': draft, 'expected_revision': 0,
                                                       'kind': 'set', 'sha256': _receipt(sent)['sha256']})
        return call
    stage = lambda draft, payload: ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': draft,  # noqa: E731
                                                                  'expected_revision': None, 'payload': payload})
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        stage('first', first), ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': first,
                                                                'expected_revision': 0}), Text('First'),
        stage('edit', edit), publish('edit'), Text('Edited'),
        stage('drop', removal), publish('drop'), Text('Removed')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'edit-build')
            await _turn(api, kernel, wid, 'edit-first')
            [published] = await _versions(kernel, wid, 'set')
            run = await _turn(api, kernel, wid, 'edit-change')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            assert card['description'] == ('Publish the changed test set edit (draft revision 0) as a new version: keeps 1 case, '
                                           'adds 1, removes 1: "Where is order 16?"'), card['description']
            await approve_card(api, kernel, run, 'edit-card')
            sets = {row['version_id']: row for row in await _versions(kernel, wid, 'set')}
            [changed] = [row for key, row in sets.items() if key != published['version_id']]
            held = [pin['version_id'] for pin in changed['payload']['cases']]
            assert sorted(held) == sorted([_case_id(one), _case_id(edited)]), 'the edited case replaces the old one'
            assert _case_id(two) not in held and len(held) == len(published['payload']['cases']), 'the count is unchanged'
            run = await _turn(api, kernel, wid, 'edit-drop')
            [card] = (await api.get('/api/approvals', headers=_headers())).json()
            assert card['description'].endswith(': keeps 1 case, adds 0, removes 1: "Where is order 14?"'), card['description']
            await approve_card(api, kernel, run, 'drop-card')
            newest = [row for row in await _versions(kernel, wid, 'set') if row['version_id'] not in sets]
            assert [[pin['version_id'] for pin in row['payload']['cases']] for row in newest] == [[_case_id(edited)]]
    run_async(scenario())


@pytest.mark.postgres
def test_review2_a_publish_sent_before_its_staging_opens_no_card_and_publishes_nothing(brain_api_db, brain_client, tmp_path):
    """Review 2 of fix/live-round1b: the brain sends publish_quality_change for draft X (by payload, with removes) BEFORE
    stage_quality_set of X, in one response. The publish was prepared while X did not exist, so its card read nothing and
    showed no counts ("Publish the changed test set X (draft revision 0) as a new version"); the client approved it and the
    removal was published, the publication skipping its comparison. Now a card that cannot show what it publishes never
    opens: the preparation refuses by name ("stage it first"), and nothing is published."""
    settings, client, products = configured(brain_api_db, tmp_path, brain_client)
    wid = products.create(_who(settings.client_id))
    two = {**CASE, 'input': 'Where is order 16?'}
    first = {'cases': [CASE, two], 'settings': {}}
    removal = {'cases': [], 'settings': {}, 'removes': [_case_id(CASE)]}
    model = CensusTransport('anthropic', [build_call(products, wid), Text('Built'),
        ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': first, 'expected_revision': None}),
        ToolCall('approve_quality_set', {'workspace_id': wid, 'draft_id': 'first', 'payload': first, 'expected_revision': 0}),
        Text('First'),
        ToolCall('publish_quality_change', {'workspace_id': wid, 'draft_id': 'x', 'payload': removal, 'expected_revision': 0,
                                            'kind': 'set'},
                 also=(('stage_quality_set', {'workspace_id': wid, 'draft_id': 'x', 'payload': removal,
                                              'expected_revision': None}),)),
        Text('Done')])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(), json={'selected_mode': 'work'})
            await built(api, kernel, wid, 'early-build')
            await _turn(api, kernel, wid, 'early-first')
            [published] = await _versions(kernel, wid, 'set')
            await _turn(api, kernel, wid, 'early-both')
            assert not (await api.get('/api/approvals', headers=_headers())).json(), 'no card without counts opened'
            shown = json.dumps(_results(model))
            assert "no draft 'x' at revision 0 to show on the card: stage it first" in shown, shown
            assert [row['version_id'] for row in await _versions(kernel, wid, 'set')] == [published['version_id']]
    run_async(scenario())


def test_review2_the_change_card_never_blocks_its_own_loop_and_a_host_without_one_shows_no_card():
    """The card's read runs on the host's loop from dispatch's preparation thread; called on that loop itself it would
    wait on itself, so it is refused. A host `open_kernel` did not bind (a tool-assembly host: no loop) shows no card."""
    import asyncio
    from types import SimpleNamespace
    from agentogami.contracts import GuardViolation
    from agentogami.hosts.quality import QualityHost, _BoundQuality
    from agentogami.kernel.dispatch.namespaces import namespace_authority
    host = QualityHost(SimpleNamespace(), fence=None, authority=None, clock=None, units=object())
    bound = _BoundQuality(host, registry=None, spec_ref=None)
    assert host.loop is None and not bound.change_card_available()
    deps = SimpleNamespace(identity=SimpleNamespace(principal=SimpleNamespace(client_id='c', tenant_id='t', subject_id='u')))

    async def on_the_loop():
        host.loop = asyncio.get_running_loop()
        assert bound.change_card_available()
        with namespace_authority(('run', 'call'), deps, 'quality', None):
            with pytest.raises(GuardViolation, match='quality change card is unavailable'):
                bound.change_card(SimpleNamespace(workspace_id='ws_0123456789ab', draft_id='x', expected_revision=0,
                                                  payload=None, sha256='a' * 64))
    run_async(on_the_loop())


def seed_draft(products, wid, case_id):
    """The designer's draft as it stands when a fix of it cites `case_id` (a history line; no purpose yet, so the build stays the
    BuildSpec path of this test): the case a rebuild's first set keeps."""
    from agentogami.hosts import brain_designer_ops as engine
    from brain import designer_ops as ops
    store = products.store()
    draft = engine.new_draft(wid, model='m:main', max_output_tokens=1000)
    line = ops.HistoryEntry(seq=1, batch=1, part='prompt', setting='purpose', what='instructions rewritten', why='It answered wrongly.',
                            kind='test', case=case_id, evidence=f'case:{case_id}', before='h0', after='h1')
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(draft.model_copy(update={'history': (line,)})), encoding='utf-8')
