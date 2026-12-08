"""Human profile revision participates in the existing build approval/CAS.

These exercise the real human endpoint, compiler, registration and destination
boundary. The consumed native approval is separately proved by
test_kernel_build_native; AuthorizedAction here isolates each race/crash window.
"""
import hashlib
import json

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who
from test_api import no_network
from wiring_harness import settings_for

from agentogami.buildspec_compile import CompileMeta
from agentogami.contracts import AuthorizedAction, LookupAbsent, OutcomeKind, Profile, RunIdentity, Scope, SpecRejected
from brain.build import build_agent
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.db import run_async


@pytest.mark.postgres
@pytest.mark.parametrize("window,aba", [
    ("before-register", False), ("before-register", True),
    ("after-register", False), ("after-register", True), ("committed-replay", False)])
def test_t0518_profile_revision_rechecked_around_registration_and_receipt_replay(
        brain_api_db, brain_client, tmp_path_factory, monkeypatch, window, aba):
    tmp_path = tmp_path_factory.mktemp("p")
    deploy_path = brain_client / "deploy/dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"].append("workspace.build")
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "profile-builds")
    principal = _who(settings.client_id)
    wid = products.create(principal)
    store = products.store()
    content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Use the reviewed profile."})
    digest = hashlib.sha256(content.encode()).hexdigest()
    store.write_file(wid, "design/proposed-spec.json", content, authority="brain")

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    path = f"/api/workspaces/{wid}/composition/profile"
                    # Private fixture metadata never chooses the profile: the stored human record does. P9 (live
                    # gate 2, as D5 left it): an untouched default stays assist for a design whose tools are all reads
                    # (the deployment's approvals are about its own tools); the record stays untouched.
                    injected = CompileMeta(name=wid, version=digest, model=client.spec.models["main"].model,
                        max_output_tokens=8192, profile=Profile.ASSIST)
                    untouched = _KernelBuildDestination(products, kernel._spec_routes, principal, wid,
                        client=client, compile_meta=injected).preconditions(wid)["build_manifest"]
                    assert untouched["spec"]["profile"] == "assist"
                    assert (untouched["build_profile"]["revision"], untouched["build_profile"]["actor"]) == (0, None)
                    chosen = await api.put(path, headers=_headers(), json={"profile": "act", "expected_revision": 0})
                    assert chosen.status_code == 200, chosen.text
                    source = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                        json={"input": "Review build", "request_key": "profile-boundary-source"})
                    assert source.status_code == 202, source.text
                    async with host.units(Scope.system(settings.client_id)) as uow:
                        run = await uow.runs.get(source.json()["run_id"])
                    destination = _KernelBuildDestination(products, kernel._spec_routes, run.principal, wid, client=client)
                    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                        run_id=run.run_id, root_run_id=run.root_run_id, parent_run_id=None,
                        segment_id="profile-boundary", generation=run.generation, policy_revision=run.policy_revision)
                    prepared = await prepare_write(identity, build_agent.spec, tool_call_id="profile-build",
                        args={"workspace_id": wid, "spec_hash": "sha256:" + digest}, context=ClientToolContext(destination))
                    approved = prepared.model_dump(mode="json")["preconditions"]["build_manifest"]
                    assert approved["build_profile"] == chosen.json()
                    assert json.loads(prepared.description)["build_profile"] == chosen.json()
                    action = AuthorizedAction(prepared=prepared, approval_id="existing-boundary-profile-fixture",
                        reservation_id=None, generation=run.generation, idempotency_key="profile-bound-build")
                    async def change_choice():
                        changed = await api.put(path, headers=_headers(), json={"profile": "assist", "expected_revision": 1})
                        assert changed.status_code == 200, changed.text
                        if aba:
                            changed = await api.put(path, headers=_headers(), json={"profile": "act", "expected_revision": 2})
                            assert changed.status_code == 200, changed.text
                        assert changed.json()["revision"] == (3 if aba else 2)
                        assert changed.json()["content_hash"] != chosen.json()["content_hash"]
                    register = kernel._spec_routes.register
                    registrations = []
                    async def observed_register(spec):
                        registrations.append(spec)
                        ref = await register(spec)
                        if window == "after-register":
                            # Await the actual human endpoint after durable DB
                            # registration, before the existing filesystem CAS.
                            await change_choice()
                        return ref
                    monkeypatch.setattr(kernel._spec_routes, "register", observed_register)
                    if window == "before-register":
                        await change_choice()
                    result = await destination.execute_async(action)
                    if window == "committed-replay":
                        assert result.kind is OutcomeKind.SUCCESS, result
                        binding = store.status(wid)["spec_ref"]
                        await change_choice()
                        replay = await destination.execute_async(action)
                        assert replay.kind is OutcomeKind.SUCCESS and replay.receipt == result.receipt
                        assert store.status(wid)["spec_ref"] == binding and len(registrations) == 1
                        manifests = list(store.root.glob(f"*/{wid}/design/spec-provenance/k-*.json"))
                        # The immutable committed manifest keeps the approved
                        # revision even though current candidate choice moved.
                        assert len(manifests) == 1
                        assert json.loads(manifests[0].read_text())["build_profile"] == chosen.json()
                    else:
                        assert result.kind is (OutcomeKind.NO_EFFECT_FAILURE if window == "before-register" else OutcomeKind.UNCERTAIN), result
                        assert len(registrations) == (0 if window == "before-register" else 1)
                        assert store.status(wid).get("spec_ref") is None
                        assert store.status(wid).get("build_keys", {}) == {}
                        assert isinstance(destination.lookup(action.idempotency_key), LookupAbsent)
                        retry = await destination.execute_async(action)
                        assert retry.kind is OutcomeKind.NO_EFFECT_FAILURE
                        assert len(registrations) == (0 if window == "before-register" else 1)
    run_async(scenario())
