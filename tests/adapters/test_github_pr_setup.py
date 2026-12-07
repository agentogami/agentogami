"""04.54: provider evidence for the owner-approved trusted PR connector."""
import httpx
import pytest

from agentogami.adapters import github_pr
from agentogami.adapters.http.connector import DestinationContract, HttpConnector
from agentogami.testing.db import run_async


async def probe_setup(*, mutation=None, final_rules=None, response=None):
    rule = {'type': 'update', 'ruleset_id': 7, 'ruleset_source_type': 'Repository',
        'ruleset_source': 'owner/project', 'parameters': {'update_allows_fetch_and_merge': False}}
    policy = {'id': 7, 'target': 'branch', 'source_type': 'Repository', 'source': 'owner/project',
        'enforcement': 'active', 'conditions': {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}},
        'rules': [{'type': 'update', 'parameters': {'update_allows_fetch_and_merge': False}}],
        'bypass_actors': []}
    if mutation is not None:
        mutation(rule, policy)
    calls = []
    def handle(request):
        calls.append(request)
        if response is not None:
            if isinstance(response, Exception):
                raise response
            return response
        data = policy if '/rulesets/' in request.url.path else [rule]
        if len(calls) == 3 and final_rules is not None:
            data = final_rules
        return httpx.Response(200, json=data)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        http = HttpConnector(client, DestinationContract(scheme='https', host='api.github.com',
            idempotency_header=None), env='test')
        result = await github_pr.main_update_blocked(http, repository='owner/project', actor_id=42, timeout_s=5)
    return result, calls


def test_pr_setup_rejects_nonboolean_update_permission():
    def malformed(rule, policy):
        rule['parameters']['update_allows_fetch_and_merge'] = 0
        policy['rules'][0]['parameters']['update_allows_fetch_and_merge'] = 0
    result, _ = run_async(probe_setup(mutation=malformed))
    assert result is False, 'malformed provider policy cannot certify a merge prohibition'


@pytest.mark.parametrize('mutation', [
    lambda r, p: p.pop('bypass_actors'),
    lambda r, p: p.update(bypass_actors=None),
    lambda r, p: p.update(bypass_actors=[{'actor_type': 'User', 'actor_id': 42, 'bypass_mode': 'pull_request'}]),
    lambda r, p: p.update(bypass_actors=[{'actor_type': 'Team', 'actor_id': 8, 'bypass_mode': 'always'}]),
    lambda r, p: p.update(bypass_actors=[{'actor_type': 'RepositoryRole', 'actor_id': 5, 'bypass_mode': 'always'}]),
    lambda r, p: p.update(enforcement='evaluate'),
    lambda r, p: p.update(source='other/repo'),
    lambda r, p: p.update(conditions={'ref_name': {'include': ['refs/heads/main'], 'exclude': ['refs/heads/main']}}),
    lambda r, p: p.update(rules=[{'type': 'pull_request'}]),
    lambda r, p: r.update(type='pull_request'),
    lambda r, p: r.update(ruleset_source_type='Organization'),
])
def test_pr_setup_refuses_missing_bypass_or_unsupported_provider_evidence(mutation):
    result, _ = run_async(probe_setup(mutation=mutation))
    assert result is False


def test_pr_setup_refuses_protection_removed_during_probe():
    result, _ = run_async(probe_setup(final_rules=[]))
    assert result is False


@pytest.mark.parametrize('response', [httpx.Response(403, json={'message': 'private'}),
    httpx.Response(200, json=None), httpx.Response(200, json=[]), httpx.ReadTimeout('private')])
def test_pr_setup_never_retries_or_accepts_unprovable_protection(response):
    result, calls = run_async(probe_setup(response=response))
    assert result is False
    assert len(calls) == 1


def test_pr_setup_requires_live_exact_main_update_restriction():
    async def check():
        calls = []
        def handle(request):
            calls.append(request)
            if request.url.path == '/repos/owner/project/rules/branches/main':
                return httpx.Response(200, json=[{'type': 'update', 'ruleset_id': 7,
                    'ruleset_source_type': 'Repository', 'ruleset_source': 'owner/project',
                    'parameters': {'update_allows_fetch_and_merge': False}}])
            if request.url.path == '/repos/owner/project/rulesets/7':
                return httpx.Response(200, json={'id': 7, 'target': 'branch',
                    'source_type': 'Repository', 'source': 'owner/project', 'enforcement': 'active',
                    'conditions': {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}},
                    'rules': [{'type': 'update', 'parameters': {'update_allows_fetch_and_merge': False}}],
                    'bypass_actors': [{'actor_type': 'User', 'actor_id': 99, 'bypass_mode': 'always'}]})
            raise AssertionError(request.url.path)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            http = HttpConnector(client, DestinationContract(scheme='https', host='api.github.com',
                idempotency_header=None), env='test')
            probe = getattr(github_pr, 'main_update_blocked', None)
            assert probe is not None, 'PR activation needs provider proof that its actor cannot update main'
            assert await probe(http, repository='owner/project', actor_id=42, timeout_s=5)
        assert len(calls) == 3, 'mutable active rule must be reobserved after reading its bypass policy'
        assert all(request.method == 'GET' for request in calls)
    run_async(check())
