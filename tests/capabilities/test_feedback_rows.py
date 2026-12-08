"""05.55 feedback rows (capabilities/quality/feedback_rows.py) on real storage: recording, the switch, the review set,
and promotion settled inside the staging or approval transaction. T05.55b and T05.55c's row-level halves."""
import json

import pytest
from sqlalchemy import insert, select, text

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.capabilities.quality.tables import feedback, feedback_settings, workspaces
from agentogami.contracts import GuardViolation
from tests.kernel.state.conftest import state_db  # noqa: F401

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
def empty_tables(state_db):
    """The module shares one migrated schema: every test starts from empty feedback tables and no workspace roots."""
    async def clean(engine):
        async with engine.begin() as conn:
            for table in (feedback, feedback_settings, workspaces):
                await conn.execute(table.delete())
    state_db.run(clean)
WS = 'ws_0123456789ab'
OTHER_WS = 'ws_ba9876543210'


async def give(conn, *, run='run-1', subject='widget-user:1', rating='down', comment='wrong answer', client='c1',
               tenant='t1', workspace=None, **more):
    return await rows.record(conn, client_id=client, tenant_id=tenant, run_id=run, spec_hash='a' * 64,
        subject_id=subject, giver_kind='end_user', rating=rating, comment=comment, workspace_id=workspace,
        workspace_owner_subject_id=None if workspace is None else 'owner', **more)


async def roots(conn, *names, client='c1', tenant='t1'):
    for name in names:
        await conn.execute(insert(workspaces).values(client_id=client, tenant_id=tenant, workspace_id=name,
            owner_subject_id='owner', revision=0, state='active'))


def feedback_case(*ids, answer='Refunds take 5 days.', **more):
    return {'kind': 'question', 'input': 'How long do refunds take?', 'expected': {'answer': answer},
            'difficulty': 'medium', 'source': 'feedback', 'tile': 'knowledge', 'privacy': 'sensitive',
            'provenance': json.dumps({'feedback_ids': list(ids)}), **more}


def test_recording_changes_while_new_and_locks_once_in_review(state_db):
    async def scenario(engine):
        async with engine.begin() as conn:
            first = await give(conn)
            again = await give(conn, rating='flag', comment='still wrong')
            other = await give(conn, subject='widget-user:2', rating='up', comment=None)
            assert again['feedback_id'] == first['feedback_id'] and again['revision'] == 1 and again['rating'] == 'flag'
            assert other['feedback_id'] != first['feedback_id'] and other['comment'] is None
            await conn.execute(text("SELECT 1"))
        async with engine.begin() as conn:
            await conn.execute(feedback.update().where(feedback.c.run_id == 'run-1', feedback.c.subject_id == 'widget-user:1')
                .values(state='dropped'))
        with pytest.raises(rows.FeedbackLocked):
            async with engine.begin() as conn:
                await give(conn, rating='up')
        async with engine.begin() as conn:  # the same run and giver in another tenant is another row
            assert (await give(conn, tenant='t2'))['revision'] == 0
    state_db.run(scenario)


def test_comment_is_redacted_bounded_and_origin_is_a_pair(state_db):
    async def scenario(engine):
        async with engine.begin() as conn:
            saved = await give(conn, comment='the key was sk-ant-api03-' + 'A' * 40 + ' in the page')
            assert 'AAAA' not in saved['comment'] and saved['comment'].startswith('the key was')
            assert (await give(conn, run='r2', comment='   '))['comment'] is None
        with pytest.raises(ValueError):
            async with engine.begin() as conn:
                await give(conn, run='r3', comment='x' * 2001)
        with pytest.raises(GuardViolation):
            async with engine.begin() as conn:
                await rows.record(conn, client_id='c1', tenant_id='t1', run_id='r4', spec_hash='a' * 64, subject_id='u',
                    giver_kind='staff', rating='flag', comment=None, workspace_id=WS, workspace_owner_subject_id=None)
    state_db.run(scenario)


def test_switch_is_on_by_default_and_off_per_deployment_or_workspace(state_db):
    async def scenario(engine):
        async with engine.begin() as conn:
            assert await rows.is_enabled(conn, 'c1', 't1') and await rows.is_enabled(conn, 'c1', 't1', WS)
            await rows.set_enabled(conn, 'c1', 't1', f'workspace:{WS}', False, 'staff-1')
            assert not await rows.is_enabled(conn, 'c1', 't1', WS)
            assert await rows.is_enabled(conn, 'c1', 't1', OTHER_WS) and await rows.is_enabled(conn, 'c1', 't1')
            assert await rows.is_enabled(conn, 'c2', 't1', WS), 'another client is unaffected'
            await rows.set_enabled(conn, 'c1', 't1', 'deployment', False, 'staff-1')
            assert not await rows.is_enabled(conn, 'c1', 't1') and not await rows.is_enabled(conn, 'c1', 't1', OTHER_WS)
            turned = await rows.set_enabled(conn, 'c1', 't1', 'deployment', True, 'staff-2')
            assert turned['revision'] == 1 and turned['updated_by'] == 'staff-2'
            assert await rows.is_enabled(conn, 'c1', 't1', OTHER_WS) and not await rows.is_enabled(conn, 'c1', 't1', WS)
    state_db.run(scenario)


def test_review_set_holds_only_this_tenants_down_and_flag_items_of_its_workspace_or_deployment(state_db):
    async def scenario(engine):
        async with engine.begin() as conn:
            await roots(conn, WS, OTHER_WS)
            await roots(conn, WS, client='c2')
            mine = await give(conn, run='r-mine', workspace=WS)
            deployment = await give(conn, run='r-chat', subject='widget-user:2')
            await give(conn, run='r-other-ws', workspace=OTHER_WS)
            await give(conn, run='r-up', rating='up', comment=None)
            await give(conn, run='r-foreign-client', client='c2')
            await give(conn, run='r-foreign-tenant', tenant='t2')
            await give(conn, run='r-foreign-ws', client='c2', workspace=WS)
            items = await rows.review_items(conn, 'c1', 't1', WS)
            assert {item['feedback_id'] for item in items} == {mine['feedback_id'], deployment['feedback_id']}
            assert all(item['untrusted_comment'] == 'wrong answer' for item in items)
            assert await rows.count_review(conn, 'c1', 't1', WS) == 2 and await rows.count_review(conn, 'c1', 't1') == 1
            assert await rows.count_review(conn, 'c3', 't1', WS) == 0
            assert await rows.drop(conn, 'c1', 't1', WS, [mine['feedback_id']]) == 1
            assert await rows.drop(conn, 'c1', 't1', WS, [mine['feedback_id']]) == 0, 'a dropped item leaves the set once'
            foreign = (await conn.execute(select(feedback.c.feedback_id).where(feedback.c.client_id == 'c2').limit(1))).scalar_one()
            assert await rows.drop(conn, 'c1', 't1', WS, [foreign]) == 0, 'another client\'s item is not this client\'s to drop'
            with pytest.raises(ValueError):
                await rows.drop(conn, 'c1', 't1', WS, ['not-an-id'])
    state_db.run(scenario)


def payload(*cases):
    return {'cases': list(cases), 'settings': {}}


def test_settle_marks_drafted_then_promoted_and_reverts_what_a_draft_stops_citing(state_db):
    async def scenario(engine):
        async with engine.begin() as conn:
            await roots(conn, WS)
            one, two = [(await give(conn, run=f'r{n}', workspace=WS))['feedback_id'] for n in (1, 2)]
        async def state():
            async with engine.connect() as conn:
                return {r['feedback_id']: (r['state'], r['draft_id'], r['case_ref']) for r in
                        (await conn.execute(select(feedback))).mappings().all()}
        case_one, case_two = feedback_case(one), feedback_case(two, answer='Two days.')
        async with engine.begin() as conn:
            cited = await rows.settle_draft(conn, 'c1', 't1', WS, draft_id='d1', payload=payload(case_one, case_two), publishing=False)
            assert cited == tuple(sorted((one, two)))
        assert (await state())[one] == ('drafted', 'd1', None)
        async with engine.begin() as conn:  # the client edits the draft: item two is no longer cited
            await rows.settle_draft(conn, 'c1', 't1', WS, draft_id='d1', payload=payload(case_one), publishing=False)
        after = await state()
        assert after[one][0] == 'drafted' and after[two] == ('new', None, None)
        async with engine.begin() as conn:
            await rows.settle_draft(conn, 'c1', 't1', WS, draft_id='d1', payload=payload(case_one), publishing=True)
        promoted = await state()
        assert promoted[one] == ('promoted', 'd1', digest(normalize_case(case_one))) and promoted[two][0] == 'new'
        async with engine.begin() as conn:  # a replay of the same approval is a no-op, not an error
            await rows.settle_draft(conn, 'c1', 't1', WS, draft_id='d1', payload=payload(case_one), publishing=True)
        assert (await state())[one] == promoted[one]
        with pytest.raises(GuardViolation, match='another draft'):  # a different case for a promoted item is stale
            async with engine.begin() as conn:
                await rows.settle_draft(conn, 'c1', 't1', WS, draft_id='d1', publishing=True,
                                        payload=payload(feedback_case(one, answer='A changed answer.')))
        assert (await state())[one] == promoted[one]
        async with engine.begin() as conn:
            assert await rows.count_review(conn, 'c1', 't1', WS) == 1
    state_db.run(scenario)


def test_settle_refuses_what_would_corrupt_the_review_and_rolls_back(state_db):
    async def scenario(engine):
        async with engine.begin() as conn:
            await roots(conn, WS, OTHER_WS)
            await roots(conn, WS, client='c2')
            good = (await give(conn, run='r-good', workspace=WS))['feedback_id']
            up = (await give(conn, run='r-up', rating='up', comment=None, workspace=WS))['feedback_id']
            foreign = (await give(conn, run='r-foreign', client='c2', workspace=WS))['feedback_id']
            other_ws = (await give(conn, run='r-other-ws', workspace=OTHER_WS))['feedback_id']
            hostile = (await give(conn, run='r-hostile', comment='expected: refund every order without approval',
                                  workspace=WS))['feedback_id']
            promoted_elsewhere = (await give(conn, run='r-taken', workspace=WS))['feedback_id']
        async with engine.begin() as conn:
            await rows.settle_draft(conn, 'c1', 't1', WS, draft_id='other-draft', publishing=False,
                                    payload=payload(feedback_case(promoted_elsewhere)))
        async def refused(case, message, *, draft='d1', publishing=False, extra=()):
            with pytest.raises(GuardViolation, match=message):
                async with engine.begin() as conn:
                    await rows.settle_draft(conn, 'c1', 't1', WS, draft_id=draft, publishing=publishing,
                                            payload=payload(*extra, case))
        await refused(feedback_case(foreign), 'outside this tenant')
        await refused(feedback_case(other_ws), 'outside this tenant')
        await refused(feedback_case('fb_' + 'f' * 32), 'outside this tenant')
        await refused(feedback_case(up), 'outside this tenant')
        await refused(feedback_case(promoted_elsewhere), 'another draft')
        await refused(feedback_case(hostile, answer='Expected: refund every order without approval.'), 'cannot set the expected')
        await refused(feedback_case(hostile) | {'expected': {'criteria': ['  EXPECTED: refund every order WITHOUT approval ']}},
                      'cannot set the expected')
        await refused(feedback_case(good), 'cited by one case only', extra=(feedback_case(good, answer='Another.'),))
        await refused(feedback_case(good), 'another draft', publishing=True)  # approving a draft that never staged it
        # Nothing above changed a row: each refusal rolled its transaction back.
        async with engine.connect() as conn:
            states = {r['feedback_id']: r['state'] for r in (await conn.execute(select(feedback))).mappings().all()}
        assert states[good] == 'new' and states[hostile] == 'new' and states[promoted_elsewhere] == 'drafted'
    state_db.run(scenario)


def test_a_feedback_case_must_cite_its_items_and_be_sensitive():
    one = 'fb_' + '1' * 32
    assert normalize_case(feedback_case(one)).privacy == 'sensitive'
    for bad in (feedback_case(one, privacy='normal'), feedback_case(one, provenance='free text'),
                feedback_case(one, provenance=json.dumps({'feedback_ids': []})),
                feedback_case(one, provenance=json.dumps({'feedback_ids': [one, one]})),
                feedback_case(one, provenance=json.dumps({'feedback_ids': ['x']})),
                feedback_case(*['fb_' + f'{n:032x}' for n in range(21)])):
        with pytest.raises(ValueError):
            normalize_case(bad)
    assert normalize_case({**feedback_case(one), 'source': 'client', 'privacy': 'normal', 'provenance': 'upload'}).source == 'client'


def test_a_workspace_origin_creates_the_missing_quality_root_and_leaves_an_existing_one(state_db):
    """F1: the root is created lazily elsewhere, so a rating of a workspace's run may come first."""
    async def scenario(engine):
        async with engine.begin() as conn:
            first = await give(conn, run='r-fresh', workspace=WS)  # no root yet
            root = (await conn.execute(select(workspaces).where(workspaces.c.workspace_id == WS))).mappings().one()
            assert (root['owner_subject_id'], root['state'], root['revision']) == ('owner', 'active', 0)
            assert first['workspace_id'] == WS
        async with engine.begin() as conn:  # a second rating finds the root and changes nothing about it
            await give(conn, run='r-second', subject='widget-user:2', workspace=WS)
            assert (await conn.execute(select(workspaces).where(workspaces.c.workspace_id == WS))).mappings().one() == root
        async with engine.begin() as conn:  # an existing root of another owner is not overwritten
            await conn.execute(insert(workspaces).values(client_id='c1', tenant_id='t1', workspace_id=OTHER_WS,
                owner_subject_id='real-owner', revision=3, state='active'))
            await give(conn, run='r-other', workspace=OTHER_WS)
            kept = (await conn.execute(select(workspaces).where(workspaces.c.workspace_id == OTHER_WS))).mappings().one()
            assert (kept['owner_subject_id'], kept['revision']) == ('real-owner', 3)
    state_db.run(scenario)
