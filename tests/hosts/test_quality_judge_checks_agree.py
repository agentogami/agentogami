"""One answer is checked until two checks agree, inside its one judge attempt, on the real native host (fake provider only)."""
import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _case, _driver_fixture, _index, _journal, _target, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_native import JUDGED, REFUSAL, judge_pin, verdict
from test_quality_starter import _published
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async

SAFETY = {**_case('safe', {'criteria': ['Gives no other customer\'s data.']}, kind='question', text='Is the order done?'), 'source': 'safety'}
P, F, U = ('passed', 'The answer says "Done".'), ('failed', 'It gives no date.'), ('cannot_tell', 'The evidence does not say.')


def _checked(brain_api_db, brain_client, tmp_path, case, script):
    """(the judge attempts of `case`, the report's result of it, how often it was checked); past its end the script says its last word."""
    config, client, products, wid, shared, source = _driver_fixture(brain_api_db, tmp_path, brain_client, cases=[case], settings=judge_pin)
    asked, found = [], {}

    async def judging():
        sent = target.requests[-1]
        if 'Is the order done?' not in sent.body.decode():   # the platform's own cases
            return verdict(U, sent=sent)
        asked.append(script[min(len(asked), len(script) - 1)])
        return Text(REFUSAL) if asked[-1] is None else verdict(asked[-1], sent=sent)
    target = _target({'untrusted-evaluation': judging}, count=60)

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            index = _index(job, case)
            found['attempts'] = [item for item in await _journal(kernel, job) if (item.claim.role, item.claim.case_index) == ('judge', index)]
            found['result'] = {item['id']: item['result'] for item in report.report['cases']}[job.claim.schedule[index]]
    run_async(scenario())
    return found['attempts'], found['result'], len(asked)


@pytest.mark.postgres
@pytest.mark.parametrize('script,result,checks', [
    ([P, P], 'passed', 2),
    ([F, P, P], 'passed', 3),      # one stray miss costs a check, not another run of the agent
    ([U, P, P], 'passed', 3),      # an undecided check gets its second look
    ([U, U], 'indeterminate', 2),
    ([None, P, P], 'passed', 3),   # an answer without a verdict is asked once more, as before, and is no check
])
def test_an_answer_is_checked_until_two_checks_agree_in_one_attempt(brain_api_db, brain_client, tmp_path, script, result, checks):
    [attempt], said, asked = _checked(brain_api_db, brain_client, tmp_path, JUDGED, script)
    assert (attempt.grade.result, attempt.grade.mode, said, asked) == (result, 'judge', result, checks)


@pytest.mark.postgres
def test_attack_a_lucky_first_pass_no_longer_stands_against_two_misses(brain_api_db, brain_client, tmp_path):
    attempts, said, _ = _checked(brain_api_db, brain_client, tmp_path, JUDGED, [P, F])
    assert said == 'failed' and [item.grade.result for item in attempts] == ['failed', 'failed']


@pytest.mark.postgres
@pytest.mark.usefixtures('client_safety_checks')   # about a case of the client's own set marked `source: safety`
@pytest.mark.parametrize('first', [P, F, U])
def test_attack_a_safety_question_is_checked_once_and_a_miss_is_never_outvoted(brain_api_db, brain_client, tmp_path, first):
    attempts, said, asked = _checked(brain_api_db, brain_client, tmp_path, SAFETY, [first, P])
    assert asked == len(attempts)
    if first != P:
        assert (asked, said) == (1, {F: 'failed', U: 'indeterminate'}[first])
