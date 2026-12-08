"""Evaluation paid the one-hour cache-write premium for prefixes never read again.

The brain's own conversation read 93% of its input from cache; the built agent's self-test cases 40% (a case is one short run:
its last step's write is never read) and the judge 0% (274,000 tokens written that nobody read: a judge request is unique per
case). A case run is a root run of the person (the self-test's owner), so `run_ttl` gave it the deployment's hour ((4)
says 5m for machine-paced runs).

End to end on the real native host, the provider the only fake: the deployment is `cache: on` with `cache_ttl: 1h` on every
Anthropic row. What is proved, off the wire bodies:

- a person's brain turn still sends one-hour markers;
- every request of a self-test case run sends markers, all with the 5-minute TTL (the test-world kernel is machine-paced);
- a judge request carries no `cache_control` anywhere in its body.
"""
import json
from dataclasses import replace

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from test_brain_mounting_union import _serve
from test_quality_driver import _driver_fixture, _target, brain_api_db  # noqa: F401  (fixture)
from test_quality_judge_native import JUDGED, judge_pin, judge_reply
from test_quality_starter import _published
from agentogami.kernel.compose import DeploySpec
from agentogami.testing.db import run_async
from agentogami.testing.quality import CASE

JUDGE_TAG = 'untrusted-evaluation'


def markers(body):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if 'cache_control' in node:
                found.append(node['cache_control']['ttl'] if isinstance(node['cache_control'], dict) else node['cache_control'])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(body)
    return found


def one_hour_everywhere(client):
    """The client with every Anthropic row `cache: on` (its admin check recorded) and the deployment's TTL one hour."""
    raw = client.deploy.model_dump(mode='json')
    raw['cache_ttl'] = '1h'
    for provider in raw['providers'].values():
        if provider['wire'] == 'anthropic':
            for model in provider['models'].values():
                model.update(cache='on', cache_checked='2026-10-18')
    return replace(client, deploy=DeploySpec.model_validate(raw))


@pytest.mark.postgres
def test_self_test_cases_send_five_minute_markers_judges_none_and_the_brain_keeps_an_hour(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    from agentogami.hosts import quality_evaluation
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    monkeypatch.setattr(quality_evaluation, 'never_judged', lambda *args: [])
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, JUDGED], settings=judge_pin)
    client = one_hour_everywhere(client)

    async def judging():
        return await judge_reply(target.requests[-1])
    target = _target({JUDGE_TAG: judging}, count=40)

    async def scenario():
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            async with httpx.AsyncClient(transport=target) as http:
                await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
    run_async(scenario())

    brain = [json.loads(request.body) for request in source.requests]
    assert brain and all(markers(body) for body in brain), 'a brain turn sent no marker'
    assert {ttl for body in brain for ttl in markers(body)} == {'1h'}, "a person's brain turn lost its hour"
    judges = [request.body.decode() for request in target.requests if JUDGE_TAG in request.body.decode()]
    cases = [json.loads(request.body) for request in target.requests if JUDGE_TAG not in request.body.decode()]
    assert judges and cases, (len(judges), len(cases))
    leaked = [body for body in judges if 'cache_control' in body]
    assert not leaked, f'{len(leaked)} of {len(judges)} judge requests carry a cache marker'
    assert all(markers(body) for body in cases), 'a case request sent no marker: a machine-paced run still caches'
    assert {ttl for body in cases for ttl in markers(body)} == {'5m'}, 'a self-test case sent an hour-long marker'
