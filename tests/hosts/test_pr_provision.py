"""04.54 operator trust is explicit, scoped, expiring and bound to secret material."""
import hashlib
import importlib.util
import json

import pytest

from agentogami.contracts import GuardViolation, Scope, Secret, SecretRef, SecretUnavailable
from agentogami.testing.db import run_async


def operator_record():
    return {'version': 1, 'client_id': 'client', 'tenant_id': 'tenant',
        'repository': 'owner/project', 'repository_id': 17, 'actor_id': 42,
        'credential': {'secret': 'github-pr-v1'}, 'credential_version': 'v1',
        'credential_sha256': hashlib.sha256(b'unit-only-synthetic-token').hexdigest(),
        'selected_repository_ids': [17],
        'grants': {'metadata': 'read', 'contents': 'write', 'pull_requests': 'write'},
        'verified_at': 100, 'valid_until': 200, 'credential_expires_at': 300,
        'operator_subject': 'operator', 'evidence_ref': 'operator-audit/record-17',
        'author_name': 'Approved Author', 'author_email': 'author@example.test',
        'main_policy': {'id': 7, 'target': 'branch', 'source_type': 'Repository',
            'source': 'owner/project', 'enforcement': 'active',
            'conditions': {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}},
            'rules': [{'type': 'update', 'parameters': {'update_allows_fetch_and_merge': False}}],
            'bypass_actors': [{'actor_type': 'RepositoryRole', 'actor_id': 5, 'bypass_mode': 'always'}]},
        'bypass_exclusions': [{'actor_type': 'RepositoryRole', 'actor_id': 5,
            'subject_id': 42, 'evidence_ref': 'operator-audit/role-is-write'}]}


def test_pr_provision_has_real_scoped_file_loader_and_defaults_off(tmp_path):
    assert importlib.util.find_spec('agentogami.hosts.pr_provision'), 'trusted operator setup needs a concrete file loader'
    from agentogami.hosts.pr_provision import ProvisionSource
    assert ProvisionSource.configured(None, scope=Scope(client_id='client', tenant_id='tenant'), clock=lambda: 150) is None
    path = tmp_path / 'operator.json'
    path.write_text(json.dumps(operator_record()), encoding='utf-8')
    source = ProvisionSource.configured(path, scope=Scope(client_id='client', tenant_id='tenant'), clock=lambda: 150)
    value = source.read()
    assert value.repository == 'owner/project' and value.actor_id == 42
    assert value.credential == SecretRef(secret='github-pr-v1')
    record = operator_record()
    record['valid_until'] = 150
    path.write_text(json.dumps(record), encoding='utf-8')
    with pytest.raises(GuardViolation):
        source.read()  # no cached trust after record expiry/change


@pytest.mark.parametrize('mutation', [
    lambda r: r.update(tenant_id='other'),
    lambda r: r.update(selected_repository_ids=[17, 18]),
    lambda r: r['grants'].update(administration='write'),
    lambda r: r['grants'].update(workflows='write'),
    lambda r: r.update(valid_until=150),
    lambda r: r.update(valid_until=301),
    lambda r: r.update(verified_at=151),
    lambda r: r.update(bypass_exclusions=[]),
    lambda r: r['main_policy']['rules'][0]['parameters'].update(update_allows_fetch_and_merge=0),
    lambda r: r['main_policy'].update(enforcement='evaluate'),
])
def test_pr_provision_refuses_widening_expiry_and_incomplete_operator_evidence(tmp_path, mutation):
    from agentogami.hosts.pr_provision import ProvisionSource
    record = operator_record()
    mutation(record)
    path = tmp_path / 'operator.json'
    path.write_text(json.dumps(record), encoding='utf-8')
    with pytest.raises(GuardViolation):
        ProvisionSource.configured(path, scope=Scope(client_id='client', tenant_id='tenant'), clock=lambda: 150).read()


def test_pr_provision_pins_actual_secret_and_rejects_rotation_without_reverification(tmp_path):
    from agentogami.hosts.pr_provision import ProvisionSource
    path = tmp_path / 'operator.json'
    path.write_text(json.dumps(operator_record()), encoding='utf-8')
    source = ProvisionSource.configured(path, scope=Scope(client_id='client', tenant_id='tenant'), clock=lambda: 150)
    calls = []
    async def resolve(ref):
        calls.append(ref)
        return Secret('unit-only-synthetic-token' if len(calls) == 1 else 'rotated-synthetic-token')
    async def check():
        pinned = source.secret_resolver(resolve, source.read())
        assert isinstance(await pinned(SecretRef(secret='github-pr-v1')), Secret)
        with pytest.raises(SecretUnavailable):
            await pinned(SecretRef(secret='github-pr-v1'))
        with pytest.raises(SecretUnavailable):
            await pinned(SecretRef(secret='unrelated'))
        assert len(calls) == 2
    run_async(check())


@pytest.mark.parametrize('change', [None, 'actor', 'repository', 'admin', 'rule', 'bypass', 'gone'])
def test_pr_operator_observation_rechecks_visible_facts_without_inventing_hidden_bypass(tmp_path, change):
    import httpx
    from agentogami.adapters import github_pr
    from agentogami.adapters.http.connector import DestinationContract, HttpConnector
    from agentogami.hosts.pr_provision import ProvisionSource
    observe = getattr(github_pr, 'operator_observation_matches', None)
    assert observe is not None, 'operator provisioning must recheck current provider identity and visible policy'
    path = tmp_path / 'operator.json'
    path.write_text(json.dumps(operator_record()), encoding='utf-8')
    record = ProvisionSource.configured(path, scope=Scope(client_id='client', tenant_id='tenant'), clock=lambda: 150).read()
    calls = []
    def handle(request):
        calls.append(request)
        if request.url.path == '/user':
            data = {'id': 43 if change == 'actor' else 42, 'type': 'User'}
        elif request.url.path == '/repos/owner/project':
            data = {'id': 18 if change == 'repository' else 17, 'full_name': 'owner/project',
                'default_branch': 'main', 'permissions': {'admin': change == 'admin'}}
        elif '/rulesets/' in request.url.path:
            data = record.main_policy
            data.pop('bypass_actors')  # GitHub deliberately hides these from the unprivileged publisher.
            if change == 'bypass':
                data['bypass_actors'] = []  # visible disagreement is not allowed to use operator fallback.
        else:
            data = [{'type': 'update', 'ruleset_id': 7, 'ruleset_source_type': 'Repository',
                'ruleset_source': 'owner/project', 'parameters': {'update_allows_fetch_and_merge': change == 'rule'}}]
            if change == 'gone' and len(calls) == 5:
                data = []
        return httpx.Response(200, json=data)
    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            http = HttpConnector(client, DestinationContract(scheme='https', host='api.github.com',
                idempotency_header=None), env='test')
            assert await observe(http, record, timeout_s=5) is (change is None)
        assert all(call.method == 'GET' for call in calls)
    run_async(check())
