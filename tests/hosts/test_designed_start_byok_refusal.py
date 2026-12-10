"""A designed agent set to the tenant's own key, with no key saved, is refused at run start by name, never with a bare 500.

Studio's Try chat starts the agent with `POST /api/workspaces/{id}/agent/runs`. The run's spec is assembled there, and the
model settings hook refuses an own-key agent whose key is missing (`ByokKeyUnavailable`, a `SpecRejected`). That refusal used to
escape the route as HTTP 500 "internal error"; it is 409 with the registry's `byok_key_unavailable` code, its sentence naming the
provider and Models & Providers, and the settings link. The attack: nothing is sent to any provider, no run, request, reservation
or admission row is written, and the key's absence is all the answer says (no key, no other tenant's data).
"""
import asyncio
import hashlib
import json

import pytest
from sqlalchemy import select
from test_api import ALICE, api_client, api_db, fetch, no_network, on_the_host, serving  # noqa: F401
from test_run_failure_reason_host import working
from wiring_harness import settings_for

from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity, Scope
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.product import ProductServices
from agentogami.hosts.work_result import workspace_run_result
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport
from brain.build import build_agent

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # Studio's product layer on a client that is not the brain

BYOK = {"model_id": "openrouter:openai/gpt-4.1-mini", "provider": "openrouter", "billing_mode": "byok",
        "max_output_tokens": 2048}


async def _built_byok_agent(api, settings, root, tag):
    """The existing durable build fixture (test_designed_start_refusal.py: a real Composer registration and binding), then the owner
    sets the agent to the tenant's own OpenRouter key (what PUT /api/agents/{id}/model writes). No key is saved."""
    owner = await api.client.post(f"/api/sessions/{tag}-owner/runs", headers=ALICE,
        json={"input": "design", "request_key": f"{tag}-owner"})
    assert owner.status_code == 202, owner.text
    async with api.host.units(Scope.system(settings.client_id)) as uow:
        run = await uow.runs.get(owner.json()["run_id"])
    await api.kernel.runtime.cancel(run.run_id, run.principal)
    products = ProductServices(root / "workspaces")
    wid = products.create(run.principal)
    store = products.owned(run.principal, wid)
    content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Own-key start fixture."})
    store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
    destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid, client=api.kernel.client)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
        run_id=run.run_id, root_run_id=run.run_id, parent_run_id=None, segment_id=f"{tag}-build",
        generation=run.generation, policy_revision=run.policy_revision)
    prepared = await prepare_write(identity, build_agent.spec, tool_call_id=f"{tag}-build",
        args={"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()},
        context=ClientToolContext(destination))
    built = await destination.execute_async(AuthorizedAction(prepared=prepared,
        approval_id="existing-destination-boundary-fixture", reservation_id=None,
        generation=run.generation, idempotency_key=f"{tag}-build"))
    assert built.kind is OutcomeKind.SUCCESS, built
    store.write_file(wid, "design/model-settings.json", json.dumps(BYOK), authority="brain")
    return wid, run.principal


async def _rows(host, client_id):
    async with host.engine.connect() as connection:
        state = {}
        for name in ("runs", "run_requests", "operations", "reservations", "outbox_events"):
            table = getattr(tables, name)
            state[name] = len((await connection.execute(select(table).where(table.c.client_id == client_id))).all())
        return state


@pytest.mark.postgres
def test_attack_an_own_key_agent_without_its_key_is_refused_at_start_by_name_and_nothing_is_written_or_sent(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport("anthropic", [])

    async def scenario():
        async with serving(settings, root, model=model, products=ProductServices(root / "workspaces")) as api:
            wid, _ = await _built_byok_agent(api, settings, root, "byok-start")
        # The next start after a restart assembles the agent's spec in the route: the refusal is raised there.
        async with serving(settings, root, model=model, products=ProductServices(root / "workspaces")) as api:
            before = await _rows(api.host, settings.client_id)
            refused = await api.client.post(f"/api/workspaces/{wid}/agent/runs", headers=ALICE,
                json={"input": "Hello", "request_key": "byok-without-key"})
            after = await _rows(api.host, settings.client_id)
        return refused, before, after, len(model.requests)

    refused, before, after, sent = on_the_host(root, scenario())
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["settings_url"]) == ("byok_key_unavailable", "/settings/models")
    assert "openrouter" in detail["message"] and "Models & Providers" in detail["message"]
    assert sent == 0, "nothing is sent to any provider, on the platform's key or any other"
    assert after == before, "a refused start writes no run, request, operation, reservation or event row"


@pytest.mark.postgres
def test_attack_an_admitted_run_of_an_own_key_agent_without_its_key_fails_with_the_named_reason_and_sends_nothing(api_db, tmp_path):
    """The agent's runtime was assembled before the owner switched it to an own key (this process built it): the start is admitted,
    and the worker's assembly refuses it. The run's `run.failed` and its result name the reason, which Studio's Try chat shows."""
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport("anthropic", [])

    async def scenario():
        async with serving(settings, root, model=model, products=ProductServices(root / "workspaces")) as api:
            wid, principal = await _built_byok_agent(api, settings, root, "byok-run")
            started = await api.client.post(f"/api/workspaces/{wid}/agent/runs", headers=ALICE,
                json={"input": "Hello", "request_key": "byok-run-without-key"})
            assert started.status_code == 202, started.text
            run_id = started.json()["run_id"]
            async with working(api.kernel):
                for _ in range(200):
                    failed = await fetch(api.host, "SELECT payload FROM outbox_events WHERE type = 'run.failed' AND run_id = :r",
                                         r=run_id)
                    if failed:
                        break
                    await asyncio.sleep(0.05)
            result = await workspace_run_result(api.kernel, principal, wid, run_id)
            return started, failed, result, len(model.requests)

    started, failed, result, sent = on_the_host(root, scenario())
    assert sent == 0, "nothing is sent to any provider, on the platform's key or any other"
    assert started.status_code == 202, started.text
    assert [item["payload"].get("reason") for item in failed] == ["byok_key_unavailable"]
    assert result["status"] == "failed" and result["failure_reason"] == "byok_key_unavailable"
