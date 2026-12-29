"""A version the owner returned to can be tested, under the approval of its own build.

After a return the Tests page showed the version's last result, but "Run the self-test again" was refused: a return is no build, so no
build card stood behind it. The return is the owner's choice of that very version again, so the approval they gave its build stands for
its self-test and for publishing its test questions: the same cap, the same allowance, nothing new. Read from the ledger and the
receipts; no model names it.

No live model: the Brain, the case writer and the agent under test are scripted. Postgres tests need the test database.
"""
import hashlib
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_d638_client_request_host import _say
from test_autopilot_window import _drive, _no_deployment_judge  # noqa: F401
from test_brain_mounting_union import _serve, _turn
from test_improve_after_build import _built
from test_promised_self_test import _changed, _pass, _publish
from test_rebuild_selftest import _jobs
from test_self_test_after_a_rebuild import _agent, _cases, _rebuild
from test_selftest_evicted import _script
from tests.capabilities.test_quality_sets import CASE
from tests.hosts.test_typed_rollback import _return_to
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.build_approval import NO_APPROVAL, NO_CARD, committed_build_keys, returned_builds
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
MORE = {**CASE, 'input': 'Do you open on Sunday?'}


def _questions(*cases, draft='second'):
    """The Brain's script that publishes the test questions of a new build: stage them, then approve them under the build card."""
    args = {'draft_id': draft, 'payload': {'cases': list(cases), 'settings': {}}}
    return [lambda products, wid: ToolCall('stage_quality_set', {**args, 'workspace_id': wid, 'expected_revision': None}), Text('Draft'),
            lambda products, wid: ToolCall('approve_quality_set', {**args, 'workspace_id': wid, 'expected_revision': 0}), Text('Published')]


async def _start(api, wid, key):
    return await api.post(f'/api/workspaces/{wid}/quality/evaluations', headers=_headers(), json={'request_id': key})


async def _tested(api, kernel, products, wid, key):
    """Press "Run the self-test again" and let the test run. Returns its job."""
    started = await _start(api, wid, key)
    assert started.status_code == 202, started.text
    [job] = [job for job in await _jobs(kernel, wid) if job.evaluation_id == started.json()['evaluation_id']]
    await _drive(kernel, products, job)
    return job


async def _quality(api, wid):
    found = await api.get(f'/api/workspaces/{wid}/quality', headers=_headers())
    assert found.status_code == 200, found.text
    return found.json()


def _first_design_again(products, wid):
    """The Brain asks for the build of version 1's own design again, as the client asked: the same content, the same version number."""
    first = products.store().read_file(wid, 'design/proposed-spec.json')

    async def build(_):
        products.store().write_file(wid, 'design/proposed-spec.json', first, authority='brain')
        digest = 'sha256:' + hashlib.sha256(first.encode()).hexdigest()
        products.store().record_event(wid, 'spec_proposed', {'hash': digest})
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': digest})
    return build


@pytest.mark.parametrize('returned_first', [False, True])
def test_a_version_built_twice_from_the_same_design_is_returned_to_and_tested_under_its_newest_build(
        brain_api_db, brain_client, tmp_path, returned_first):
    """The client had version 1 built once more after version 2. It keeps its number, and there are two records of its build."""
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE],
        _changed, Text('Built again.'), _first_design_again, Text('Version 1 is back.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            store = products.store()
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            await _rebuild(api, kernel, wid, 'Say more, please.')
            if returned_first:
                await _return_to(api, wid, 1, 'back-first')
            _, newest = await _rebuild(api, kernel, wid, 'Build the first one again.', key='again')
            assert store.status(wid)['spec_current'] == 1
            await _return_to(api, wid, 2, 'on-to-2')
            await _return_to(api, wid, 1, 'back-to-1')
            job = await _tested(api, kernel, products, wid, 'returned-version')
            assert job.claim.approval_id == newest, 'the newest build of that version'
    run_async(scenario())


@pytest.mark.parametrize('starts', ['the owner', 'the Brain'])
def test_a_version_returned_to_is_tested_again_with_its_own_questions_under_its_own_builds_approval(
        brain_api_db, brain_client, tmp_path, starts):
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE],
        _changed, Text('Built again.'), *_questions(CASE, MORE),
        lambda products, wid: ToolCall('eval_run', {'workspace_id': wid}), Text('It runs.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            first = await _tested(api, kernel, products, wid, 'first-version')
            _, newest = await _rebuild(api, kernel, wid, 'Say more, please.')
            for name in ('draft', 'publish'):
                await _turn(api, kernel, wid, 'second-questions-' + name)
            await _pass(kernel)   # the platform starts the test that card promised
            [second] = [job for job in await _jobs(kernel, wid) if job.claim.approval_id == newest]
            await _drive(kernel, products, second)
            assert await _cases(kernel, wid, second.claim.request.set_version) == [CASE['input'], MORE['input']], 'version 2 has a question more'

            await _return_to(api, wid, 1, 'back-to-1')
            returned = products.store().status(wid)['spec_ref']
            if starts == 'the owner':
                again = await _tested(api, kernel, products, wid, 'returned-version')
            else:
                known = {job.evaluation_id for job in await _jobs(kernel, wid)}
                await _turn(api, kernel, wid, 'brain-tests')
                [again] = [job for job in await _jobs(kernel, wid) if job.evaluation_id not in known]
                await _drive(kernel, products, again)
            claim, before = again.claim, first.claim
            assert claim.request.agent_version.model_dump(mode='json') == returned != before.request.agent_version.model_dump(mode='json')
            assert claim.approval_id == before.approval_id != newest, 'the record names the return it tested and the build it stands on'
            assert claim.request.task == before.request.task, 'one allowance: the test counts against the first one of that build'
            for pin in ('set_version', 'set_sha256', 'fixture_version', 'fixture_sha256', 'case_limits', 'total_limits', 'depth'):
                assert getattr(claim.request, pin) == getattr(before.request, pin), pin
            view = await _quality(api, wid)
            assert view['report']['evaluation_id'] == again.evaluation_id and view['report']['current']['number'] == 1
            listed = (await api.get(f'/api/workspaces/{wid}/quality/cases', headers=_headers())).json()
            assert {row['name'] for row in listed['cases'] if row['source'] != 'safety'} == {CASE['input']}, 'the questions this version is tested with'
    run_async(scenario())


async def _first_version(api, kernel, wid):
    """Version 1 with its questions, and a test of it started. Returns that test."""
    await _built(api, kernel, wid)
    await _publish(api, kernel, wid)
    started = await _start(api, wid, 'first-version')
    assert started.status_code == 202, started.text
    [first] = await _jobs(kernel, wid)
    return first


def _receipts(products, wid, change):
    store = products.store()
    with store.writer(wid):
        status = store.status(wid)
        status['build_keys'] = change(status['build_keys'])
        store._write_status(wid, status)


@pytest.mark.parametrize('attack', ['another_design', 'an_import', 'another_owner', 'no_card', 'taken_back'])
def test_attack_a_version_without_its_owners_approved_build_is_refused_and_the_sentence_says_what_to_do(
        brain_api_db, brain_client, tmp_path, attack):
    """The number alone proves nothing: the return stands on a build of the same version AND the same source, approved by this owner."""
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built again.'))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            first = await _first_version(api, kernel, wid)
            await _drive(kernel, products, first)
            await _rebuild(api, kernel, wid, 'Say more, please.')
            await _return_to(api, wid, 1, 'back-to-1')
            approval, [own] = first.claim.approval_id, returned_builds(products, _who(settings.client_id), wid)
            if attack == 'another_design':
                _receipts(products, wid, lambda keys: {key: {**row, 'spec_hash': 'sha256:' + '0' * 64} if key == own else row for key, row in keys.items()})
            elif attack == 'an_import':
                _receipts(products, wid, lambda keys: {'import:earlier' if key == own else key: row for key, row in keys.items()})
            else:
                table, name, changed = {'another_owner': (tables.approvals, 'approval_id', {'decided_by': 'u2'}),
                    'taken_back': (tables.approvals, 'approval_id', {'status': 'superseded'}),
                    'no_card': (tables.operations, 'approval_id', {'approval_id': None})}[attack]
                async with kernel.host.engine.begin() as conn:
                    await conn.execute(update(table).where(table.c[name] == approval).values(**changed))
            refused = await _start(api, wid, 'attack')
            assert refused.status_code == 409 and refused.json()['detail'] == NO_CARD, refused.text
            assert NO_CARD.endswith('Ask the Brain to build it again.')
            assert [job.evaluation_id for job in await _jobs(kernel, wid)] == [first.evaluation_id], 'nothing was started'
            assert (await _quality(api, wid))['report']['evaluation_id'] == first.evaluation_id, 'its last result stays readable'
    run_async(scenario())


@pytest.mark.parametrize('short', ['the_day', 'the_build'])
def test_a_return_grants_nothing_a_used_up_allowance_refuses_in_the_same_words_as_before_it(
        brain_api_db, brain_client, tmp_path, monkeypatch, short):
    from agentogami.hosts import autopilot
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built again.'))

    async def nothing_left(*args):
        return (0, None)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            first = await _first_version(api, kernel, wid)
            await _drive(kernel, products, first)
            asked = []

            async def left(uow, scope, approval_id):
                asked.append(approval_id)
                return 1 if approval_id == first.claim.approval_id else None

            async def refused(key):
                with monkeypatch.context() as used:
                    if short == 'the_day':
                        used.setattr(kernel._quality_evaluation, 'day_room_of', nothing_left)
                        used.setattr(kernel._quality_evaluation, 'answer_need', lambda spec: SimpleNamespace(amount=1000, currency='USD'))
                    else:
                        used.setattr(autopilot, 'window_left', left)
                    answer = await _start(api, wid, key)
                assert answer.status_code == 409, answer.text
                return answer.json()['detail']
            before = await refused('before')
            await _rebuild(api, kernel, wid, 'Say more, please.')
            await _return_to(api, wid, 1, 'back-to-1')
            assert await refused('after') == before
            assert set(asked) <= {first.claim.approval_id}, 'what is left is read of the first build, never of a new allowance'
            assert len(await _jobs(kernel, wid)) == 1
    run_async(scenario())


def test_a_version_that_never_had_questions_takes_the_newest_ones_under_its_own_builds_approval(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _agent(brain_api_db, tmp_path, brain_client, [CASE])
    build, said, *publish = _script(products, wid, shared, settings)[:-2]
    source = CensusTransport('anthropic', [build, said, _changed(products, wid), Text('Built again.'), *publish])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            [first] = await _approvals(kernel, wid)
            _, second = await _rebuild(api, kernel, wid, 'Say more, please.')
            await _publish(api, kernel, wid)
            await _return_to(api, wid, 1, 'back-to-1')
            job = await _tested(api, kernel, products, wid, 'returned-version')
            assert job.claim.approval_id == first != second
            assert await _cases(kernel, wid, job.claim.request.set_version) == ['What is the status?']
    run_async(scenario())


def test_the_first_questions_of_a_version_returned_to_are_published_under_its_own_builds_approval(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, _ = _agent(brain_api_db, tmp_path, brain_client, [CASE])
    build, said, *publish = _script(products, wid, shared, settings)[:-2]
    source = CensusTransport('anthropic', [build, said, _changed(products, wid), Text('Built again.'), *publish,
                                           *(item(products, wid) if not isinstance(item, Text) else item for item in _questions(CASE, MORE))])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            [first] = await _approvals(kernel, wid)
            await _rebuild(api, kernel, wid, 'Say more, please.')
            await _return_to(api, wid, 1, 'back-to-1')
            await _publish(api, kernel, wid)
            async with kernel.host.engine.connect() as conn:
                rows = (await conn.execute(select(versions.c.kind, versions.c.approval_id).where(versions.c.workspace_id == wid))).all()
            assert {row.kind for row in rows} == {'set', 'case', 'fixture'} and {row.approval_id for row in rows} == {first}
            for name in ('draft', 'publish'):
                await _turn(api, kernel, wid, 'more-questions-' + name)
            async with kernel.host.engine.connect() as conn:
                sets = (await conn.execute(select(versions.c.version_id).where(versions.c.workspace_id == wid, versions.c.kind == 'set'))).all()
            assert len(sets) == 1, 'a second set is a change, which the owner approves on its own card'
    run_async(scenario())


async def _approvals(kernel, wid):
    ops = tables.operations
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(ops.c.approval_id).where(ops.c.tool == 'brain.build_agent', ops.c.status == 'succeeded',
            ops.c.resource_key == 'brain:workspace:' + wid))).scalars().all()


def test_a_test_of_the_version_as_it_was_deployed_before_is_closed_and_not_tried_for_ever(brain_api_db, brain_client, tmp_path):
    """The return stands on the approval the running test was started under, so the approval alone no longer says that it is over."""
    from agentogami.hosts.quality_starter import evaluation_superseded
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built again.'))
    who = _who(settings.client_id)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            first = await _first_version(api, kernel, wid)

            async def over(job):
                async with kernel.host.engine.connect() as conn:
                    return await evaluation_superseded(conn, products, who, job.claim.scope, job.claim.approval_id,
                                                       client_root=kernel.client.root, target=job.claim.request.agent_version)
            assert await over(first) is False
            await _rebuild(api, kernel, wid, 'Say more, please.')
            await _return_to(api, wid, 1, 'back-to-1')
            assert await over(first) is True
            started = await _start(api, wid, 'returned-version')
            assert started.status_code == 202, started.text
            [again] = [job for job in await _jobs(kernel, wid) if job.evaluation_id != first.evaluation_id]
            assert await over(again) is False
    run_async(scenario())


def test_a_return_starts_no_test_by_itself_and_a_version_not_returned_to_reads_only_its_own_build(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.hosts import autopilot
    from agentogami.hosts.promised_test import outlook
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE], _changed, Text('Built again.'))
    who = _who(settings.client_id)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel

            def keys():
                return committed_build_keys(products, who, wid, client_root=kernel.client.root)[2]
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            assert (await outlook(kernel, who, wid))[1] is True and returned_builds(products, who, wid) == ()
            first = keys()
            await _rebuild(api, kernel, wid, 'Say more, please.')
            second = keys()
            assert len(first) == len(second) == 1 and first != second and returned_builds(products, who, wid) == ()
            await _return_to(api, wid, 1, 'back-to-1')
            assert returned_builds(products, who, wid) == first and set(first) < set(keys()) and not set(second) & set(keys())
            assert await outlook(kernel, who, wid) == (None, False), 'no test is said to be about to start'

            async def bound(*args):
                raise AssertionError('the window of that build is not opened again')
            with monkeypatch.context() as watched:
                watched.setattr(autopilot, 'bound_manifest', bound)
                assert await autopilot.committed_window(kernel, products, who, wid) is None
            await _pass(kernel)
            assert await _jobs(kernel, wid) == [], 'the owner starts it'
    run_async(scenario())


def test_a_build_that_was_never_a_return_keeps_its_own_refusal():
    from agentogami.hosts.build_approval import build_approval
    from agentogami.capabilities.quality.service import QualityRefused
    with pytest.raises(QualityRefused) as refused:
        run_async(build_approval(None, None, 'ws', (), authority=None))
    assert str(refused.value) == NO_APPROVAL


async def _asks_for_changes(api, kernel, wid, text, note):
    """The client writes `text` and answers the build card with "Request changes" and `note`; the Brain takes it back to its desk."""
    result = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': text, 'request_key': 'first-try'})
    assert result.status_code == 202, result.text
    [lease] = await kernel.runtime.claim('first-try', 1)
    await kernel.runtime.execute(lease)
    [card] = (await api.get('/api/approvals', headers=_headers())).json()
    decided = await api.post(f"/api/approvals/{card['approval_id']}", headers=_headers(),
                             json={'decision': 'request_changes', 'revision': card['revision'], 'note': note})
    assert decided.status_code == 200, decided.text
    [lease] = await kernel.runtime.claim('first-try', 1)
    await kernel.runtime.execute(lease)


def test_the_checker_of_a_version_returned_to_reads_only_what_the_client_said_until_its_own_build(brain_api_db, brain_client, tmp_path):
    """The client approved version 1, then said "we now open Monday 8:00-14:00" and approved version 2. The self-test of version 1 after
    the return was given that sentence and failed the hours version 1 was built with. The newest version is tested as before, with
    what the client said after its approval too."""
    from agentogami.hosts.quality_client_requests import typed_until
    monday, note = 'We now open Monday 8:00 to 14:00.', 'Please say it in one sentence.'
    early, after, last = 'We are a small shop.', 'Thank you, that looks right.', 'We are also closed on bank holidays.'
    settings, client, products, wid, shared, _ = _agent(brain_api_db, tmp_path, brain_client, [CASE])
    build, built, *publish = _script(products, wid, shared, settings)[:-2]
    source = CensusTransport('anthropic', [build, built, Text('Good to know.'), *publish, _changed(products, wid), Text('I will change it.'),
        _changed(products, wid, 'Answer the supplied case in one sentence.'), Text('Built again.'), Text('You are welcome.'), Text('Noted.')])
    who = _who(settings.client_id)

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel

            async def said(job):
                return await typed_until(kernel, products, who, wid, job.claim.run_id, job.claim.approval_id)
            await _built(api, kernel, wid)
            await _say(api, kernel, wid, 'early', early)
            await _publish(api, kernel, wid)
            first = await _tested(api, kernel, products, wid, 'first-version')
            before = await said(first)
            assert len(before) > 1 and before[-1] == early, 'the first version: also what was said after its approval, before its test'
            ops, approvals = tables.operations, tables.approvals
            async with kernel.host.engine.begin() as conn:   # today a build is recorded before its card is answered: never rely on it
                await conn.execute(update(ops).where(ops.c.approval_id == first.claim.approval_id).values(created_at=select(
                    approvals.c.decided_at + timedelta(milliseconds=1)).where(approvals.c.approval_id == first.claim.approval_id).scalar_subquery()))
            assert await said(first) == before, 'its own build is no later one'

            await _asks_for_changes(api, kernel, wid, monday, note)
            _, newest = await _rebuild(api, kernel, wid, 'Now build it, please.')
            await _pass(kernel)   # the platform starts the test that card promised
            [promised] = [job for job in await _jobs(kernel, wid) if job.claim.approval_id == newest]
            await _drive(kernel, products, promised)
            await _say(api, kernel, wid, 'after', after)
            second = await _tested(api, kernel, products, wid, 'second-version')
            heard = await said(second)
            assert heard == (*before, monday, note, 'Now build it, please.', after), 'the newest version: everything until its test'

            await _return_to(api, wid, 1, 'back-to-1')
            await _say(api, kernel, wid, 'last', last)
            again = await _tested(api, kernel, products, wid, 'returned-version')
            assert again.claim.approval_id == first.claim.approval_id != second.claim.approval_id
            returned = await said(again)
            assert returned and not {early, monday, note, after, last} & set(returned), returned
            assert returned == before[:len(returned)], 'what its build was made from, in the same order'
            assert await said(second) == heard, 'the test of version 2 reads the same as before the return'

            await _return_to(api, wid, 2, 'on-to-2')
            on = await _tested(api, kernel, products, wid, 'newest-again')
            assert await said(on) == (*heard, last), 'no later build: nothing is left out'
            assert await typed_until(kernel, products, who, wid, again.claim.run_id) == (*heard, last), 'without an approval: as before'
    run_async(scenario())
