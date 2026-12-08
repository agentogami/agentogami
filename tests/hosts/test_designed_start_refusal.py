"""05.18 /04.82: designed starts use the existing generic pause refusal."""
import hashlib
import json

import pytest
from sqlalchemy import select
from test_api import ALICE, OPS, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.contracts import AuthorizedAction, OutcomeKind, RunIdentity, Scope
from brain.build import build_agent
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.product import ProductServices
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["emergency_stop", "read_only"])
@pytest.mark.parametrize("target", ["deployment", "tenant"])
def test_t0518_paused_designed_post_is_generic403_without_admission_and_keeps_exact_replay(api_db, tmp_path, mode, target):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    model = CensusTransport("anthropic", [])

    async def snapshot(host):
        async with host.engine.connect() as connection:
            state = {}
            for name in ("runs", "run_requests", "operations", "approvals", "reservations", "budget_scopes"):
                table = getattr(tables, name)
                state[name] = [dict(row) for row in (await connection.execute(select(table).where(
                    table.c.client_id == settings.client_id).order_by(*table.primary_key.columns))).mappings()]
            # Relay export markers may change independently; durable admission
            # identity/content must not. No row is filtered by the refused key.
            events = tables.outbox_events
            state["events"] = [dict(row) for row in (await connection.execute(select(
                events.c.event_id, events.c.run_id, events.c.type, events.c.payload).where(
                    events.c.client_id == settings.client_id).order_by(events.c.event_id))).mappings()]
            return state

    async def scenario():
        async with serving(settings, root, model=model) as api:
            # Reuse the existing durable destination-boundary fixture: actual
            # Composer registration and sole WorkspaceStore binding/receipt CAS.
            owner = await api.client.post("/api/sessions/paused-build-owner/runs", headers=ALICE,
                json={"input": "design", "request_key": "paused-build-owner"})
            assert owner.status_code == 202, owner.text
            async with api.host.units(Scope.system(settings.client_id)) as uow:
                run = await uow.runs.get(owner.json()["run_id"])
            await api.kernel.runtime.cancel(run.run_id, run.principal)
            products = ProductServices(root / "workspaces")
            wid = products.create(run.principal)
            store = products.owned(run.principal, wid)
            content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Designed pause fixture."})
            store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
            destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid,
                client=api.kernel.client)
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                run_id=run.run_id, root_run_id=run.run_id, parent_run_id=None, segment_id="paused-build",
                generation=run.generation, policy_revision=run.policy_revision)
            prepared = await prepare_write(identity, build_agent.spec, tool_call_id="paused-build",
                args={"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()},
                context=ClientToolContext(destination))
            built = await destination.execute_async(AuthorizedAction(prepared=prepared,
                approval_id="existing-destination-boundary-fixture", reservation_id=None,
                generation=run.generation, idempotency_key="paused-build"))
            assert built.kind is OutcomeKind.SUCCESS, built
            binding = store.status(wid)["spec_ref"]
            assert binding == built.receipt["spec_ref"]
            assert binding["spec_hash"] != api.kernel.spec_ref.spec_hash
            path = f"/api/workspaces/{wid}/agent/runs"
            body = {"input": "Original designed request", "request_key": "before-designed-pause"}
            original = await api.client.post(path, headers=ALICE, json=body)
            assert original.status_code == 202, original.text
            async with api.host.units(Scope.system(settings.client_id)) as uow:
                admitted = await uow.runs.get(original.json()["run_id"])
            assert admitted.spec_hash == binding["spec_hash"]
            await api.kernel.runtime.cancel(admitted.run_id, run.principal)

            control = {"mode": mode}
            if target == "tenant":
                control["tenant_id"] = run.tenant_id
            published = await api.client.post("/api/policy/revisions", headers=OPS, json={"controls": [control]})
            assert published.status_code == 200, published.text
            before = await snapshot(api.host)
            replay = await api.client.post(path, headers=ALICE, json=body)
            assert replay.status_code == 202 and replay.json() == original.json()
            changed = await api.client.post(path, headers=ALICE, json={**body, "input": "Changed existing request"})
            assert changed.status_code == 409
            refused = await api.client.post(path, headers=ALICE,
                json={"input": "New work after pause", "request_key": "after-designed-pause"})
            assert await snapshot(api.host) == before, "paused refusal/replay must commit no request/run/reservation/admission/effect rows"
            assert model.requests == [], "no worker/model/effect executes for the refused start"
            assert store.status(wid)["spec_ref"] == binding
            assert refused.status_code == 403, "designed pause must use ordinary start's generic403 contract"
            assert refused.json() == {"detail": "run start refused"}
    on_the_host(root, scenario())
