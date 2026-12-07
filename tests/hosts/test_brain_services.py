"""03.26 / T05.10: the real host startup shares the brain proposal store with the workspace stream (05.75 retired the legacy activation factory)."""
from dataclasses import replace

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, TOKENS, _secret_values  # noqa: F401

from agentogami.adapters.secrets import EnvSecretResolver
from brain.kernel import brain_agentspec
from agentogami.hosts.client import load_client
from agentogami.testing.db import run_async


# 05.75: `client_model_factory` (the trusted-activation factory that built a legacy `AnthropicClient` / `OpenAICompatClient` for
# `AgentHost`) is gone: it had no production caller (the client's model is built from its deploy file by `kernel.compose`, through
# `kernel.gateway.build_model`). Its case, `test_brain_activation_factory_uses_only_trusted_role_provider_and_secret[anthropic|openai]`,
# retires with these twins in tests/kernel/gateway/test_provider_config.py: the provider, wire and base URL are the deploy file's
# (`test_a_provider_off_the_shipped_file_is_refused`, `test_a_wrong_wire_is_refused`,
# `test_the_base_urls_are_the_deploy_files_and_no_env_moves_them`), the key is the secret reference's and an unresolvable one is
# refused (`test_an_unresolvable_key_is_refused_and_never_swapped`), and the roles build on the census transport
# (`test_the_shipped_roles_build_and_reach_anthropic_on_the_census`).


@pytest.mark.postgres
def test_t0510_real_host_startup_shares_brain_proposal_store_with_workspace_stream(
    brain_api_db, brain_client, tmp_path, monkeypatch,
):
    """Exercise actual _run -> serve -> create_app and the real proposal writer."""
    import asyncio
    from contextlib import asynccontextmanager
    import json
    from types import SimpleNamespace

    import httpx
    from sqlalchemy import func, select
    from test_api_events import Viewer, events_of

    from agentogami.contracts import Principal
    from brain.build_destination import BrainBuildDestination
    from brain.proposal import BrainProposalDestination
    from agentogami.testing.brain_build import _BindOnlyHost
    from agentogami.hosts import __main__ as host_main
    from agentogami.hosts import brain as host_brain
    from agentogami.hosts.settings import HostSettings
    from agentogami.kernel.state import tables

    settings = HostSettings(database_url=brain_api_db.url.render_as_string(hide_password=False),
                            client_id="brain-events-startup", client_root=brain_client,
                            artifacts_dir=tmp_path / "artifacts", port=0)
    client = replace(load_client(brain_client, "dev"), spec=brain_agentspec())
    configured = tmp_path / "retained-workspaces"
    monkeypatch.setenv("WORKSPACES_DIR", str(configured))
    captured, checked = [], []
    real_deps, real_api, real_serve = host_brain.host_brain_deps, host_main._api, host_main.serve
    stop_event = []

    async def observe_deps(*args, **kwargs):
        result = await real_deps(*args, **kwargs)
        assert result is not None
        captured.append(kwargs["products"])
        return result

    async def observe_serve(settings, stop, **kwargs):
        stop_event.append(stop)
        return await real_serve(settings, stop, **kwargs)

    @asynccontextmanager
    async def observe_api(app, sock):
        async with real_api(app, sock) as address:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as api:
                auth = {"Authorization": "Bearer " + TOKENS["alice"]}
                response = await api.post("/api/workspaces", json={}, headers=auth)
                assert response.status_code == 201, response.text
                wid = response.json()["workspace_id"]
            assert captured[0] is app.state.products, "brain and API received separate product services"
            principal = Principal(client_id=settings.client_id, tenant_id="t1", subject_id="u1", kind="user", scopes=())
            # This startup/stream fixture admits no run. Use an authenticated
            # test destination over the observed store, not a fabricated run identity.
            destination = await asyncio.to_thread(lambda: BrainBuildDestination(
                captured[0].owned(principal, wid), _BindOnlyHost(),
                tenant_id=principal.tenant_id, workspace_id=wid, principal=principal,
                budget_ceiling=client.spec.budget.per_run))
            assert destination.store is app.state.products.store(), "brain and app opened separate retained hubs"
            assert app.state.products.root == configured
            assert not (brain_client / "workspaces").exists()
            before = await counts()
            viewer = Viewer(app, f"/api/workspaces/{wid}/events", auth)
            try:
                await viewer.until(lambda v: v.status is not None, "workspace stream headers")
                assert viewer.status == 200
                action = SimpleNamespace(idempotency_key="startup-proposal", prepared=SimpleNamespace(
                    tool="propose_spec", tool_version="1", resource_key=f"brain:workspace:{wid}:proposal",
                    args={"spec": json.dumps({"v": 1, "toggles": {}, "system_prompt": "Actual brain proposal",
                                              "dials": {"max_cost_usd": 0.5}})}))
                await asyncio.to_thread(BrainProposalDestination(destination).execute, action)
                await viewer.until(lambda v: any(kind == "file_changed" for _, kind in events_of(v.frames)), "brain proposal event")
                changed = [frame[3] for frame in viewer.frames if frame[0] == "event" and frame[2] == "file_changed"]
                assert changed[0]["workspace_id"] == wid
                assert changed[0]["data"]["path"] == "design/proposed-spec.json"
                assert "Actual brain proposal" in destination.store.read_file(wid, "design/proposed-spec.json")
                after_write = await asyncio.to_thread(lambda: {str(p): p.read_bytes() for p in configured.rglob("*") if p.is_file()})
                stop_event[0].set()
                await asyncio.wait_for(viewer.ended(), 1)
                assert await counts() == before == [0, 0, 0, 0]
                assert {str(p): p.read_bytes() for p in configured.rglob("*") if p.is_file()} == after_write
                checked.append(True)
            finally:
                await viewer.leave()
                stop_event[0].set()
            yield address

    async def counts():
        engine = brain_api_db.engine()
        try:
            async with engine.connect() as connection:
                return [(await connection.execute(select(func.count()).select_from(table))).scalar_one()
                        for table in (tables.runs, tables.run_requests, tables.approvals, tables.reservations)]
        finally:
            await engine.dispose()

    monkeypatch.setattr(host_brain, "host_brain_deps", observe_deps)
    monkeypatch.setattr(host_main, "serve", observe_serve)
    monkeypatch.setattr(host_main, "_api", observe_api)
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    run_async(host_main._run(settings, client, EnvSecretResolver(_secret_values()),
                             _task_sandbox=configured_task_sandbox()))
    assert checked == [True]
