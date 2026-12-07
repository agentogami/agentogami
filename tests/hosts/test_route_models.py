"""phase 2 (docs/refactor/specs/model-route.md §2): a served agent whose deploy rows the Go live deployer rewrote to a direct
route sends that route's model ids, read from `deploy/<env>.route.yaml` beside its deploy file (`hosts/route_models.py`). Neither the
deploy file's schema nor the spec changes (CONTRACTS stays 9.1.0): the role keeps naming the spec's `provider:model`, and only the id
the request carries is the route's.

Attack-asserting: a route file that names a row or a model the deploy file does not serve, an id the route's provider would refuse, or
a direct row whose model has no route id is refused at start, by name; a refused id never builds a client.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from test_wiring import run_one, wiring_db  # noqa: F401  (wiring_db is a fixture)
from wiring_harness import FAKE_KEY, copy_client, edit_yaml, key_secrets, principal, restored_imports, settings_for

from agentogami.contracts import RunStatus, SpecRejected
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.route_models import RouteModelsRefused, load_route_models
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose import load_deploy
from agentogami.kernel.state import run_async
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import PgSchema

MANTLE = 'https://bedrock-mantle.eu-central-1.api.aws/anthropic'
MODEL = 'claude-sonnet-4-6'


def routed_client(tmp_path: Path, mapping: Any = ...) -> Path:
    root = copy_client(tmp_path)
    edit_yaml(root / 'deploy' / 'dev.yaml', lambda deploy: deploy['providers']['anthropic'].update(base_url=MANTLE))
    if mapping is not ...:
        (root / 'deploy' / 'dev.route.yaml').write_text(yaml.safe_dump(mapping))
    return root


def loaded(root: Path) -> dict:
    return load_route_models(root, 'dev', load_deploy(root / 'deploy' / 'dev.yaml'))


def test_the_route_file_maps_each_direct_rows_model_to_its_route_id(tmp_path: Path) -> None:
    root = routed_client(tmp_path, {'models': {'anthropic': {MODEL: 'anthropic.claude-sonnet-5-5'}}})
    assert loaded(root) == {'anthropic': {MODEL: 'anthropic.claude-sonnet-5-5'}}


def test_no_route_file_and_no_direct_row_is_nothing_to_map(tmp_path: Path) -> None:
    assert loaded(copy_client(tmp_path)) == {}


REFUSED = {
    'a direct row with no route id': (..., 'no route model id'),
    'an unknown provider': ({'models': {'nowhere': {MODEL: 'anthropic.claude-sonnet-5-5'}}}, 'nowhere'),
    'an unknown model': ({'models': {'anthropic': {'code/other': 'anthropic.claude-other'}}}, 'code/other'),
    'a gateway row': ('gateway', 'not a direct route'),
    'an id without anthropic.': ({'models': {'anthropic': {MODEL: 'claude-sonnet-5-5'}}}, 'anthropic.'),
    'a global profile': ({'models': {'anthropic': {MODEL: 'global.anthropic.claude-sonnet-5-5'}}}, 'no region'),
    'another key': ({'models': {}, 'routes': {}}, 'routes'),
    'not a mapping': (['a'], 'mapping'),
}


@pytest.mark.parametrize('case', REFUSED)
def test_a_route_file_that_does_not_fit_the_deploy_file_is_refused_by_name(tmp_path: Path, case: str) -> None:
    mapping, why = REFUSED[case]
    if mapping == 'gateway':
        root = copy_client(tmp_path)
        (root / 'deploy' / 'dev.route.yaml').write_text(yaml.safe_dump({'models': {'anthropic': {MODEL: 'anthropic.claude-sonnet-5-5'}}}))
    else:
        root = routed_client(tmp_path, mapping)
    with pytest.raises(RouteModelsRefused) as refused:
        loaded(root)
    assert why in str(refused.value)


@pytest.mark.postgres
def test_a_served_routed_agent_sends_the_route_model_id_to_the_routes_host_with_its_key(wiring_db: PgSchema, tmp_path: Path) -> None:
    root = routed_client(tmp_path, {'models': {'anthropic': {MODEL: 'anthropic.claude-sonnet-5-5'}}})
    settings = settings_for(wiring_db, tmp_path, root)
    shared = CensusTransport('anthropic', [])                     # the host's shared client: nothing may reach it
    routed = CensusTransport('anthropic', [Text('hello')])
    who = principal(settings.client_id)

    async def scenario() -> Any:
        async with httpx.AsyncClient(transport=shared) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, _routed_transport=routed) as kernel:
                run_id = await run_one(kernel, who)
                return await kernel.runtime.result(run_id, who)

    with restored_imports():
        put_client_on_path(root)
        result = run_async(scenario())
    assert result.status is RunStatus.COMPLETED and result.output == 'hello'
    assert shared.requests == [], 'a routed model never uses the shared client'
    [sent] = routed.requests
    url = httpx.URL(sent.url)    # the host's runs use pydantic-ai's beta client: `?beta=true` (phase 3 checks Mantle takes it live)
    assert (url.scheme, url.host, url.path) == ('https', 'bedrock-mantle.eu-central-1.api.aws', '/anthropic/v1/messages')
    headers = dict(sent.headers)
    assert headers['authorization'] == f'Bearer {FAKE_KEY}' and 'x-api-key' not in headers
    import json
    assert json.loads(sent.body)['model'] == 'anthropic.claude-sonnet-5-5'


@pytest.mark.postgres
def test_a_served_direct_row_without_its_route_file_refuses_to_start(wiring_db: PgSchema, tmp_path: Path) -> None:
    root = routed_client(tmp_path)
    settings = settings_for(wiring_db, tmp_path, root)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http):
                pass

    with restored_imports():
        put_client_on_path(root)
        with pytest.raises(SpecRejected, match='no route model id') as refused:
            run_async(scenario())
    # The host's one start line names the file and the reason, not only "its validation"
    from agentogami.hosts.refusals import refusal_for
    line = refusal_for(refused.value, None).why
    assert 'deploy/dev.route.yaml' in line and 'no route model id' in line



def test_an_embedding_role_on_a_direct_row_is_refused_at_start(tmp_path: Path) -> None:
    """Spec section 9 Q3: Mantle and Foundry serve no embeddings."""
    from types import SimpleNamespace
    root = routed_client(tmp_path, {'models': {'anthropic': {MODEL: 'anthropic.claude-sonnet-5-5'}}})
    spec = SimpleNamespace(models={'main': SimpleNamespace(model=f'anthropic:{MODEL}', fallback=()),
                                   'embedding': SimpleNamespace(model=f'anthropic:{MODEL}', fallback=())})
    with pytest.raises(RouteModelsRefused, match='embedding'):
        load_route_models(root, 'dev', load_deploy(root / 'deploy' / 'dev.yaml'), spec)
    spec.models.pop('embedding')
    assert load_route_models(root, 'dev', load_deploy(root / 'deploy' / 'dev.yaml'), spec)


@pytest.mark.postgres
def test_the_hosts_one_routed_client_serves_every_run_and_is_closed_with_the_host(wiring_db: PgSchema, tmp_path: Path) -> None:
    """Review item 7: the runtime assembles the agent at every run, so a client per model would be one per run that nobody closes;
    the host builds one routed client (no environment, no redirects) beside its shared one and closes it the same way."""
    root = routed_client(tmp_path, {'models': {'anthropic': {MODEL: 'anthropic.claude-sonnet-5-5'}}})
    settings = settings_for(wiring_db, tmp_path, root)
    routed = CensusTransport('anthropic', [Text('one'), Text('two')])
    who = principal(settings.client_id)

    async def scenario() -> Any:
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, 'dev'), http_client=http, _routed_transport=routed) as kernel:
                client = kernel.composer._routed_client
                assert client is not None and client.trust_env is False and client.follow_redirects is False
                for _ in range(2):
                    await run_one(kernel, who)
            return client

    with restored_imports():
        put_client_on_path(root)
        client = run_async(scenario())
    assert len(routed.requests) == 2 and client.is_closed
