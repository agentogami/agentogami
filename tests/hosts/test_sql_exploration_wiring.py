"""04.88: explicit inert host activation, scoped to taskful compositions."""
from dataclasses import replace

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _secrets
from wiring_harness import settings_for
from agentogami.contracts import AgentSpec, EffectClass
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import kernel_factory, open_kernel
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async


@pytest.mark.parametrize('value', [None, 0, 1, 'false', 'true', {}])
def test_sql_exploration_host_opt_in_rejects_nonboolean_before_host_io(value):
    with pytest.raises(TypeError, match='SQL exploration requires an explicit trusted boolean'):
        kernel_factory(None, _sql_exploration=value)
    async def scenario():
        with pytest.raises(TypeError, match='SQL exploration requires an explicit trusted boolean'):
            async with open_kernel(None, None, _sql_exploration=value):
                pytest.fail('nonboolean SQL exploration reached host construction')
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('enabled', [False, True], ids=['default-off', 'explicit-on'])
def test_sql_exploration_factory_is_inert_and_keeps_taskless_targets_narrow(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch, enabled):
    tmp = tmp_path_factory.mktemp('sw')
    settings, client = settings_for(brain_api_db, tmp, brain_client), load_client(brain_client, 'dev')
    secrets, resolved = _secrets(), []
    original = secrets.resolve
    async def observe(ref):
        resolved.append(ref.secret)
        return await original(ref)
    monkeypatch.setattr(secrets, 'resolve', observe)
    # Assembly must never contact SQL or allocate a sandbox.
    from agentogami.adapters.sql import PostgresDriver
    async def forbidden(*args, **kwargs):
        pytest.fail('host assembly attempted native SQL')
    monkeypatch.setattr(PostgresDriver, 'read', forbidden)
    monkeypatch.setattr(PostgresDriver, 'probe', forbidden)
    async def scenario():
        model = CensusTransport('anthropic', [])
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            options = {'_sql_exploration': True} if enabled else {}
            factory = kernel_factory(client, http_client=http, _task_sandbox=configured_task_sandbox(), **options)
            async with factory(host) as kernel:
                tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                assert ('sql_explore' in {tool.name for tool in tools}) is enabled
                if enabled:
                    assert kernel.composer._sql_tools._credentials is kernel.composer._kept_queries.credentials
                else:
                    assert kernel.composer._sql_tools is None
            # A trusted standalone taskless host isolates composition from the
            # approved parent-to-child routing proof in the assembled journey.
            child = AgentSpec.model_validate({**client.spec.model_dump(mode='json'),
                'name': 'sql-free-customer', 'audience': 'customer', 'capabilities': {},
                'profile': 'act', 'tools': {'modules': []}})
            factory = kernel_factory(replace(client, spec=child), http_client=http, **options)
            async with factory(host) as kernel:
                assembled = await kernel.composer.assemble(kernel.spec_ref)
                child_kernel = kernel.composer._entry(assembled.engine).kernel
                child_tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                assert child_kernel._sql_tools is None and kernel.runtime._task_starts is None
                assert all(tool.effect is EffectClass.READ for tool in child_tools)
                assert 'sql_explore' not in {tool.name for tool in child_tools}
            assert not model.requests
            # Assembly resolves only the spec's model-provider keys: the chat route and, since the embedding role's
            # OpenRouter route (composer.assemble reads every declared model role). Never a SQL or database credential.
            assert set(resolved) <= {'anthropic_api_key', 'openai_api_key', 'openrouter_api_key'}
    run_async(scenario())
