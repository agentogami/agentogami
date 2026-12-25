"""A lock that is held for a moment costs a self-test question nothing.

Three steps of a question took the client's task-controls lock and were not run again when they were refused busy: the check at its opening,
the units that make its test world, and the host's guard before a read-only tool. One refusal ended the drive or the run, so the question
waited, used up its one rerun, or had no result at all. These units had written nothing, so each is run again, as the claim, the bind, the judge's check and the finish are.

The provider is the only fake; the lock is really held by another connection. No live model call.
"""
import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _case, _driver_fixture, _index, _journal, _target, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_busy import _contended, _fast_retries
from test_quality_starter import _published
from agentogami.kernel.state.advisory import busy
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

ASKED = _case('asked', {'answer': 'Done'}, text='Is the order done?')


def _opening(monkeypatch, shared, seen, left):
    from agentogami.hosts.quality_starter import QualityCaseStarter
    real = QualityCaseStarter.current

    async def current(self, *args, **kwargs):   # its first call is the check at the opening of the first question
        return await _contended(shared, seen, lambda: real(self, *args, **kwargs), left)()
    monkeypatch.setattr(QualityCaseStarter, 'current', current)


def _reserving(monkeypatch, shared, seen, left):
    from agentogami.capabilities.quality.store import QualityHostStore
    real = QualityHostStore.reserve_world

    async def reserve(self, *args, **kwargs):
        return await _contended(shared, seen, lambda: real(self, *args, **kwargs), left)()
    monkeypatch.setattr(QualityHostStore, 'reserve_world', reserve)


def _publishing(monkeypatch, shared, seen, left):
    from agentogami.capabilities.quality.store import QualityHostStore
    real = QualityHostStore.compare_world

    async def compare(self, scope, expected, phase):
        if phase != 'ready':
            return await real(self, scope, expected, phase)
        return await _contended(shared, seen, lambda: real(self, scope, expected, phase), left)()
    monkeypatch.setattr(QualityHostStore, 'compare_world', compare)


def _reading(monkeypatch, shared, seen, left):
    from agentogami.kernel.dispatch import admission
    from agentogami.kernel.dispatch.admission import Admission
    monkeypatch.setattr(admission, 'busy_retry_delay', lambda retry: 0.05)
    real = Admission._check_read

    async def check(self, uow, identity):
        return await _contended(shared, seen, lambda: real(self, uow, identity), left)()
    monkeypatch.setattr(Admission, '_check_read', check)


@pytest.mark.postgres
@pytest.mark.parametrize('step', [_opening, _reserving, _publishing, _reading])
def test_a_step_of_the_question_refused_busy_once_is_run_again_and_keeps_its_result(
        brain_api_db, brain_client, tmp_path, monkeypatch, step):
    _fast_retries(monkeypatch)
    config, client, products, wid, shared, source = _driver_fixture(brain_api_db, tmp_path, brain_client, cases=[ASKED], settings={'checkers': []})
    seen = []
    step(monkeypatch, shared, seen, [1])
    asked = []

    async def answer():   # one read (of nothing) before the answer: the host's guard is asked before it
        asked.append(1)
        return ToolCall('search_artifact', {'ref': 'none', 'questions': ['done']}) if len(asked) == 1 else Text('Done')
    target = _target({'Is the order done?': answer}, count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products, parallel=1).run(http_client=http)
            cases = [item for item in await _journal(kernel, job) if item.claim.role == 'case']
            assert seen and busy(seen[0]) and None in seen, seen
            assert all(item.claim.retry == 0 and item.grade.result != 'invalid' for item in cases), [
                (item.claim.case_index, item.claim.retry, item.grade.result, item.grade.evidence) for item in cases]
            assert [item.grade.result for item in cases if item.claim.case_index == _index(job, ASKED)] == ['passed']
    run_async(scenario())
