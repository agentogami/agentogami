"""T03.25: trusted act factories connect to actual host services and native deps."""
from contextlib import AsyncExitStack
from dataclasses import replace

import httpx
from test_api import api_db
from wiring_harness import settings_for

from agentogami.hosts import __main__ as main_module
from agentogami.hosts import requirements as requirement_module
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.dispatch.resolution import OperatorQueue
from agentogami.testing.brain_build import fixture_client
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.conformance.composition import PlaceholderSecrets
from agentogami.testing.db import run_async

import pytest
from agentogami.testing.fixture_harness import fixture_setup


@pytest.mark.postgres
def test_act_host_consumes_real_factories_and_injects_native_destination(api_db, tmp_path, monkeypatch):
    from brain.build import build_agent
    actual = requirement_module.act_requirements()
    called = []
    def observed(name, factory):
        def build(*args, **kwargs):
            called.append(name)
            return factory(*args, **kwargs)
        return build
    bound = replace(actual, approval_endpoint=observed("approval", actual.approval_endpoint),
                    scanner=observed("scanner", actual.scanner),
                    reconciler=observed("recovery", actual.reconciler),
                    operator_queue=observed("queue", actual.operator_queue))
    monkeypatch.setattr(requirement_module, "act_requirements", lambda: bound)
    client = fixture_client()
    settings = settings_for(api_db, tmp_path, client.root)
    [fixture] = build_agent.fixtures
    with fixture_setup(fixture) as inputs:
        async def go():
            census = CensusTransport("anthropic", [])
            async with httpx.AsyncClient(transport=census) as http, bootstrap(
                    settings, secrets=PlaceholderSecrets()) as host:
                async with open_kernel(host, client, http_client=http,
                                       client_deps=inputs.native_destination) as kernel:
                    assert isinstance(getattr(kernel, "operator_queue", None), OperatorQueue), "act operator queue is not wired"
                    assert kernel.composer._client_deps is inputs.native_destination
                    assert kernel.act_requirements is bound and kernel.composer._act_requirements is bound
                    assert host.engine.dialect.name == "postgresql"
                    app = create_app(kernel, await authenticator_for(kernel))
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                        assert (await api.get("/api/approvals")).status_code == 401
                    async with AsyncExitStack() as stack:
                        await main_module._start_loops(stack, settings, kernel.runtime,
                            reconcile=kernel.recovery.reconcile_admitted, scanner_factory=bound.scanner)
                    assert called == ["recovery", "queue", "approval", "scanner"]
                    assert census.requests == []
        run_async(go())
