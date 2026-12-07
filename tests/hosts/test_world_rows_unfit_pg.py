"""Self-test bug 2026-12-02 (both home stacks, dev 49e6e01be; Stack 1 ws_a893a969a147, Stack 2 ws_0c5ab9d44e15): every case of
the self-test ended `invalid` about 3 s after it started, before any model request, and the worker logged only "ValueError".

The brain had staged get_sample_world's made-up world with its text columns retyped `integer` (the rows still said "pending" and
the tenant's name). Staging and approval took it, and every case's world creation then failed at its INSERT
(`ScratchPostgres.create`: `ValueError('world_provision_failed')`), so each attempt and its rerun was invalid: 34 attempts and 6 of 6.
The staging now refuses such a world (tests/capabilities/test_quality_payload_refusal.py); a world approved before that rule is
refused here, at the self-test's admission that `eval_run` and the client's "Run the self-test again" share, by its column and with
the way out, before any job, task or model request. The world is the stack's; nothing else differs from an ordinary self-test.
"""
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _results, _serve, _turn
from test_quality_evaluation_route import _jobs, _post, _prepare, _route_runs
from test_quality_starter import _fixture
from test_selftest_evicted import _script
from agentogami.adapters.test_world import postgres as world_sql
from agentogami.hosts import test_world
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _no_deployment_judge(monkeypatch):
    from agentogami.hosts import quality_judge
    monkeypatch.setattr(quality_judge, 'deployment_judge', lambda deploy, spec: None)


@pytest.fixture
def retyped_world(monkeypatch):
    """The world the brain staged on the stacks: get_sample_world's, every column declared integer. Its staging and approval
    pass as they did before the rule (`state['staging']`), so it is the approved world the admission names."""
    made = test_world.demo_fixture

    def retyped(scope):
        fixture = made(scope).model_dump(mode='json', by_alias=True)
        for column in fixture['schema']['schemas'][0]['tables'][0]['columns']:
            column['type'] = 'integer'
        return test_world.normalize_fixture(fixture)
    monkeypatch.setattr(test_world, 'demo_fixture', retyped)
    state = {'staging': True}
    checked = world_sql.world_problem
    monkeypatch.setattr(world_sql, 'world_problem', lambda fixture: None if state['staging'] else checked(fixture))
    return state


@pytest.mark.postgres
def test_a_self_test_of_a_world_whose_rows_do_not_fit_is_refused_before_any_run_by_its_column(
        brain_api_db, brain_client, tmp_path, retyped_world):
    settings, client, products, wid, shared, _ = _fixture(brain_api_db, tmp_path, brain_client)
    source = CensusTransport('anthropic', _script(products, wid, shared, settings))

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            await _prepare(api, kernel, wid, 'w-build')
            for name in ('set-draft', 'set-publish', 'fixture-draft', 'fixture-publish'):
                await _turn(api, kernel, wid, 'w-' + name)
            retyped_world['staging'] = False
            await _turn(api, kernel, wid, 'w-eval')
            shown = str(_results(source)[-1])
            assert 'no test world can be made' in shown and 'is declared integer but a row holds text' in shown, shown
            assert 'world_unbuildable' in shown and 'publish_quality_change' in shown, shown
            assert 'pending' not in shown, shown
            assert await _jobs(kernel, wid) == [], 'a self-test whose world can never be made was admitted'
            sent = len(source.requests)
            response = await _post(api, wid, 'button-1')
            assert response.status_code == 409, response.text
            detail = response.json()['detail']
            assert 'no test world can be made' in detail and 'Run the self-test again' in detail, detail
            assert await _jobs(kernel, wid) == [] and len(source.requests) == sent, 'a refused start made a job or a model request'
            [(_run, status, result)] = await _route_runs(kernel)
            assert status == 'completed' and result == 'Did not start the self-test: ' + detail, result   # recorded
    run_async(scenario())
