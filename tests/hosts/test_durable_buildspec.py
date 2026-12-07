"""05.18 durable destination: real Composer, workspace CAS, scoped host route."""

import hashlib
import json
import traceback
import asyncio

import pytest
from test_api import ALICE, BOB, CAROL, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.contracts import AuthorizedAction, LookupAbsent, LookupFound, OutcomeKind, Scope
from brain.build import build_agent
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.postgres
@pytest.mark.parametrize("fault", ["none", "registered", "before-cas", "after-cas", "same-key-race", "stale-manifest"])
def test_t0518_real_build_commits_spec_ref_replays_and_routes_owned_agent(api_db, tmp_path_factory, monkeypatch, fault):
    tmp_path = tmp_path_factory.mktemp("b")
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        from agentogami.hosts.buildspec_destination import _KernelBuildDestination
        from agentogami.hosts.product import ProductServices
        from agentogami.contracts import RunIdentity

        async with serving(settings, root) as api:
            response = await api.client.post("/api/sessions/designer-owner/runs", headers=ALICE,
                json={"input": "design", "request_key": "owner-key"})
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(response.json()["run_id"])
            products = ProductServices(root / "workspaces")
            wid = products.create(run.principal)
            store = products.owned(run.principal, wid)
            content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Designed native agent",
                "dials": {"max_turns": 3, "max_wall_clock_s": 90, "max_cost_usd": 0.1}})
            store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
            digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
            destination = _KernelBuildDestination(products, api.kernel._spec_routes,
                run.principal, wid, client=api.kernel.client)
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=None,
                segment_id="seg-build-test", generation=run.generation, policy_revision=run.policy_revision)
            prepared = await prepare_write(identity, build_agent.spec, tool_call_id="build-call",
                args={"workspace_id": wid, "spec_hash": digest}, context=ClientToolContext(destination))
            action = AuthorizedAction(prepared=prepared, approval_id="destination-boundary-test",
                reservation_id=None, generation=run.generation, idempotency_key="build-durable-key")
            failures = []
            original_register = api.kernel._spec_routes.register
            original_commit = destination._commit
            armed = True
            registered = 0
            both_registered = asyncio.Event()
            async def observe_register(spec):
                nonlocal armed, registered
                try:
                    ref = await original_register(spec)
                    if fault == "same-key-race":
                        registered += 1
                        if registered == 2:
                            both_registered.set()
                        await asyncio.wait_for(both_registered.wait(), 10)
                    if fault == "registered" and armed:
                        armed = False
                        raise OSError("lost registration acknowledgement")
                    if fault == "stale-manifest":
                        store.write_file(wid, "design/proposed-spec.json", "changed invalid proposal", authority="brain")
                    return ref
                except Exception as error:
                    failures.append(traceback.format_exc())
                    raise
            def observe_commit(*args):
                nonlocal armed
                try:
                    if fault == "before-cas" and armed:
                        armed = False
                        raise OSError("process lost before workspace commit")
                    receipt = original_commit(*args)
                    if fault == "after-cas" and armed:
                        armed = False
                        raise OSError("lost workspace commit acknowledgement")
                    return receipt
                except Exception as error:
                    failures.append(traceback.format_exc())
                    raise
            monkeypatch.setattr(api.kernel._spec_routes, "register", observe_register)
            monkeypatch.setattr(destination, "_commit", observe_commit)
            if fault == "same-key-race":
                async with serving(settings, root) as other_api:
                    other = _KernelBuildDestination(ProductServices(root / "workspaces"), other_api.kernel._spec_routes,
                        run.principal, wid, client=other_api.kernel.client)
                    other_register = other_api.kernel._spec_routes.register
                    async def second_register(spec):
                        nonlocal registered
                        ref = await other_register(spec)
                        registered += 1
                        if registered == 2:
                            both_registered.set()
                        await asyncio.wait_for(both_registered.wait(), 10)
                        return ref
                    monkeypatch.setattr(other_api.kernel._spec_routes, "register", second_register)
                    result, concurrent = await asyncio.gather(destination.execute_async(action), other.execute_async(action))
                assert concurrent.kind is OutcomeKind.SUCCESS
                assert concurrent.receipt == result.receipt
            else:
                result = await destination.execute_async(action)
            if fault in {"registered", "before-cas", "after-cas", "stale-manifest"}:
                assert result.kind is OutcomeKind.UNCERTAIN
                known = destination.lookup(action.idempotency_key)
                assert isinstance(known, LookupFound if fault == "after-cas" else LookupAbsent)
                result = await destination.execute_async(action)
                if fault == "stale-manifest":
                    assert result.kind is OutcomeKind.NO_EFFECT_FAILURE
                    assert store.status(wid).get("spec_ref") is None
                    return
            assert result.kind is OutcomeKind.SUCCESS, (result, failures)
            status = store.status(wid)
            ref = status["spec_ref"]
            assert result.receipt["spec_ref"] == ref
            assert ref["spec_hash"] != api.kernel.spec_ref.spec_hash
            assert status["client_agent_id"] == result.receipt["agent_id"]
            assert len(status["build_keys"]) == 1
            store.write_file(wid, "design/proposed-spec.json", "changed invalid proposal", authority="brain")
            replay = await destination.execute_async(action)
            assert replay.receipt == result.receipt
            path = f"/api/workspaces/{wid}/agent/runs"
            body = {"input": "use designed agent", "request_key": "designed-first"}
            for wrong in (BOB, CAROL):
                assert (await api.client.post(path, headers=wrong, json=body)).status_code == 404
            started = await api.client.post(path, headers=ALICE, json=body)
            assert started.status_code == 202, started.text
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                designed = await uow.runs.get(started.json()["run_id"])
            assert designed.spec_hash == ref["spec_hash"]
            assert designed.session_id == f"agent:{wid}"
            assert designed.principal == run.principal

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0518_rebuild_restart_fresh_and_replay_keep_persisted_spec(api_db, tmp_path_factory):
    from test_api import Clock
    from test_workspace_run_attribution import stop_with_unreadable_history
    from agentogami.contracts import RunIdentity
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from agentogami.hosts.product import ProductServices
    from agentogami.testing.census.models import CensusTransport, Text

    path = tmp_path_factory.mktemp("p")
    root = api_client(path)
    settings = settings_for(api_db, path, root)
    clock = Clock()
    model = CensusTransport("anthropic", [Text("old pinned answer"), Text("old pinned followup")])

    async def scenario():
        async with serving(settings, root, clock=clock) as api:
            owner = (await api.client.post("/api/sessions/owner/runs", headers=ALICE,
                json={"input": "owner", "request_key": "pin-owner"})).json()["run_id"]
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(owner)
            await api.kernel.runtime.cancel(owner, run.principal)
            products = ProductServices(root / "workspaces")
            wid = products.create(run.principal)
            store = products.owned(run.principal, wid)
            other = products.create(run.principal)
            destination = _KernelBuildDestination(products, api.kernel._spec_routes,
                run.principal, wid, client=api.kernel.client)
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                run_id=owner, root_run_id=owner, parent_run_id=None, segment_id="pin-build",
                generation=run.generation, policy_revision=run.policy_revision)
            async def build(prompt, key):
                content = json.dumps({"v": 1, "toggles": {}, "system_prompt": prompt})
                store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
                prepared = await prepare_write(identity, build_agent.spec, tool_call_id=key,
                    args={"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()},
                    context=ClientToolContext(destination))
                result = await destination.execute_async(AuthorizedAction(prepared=prepared,
                    approval_id="destination-boundary-test", reservation_id=None,
                    generation=run.generation, idempotency_key=key))
                assert result.kind is OutcomeKind.SUCCESS, result
                return result.receipt["spec_ref"]
            first = await build("FIRST PINNED INSTRUCTIONS", "pin-build-one")
            url = f"/api/workspaces/{wid}/agent/runs"
            body = {"input": "old conversation", "request_key": "pin-source"}
            source = (await api.client.post(url, headers=ALICE, json=body)).json()["run_id"]
            await stop_with_unreadable_history(api, api.client, source, clock)
            second = await build("SECOND NEW INSTRUCTIONS", "pin-build-two")
            assert first["spec_hash"] != second["spec_hash"]

        # New host, Composer and runtime cache; only persisted refs can route.
        async with serving(settings, root, clock=clock, model=model) as api:
            fresh_response = await api.client.post(f"/api/runs/{source}/continue-fresh", headers=ALICE,
                json={"input": "fresh old design", "request_key": "pin-fresh"})
            assert fresh_response.status_code == 202, fresh_response.text
            fresh = fresh_response.json()["run_id"]
            [lease] = await api.kernel.runtime._claim_for_worker("fresh-worker", 1)
            assert lease.run_id == fresh
            await api.kernel.runtime.execute(lease)
            scoped = f"{url}/{fresh}"
            assert (await api.client.get(scoped, headers=ALICE)).status_code == 200
            for headers in (BOB, CAROL):
                assert (await api.client.get(scoped, headers=headers)).status_code == 404
            assert (await api.client.get(f"/api/workspaces/{other}/agent/runs/{fresh}", headers=ALICE)).status_code == 404
            async with api.host.units(lease.scope) as uow:
                fresh_run = await uow.runs.get(fresh)
            assert fresh_run.spec_hash == first["spec_hash"]
            follow = await api.client.post(f"/api/sessions/{fresh_run.session_id}/runs", headers=ALICE,
                json={"input": "follow up", "request_key": "pin-follow"})
            assert follow.status_code == 202, follow.text
            [lease] = await api.kernel.runtime._claim_for_worker("follow-worker", 1)
            await api.kernel.runtime.execute(lease)
            async with api.host.units(lease.scope) as uow:
                assert (await uow.runs.get(lease.run_id)).spec_hash == first["spec_hash"]
            assert all(b"FIRST PINNED INSTRUCTIONS" in request.body for request in model.requests)
            assert all(b"SECOND NEW INSTRUCTIONS" not in request.body for request in model.requests)
            # New ordinary starts select the current build, while replay remains
            # the original request even if the mutable binding is unavailable.
            new = await api.client.post(url, headers=ALICE,
                json={"input": "new design", "request_key": "pin-new"})
            assert new.status_code == 202, new.text
            async with api.host.units(lease.scope) as uow:
                assert (await uow.runs.get(new.json()["run_id"])).spec_hash == second["spec_hash"]
            with store.writer(wid):
                status = store.status(wid)
                status.pop("spec_ref")
                store._write_status(wid, status)
            replay = await api.client.post(url, headers=ALICE, json=body)
            assert replay.status_code == 202 and replay.json() == {"run_id": source}, replay.text

    on_the_host(root, scenario())
