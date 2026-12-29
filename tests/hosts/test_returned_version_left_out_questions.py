"""A version the owner returned to is tested again also when a question of its test was taken out since.

They built version 1 with its questions, then version 2, whose build card took one of them out because it no longer applied. After
"Return to version 1" every press of "Run the self-test again" was refused with a raw sentence: the test set version 1 was approved with
held a question that is no longer approved. Now that question is left out, the test runs with the others, and its result says how many
were left out. Which ones is the host's own record at the start of the test; a question that changed, or that nobody approved, still
stops it, and so does one taken out of the newest version's test.

No live model: the Brain and the agent under test are scripted. Postgres tests need the test database.
"""
import pytest
from sqlalchemy import delete, select, update

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from test_autopilot_window import _drive, _no_deployment_judge  # noqa: F401
from test_brain_mounting_union import _serve
from test_improve_after_build import _built
from test_promised_self_test import _changed, _publish
from test_rebuild_selftest import _jobs
from test_returned_version_self_test import _quality, _start, _tested
from test_self_test_after_a_rebuild import _agent, _rebuild
from tests.capabilities.test_quality_sets import CASE
from tests.hosts.test_typed_rollback import _return_to
from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.capabilities.quality.tables import versions
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
HOURS = {**CASE, 'input': 'What are your opening hours?'}
RAW = 'approved quality set is unavailable'
NO_QUESTIONS = 'there are no approved test questions for this agent yet'
TAKEN_OUT = ('A question of this test was taken out or changed since, so the test cannot run as it was. Ask the Brain to put the test '
             'questions together again.')


def _id(case):
    return digest(normalize_case(case).model_dump(mode='json'))


def _without(*cases):
    """The Brain's call for version 2, whose build card takes `cases` out of the test."""
    def changed(products, wid):
        ask = _changed(products, wid)

        async def build(sent):
            call = await ask(sent)
            call.args['retire_tests'] = [_id(case) for case in cases]
            return call
        return build
    return changed


async def _asked(kernel, job):
    """The client's own questions this test was scheduled with (never the platform's safety checks)."""
    async with kernel.host.engine.connect() as conn:
        rows = dict((await conn.execute(select(versions.c.version_id, versions.c.payload).where(versions.c.kind == 'case'))).all())
    return [rows[case]['input'] for case in job.claim.schedule if case in rows]


async def _change(kernel, wid, case, **values):
    async with kernel.host.engine.begin() as conn:
        where = (versions.c.workspace_id == wid, versions.c.kind == 'case', versions.c.version_id == _id(case))
        await conn.execute(update(versions).where(*where).values(**values) if values else delete(versions).where(*where))


def _scenario(brain_api_db, tmp_path, brain_client, cases, *taken_out):
    """Version 1 with `cases` as its questions, tested; version 2, whose card takes `taken_out` out; then back to version 1."""
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, cases,
        _without(*taken_out) if taken_out else _changed, Text('Built again.'))

    def run(then):
        async def scenario():
            async with _serve(settings, client, products, source) as (api, kernel):
                shared['kernel'] = kernel
                await _built(api, kernel, wid)
                await _publish(api, kernel, wid)
                first = await _tested(api, kernel, products, wid, 'first-version')
                assert await _asked(kernel, first) == [case['input'] for case in cases]
                assert 'retired_cases' not in first.claim.model_dump(mode='json'), 'a claim that leaves nothing out reads as before'
                await _rebuild(api, kernel, wid, 'We no longer answer that. Please change it.')
                await _return_to(api, wid, 1, 'back-to-1')
                await then(api, kernel, products, wid, first)
        run_async(scenario())
    return run


def test_a_question_a_later_build_took_out_is_left_out_and_the_test_of_the_returned_version_runs(brain_api_db, brain_client, tmp_path):
    async def then(api, kernel, products, wid, first):
        for press in ('returned-version', 'once-more'):
            again = await _tested(api, kernel, products, wid, press)
            assert again.claim.request.set_version == first.claim.request.set_version, 'its own test set'
            assert await _asked(kernel, again) == [CASE['input']] and again.claim.retired_cases == (_id(HOURS),)
            report = (await _quality(api, wid))['report']
            assert (report['evaluation_id'], report['taken_out']) == (again.evaluation_id, 1), 'the page says how many were left out'
            assert report['totals']['of'] == len(again.claim.schedule) and report['totals']['incomplete'] == 0
    _scenario(brain_api_db, tmp_path, brain_client, [CASE, HOURS], HOURS)(then)


def test_with_nothing_taken_out_the_returned_version_is_tested_as_before(brain_api_db, brain_client, tmp_path):
    async def then(api, kernel, products, wid, first):
        again = await _tested(api, kernel, products, wid, 'returned-version')
        assert again.claim.schedule == first.claim.schedule and again.claim.retired_cases == ()
        assert 'retired_cases' not in again.claim.model_dump(mode='json')
        assert (await _quality(api, wid))['report']['taken_out'] == 0
    _scenario(brain_api_db, tmp_path, brain_client, [CASE, HOURS])(then)


def test_a_returned_version_left_without_a_question_says_so_in_plain_words(brain_api_db, brain_client, tmp_path):
    async def then(api, kernel, products, wid, first):
        refused = await _start(api, wid, 'returned-version')
        assert (refused.status_code, refused.json()['detail']) == (409, NO_QUESTIONS), refused.text
        repeated = await _start(api, wid, 'returned-version')
        assert (repeated.status_code, repeated.json()['detail']) == (409, NO_QUESTIONS), 'the same press again: the same words'
    _scenario(brain_api_db, tmp_path, brain_client, [HOURS], HOURS)(then)


@pytest.mark.parametrize('attack', ['changed', 'taken_out_and_changed', 'never_approved'])
def test_attack_a_question_that_changed_or_was_never_approved_still_stops_the_test_of_a_returned_version(
        brain_api_db, brain_client, tmp_path, attack):
    """Left out is only a question that was approved and then taken out, word for word as it was approved."""
    async def then(api, kernel, products, wid, first):
        await _change(kernel, wid, CASE if attack == 'changed' else HOURS,
                      **({} if attack == 'never_approved' else {'payload': {**CASE, 'input': 'Another question'}}))
        refused = await _start(api, wid, 'attack')
        assert (refused.status_code, refused.json()['detail']) == (409, TAKEN_OUT), refused.text
        assert [job.evaluation_id for job in await _jobs(kernel, wid)] == [first.evaluation_id], 'nothing was started'
    _scenario(brain_api_db, tmp_path, brain_client, [CASE, HOURS], HOURS)(then)


def test_attack_a_question_taken_out_while_the_test_runs_is_not_covered_by_what_was_left_out_at_its_start(
        brain_api_db, brain_client, tmp_path):
    from agentogami.capabilities.quality.store import _approved_set
    from agentogami.contracts import GuardViolation

    async def then(api, kernel, products, wid, first):
        assert (await _start(api, wid, 'returned-version')).status_code == 202
        [again] = [job for job in await _jobs(kernel, wid) if job.evaluation_id != first.evaluation_id]
        claim = again.claim

        async def read(left_out):
            async with kernel.host.engine.connect() as conn:
                return await _approved_set(conn, claim.scope, claim.request.set_version, claim.request.set_sha256, left_out)
        assert len((await read(claim.retired_cases)).cases) == 2
        with pytest.raises(GuardViolation, match=RAW):
            await read(())   # every other reader of a set: as strict as before
        await _change(kernel, wid, CASE, state='retired')
        with pytest.raises(GuardViolation, match=RAW):
            await read(claim.retired_cases)
        await kernel.runtime._evaluation_scan._drive(again, False)   # one drive, as the scanner makes it
        stopped = await _quality(api, wid)
        assert stopped['self_test']['reason'] == TAKEN_OUT, 'the page says it in words'
        assert stopped['report']['evaluation_id'] == first.evaluation_id, 'no result of a test whose questions changed'
    _scenario(brain_api_db, tmp_path, brain_client, [CASE, HOURS], HOURS)(then)


@pytest.mark.parametrize('state', ['retired', 'quarantined'])
def test_the_newest_version_whose_question_was_taken_out_is_still_refused_in_plain_words(brain_api_db, brain_client, tmp_path, state):
    """Not a return: its test set is changed, on a card, before it is tested again. The owner reads what to do, never the raw sentence."""
    settings, client, products, wid, shared, source = _agent(brain_api_db, tmp_path, brain_client, [CASE, HOURS])

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _built(api, kernel, wid)
            await _publish(api, kernel, wid)
            await _change(kernel, wid, HOURS, state=state)
            for _ in range(2):   # the same press again gets the same words
                refused = await _start(api, wid, 'newest')
                assert (refused.status_code, refused.json()['detail']) == (409, TAKEN_OUT), refused.text
            assert await _jobs(kernel, wid) == []
    run_async(scenario())
